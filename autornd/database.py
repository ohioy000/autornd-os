from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import Integer, String, delete, event, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from autornd.config import settings

logger = logging.getLogger(__name__)

engine = create_async_engine(settings.database_url, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Audit of 2026-12-06 (F7). Two runs may be in flight at once (max_concurrent_runs),
# each committing a transaction per finished node while the dashboard polls. In
# SQLite's default rollback journal a reader and a writer exclude each other, and
# the driver waits 5 s before "database is locked". WAL lets a poll read while a run
# writes; the longer wait covers a commit queued behind the other run's.
SQLITE_BUSY_TIMEOUT_MS = 15_000


def sqlite_pragmas(dbapi_connection, connection_record) -> None:
    """WAL and a busy wait on every new SQLite connection. Nothing for another database."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()


if engine.dialect.name == "sqlite":
    event.listen(engine.sync_engine, "connect", sqlite_pragmas)


class Base(DeclarativeBase):
    pass


class SchemaVersion(Base):
    """One row: which numbered migration this database has had applied.

    A database that predates the stamp has tables and no row; it is read as
    version 0 and brought forward, so a 0.1.0 database upgrades in place.
    """

    __tablename__ = "schema_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(String, nullable=False, default="")


class SchemaTooNew(RuntimeError):
    """The database was written by a newer AutoRnD than this one."""


# Numbered, ordered, never edited once released: a database at version N has
# had every step up to N, and a step is only ever added at the end. A step
# must be safe to run on a database that already has its change, because a
# database from before the stamp existed is run through all of them.
MIGRATIONS: dict[int, Callable] = {}


def migration(version: int) -> Callable[[Callable], Callable]:
    def register(step: Callable) -> Callable:
        if version in MIGRATIONS:
            raise ValueError(f"migration {version} is registered twice")
        MIGRATIONS[version] = step
        return step
    return register


@migration(1)
def _add_missing_columns(conn) -> None:
    """Add columns that exist on the models but not yet in the database.

    `create_all` only creates missing tables — it never alters an existing
    one. Without this, upgrading a live database leaves it a column short and
    every query against that table fails. Only additive columns belong in
    this step; a later change is a later numbered migration.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(conn)
    tables = set(inspector.get_table_names())
    # `unreconciled_liability` is additive with a default: SQLite
    # fills every existing row from it, so the column is safe to
    # add to a live database the way a nullable one is.
    additive = {"workflows": {
        "error": "TEXT",
        "unreconciled_liability": "FLOAT NOT NULL DEFAULT 0.0",
    }}

    for table, columns in additive.items():
        if table not in tables:
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        for name, sql_type in columns.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
                logger.info("Added missing column %s.%s", table, name)


@migration(2)
def _index_the_lookup_columns(conn) -> None:
    """Index the columns the API filters and joins on (audit of 2026-12-06, F7).

    The list filters workflows by owner and sorts by creation; loading a run reads
    its phases by workflow id. None was indexed, so each was a full scan. The
    models declare the same indexes, so a fresh database has them from create_all;
    this step gives them to a database made before, and IF NOT EXISTS keeps it safe
    on one that has them. A column a very old table lacks is left alone. Additive
    only: no row is changed.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(conn)
    tables = set(inspector.get_table_names())
    wanted = {
        "workflows": ("user_id", "created_at"),
        "phase_results": ("workflow_id",),
    }
    for table, columns in wanted.items():
        if table not in tables:
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        for column in columns:
            if column in existing:
                conn.execute(text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_{column} ON {table} ({column})"))


@migration(3)
def _add_the_call_record(conn) -> None:
    """The call record (the serving plan of 2026-12-08): one row per attempt of every model call.

    create_all makes the table on a database that lacks it before this step runs, so
    on most databases there is nothing to do; the step makes sure of the table and its
    index all the same, and IF NOT EXISTS keeps it safe on a database that has them.
    Additive only: no existing row is read or changed.
    """
    from sqlalchemy import text

    from autornd.models.workflow import CallRecord

    CallRecord.__table__.create(conn, checkfirst=True)
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_call_records_workflow_id "
        "ON call_records (workflow_id)"))


def _migrate(conn) -> None:
    """Bring the database to the newest numbered migration and stamp it."""
    newest = max(MIGRATIONS)
    row = conn.execute(select(SchemaVersion).limit(1)).first()
    stored = row.version if row else 0
    if stored > newest:
        raise SchemaTooNew(
            f"This database is at schema {stored} and this AutoRnD only knows "
            f"schema {newest}. It was written by a newer version. Upgrade "
            f"AutoRnD, or point DATABASE_URL at a fresh database.")
    for version in sorted(v for v in MIGRATIONS if v > stored):
        MIGRATIONS[version](conn)
        conn.execute(delete(SchemaVersion))
        conn.execute(insert(SchemaVersion).values(
            id=1, version=version, note=MIGRATIONS[version].__name__))
        logger.info("Applied schema migration %d", version)


async def init_db(target=None):
    target = target or engine
    async with target.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate)


async def get_session():
    async with async_session() as session:
        yield session
