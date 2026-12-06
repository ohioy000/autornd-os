"""The database is versioned, and an old one is brought forward in place.

Before this, `init_db` added two known columns at startup and nothing recorded
what a database had had done to it, so there was no safe way to say a later
release would open an earlier one, and a database written by a newer release
was opened by an older one without a word.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from autornd import database
from autornd.database import MIGRATIONS, SchemaTooNew, init_db


def _engine(tmp_path, name="m.db"):
    return create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")


async def _version(eng):
    async with eng.begin() as conn:
        rows = (await conn.execute(text("SELECT version FROM schema_version"))).all()
    return [r[0] for r in rows]


class TestTheRegistry:
    def test_steps_are_numbered_from_one_without_gaps(self):
        assert sorted(MIGRATIONS) == list(range(1, max(MIGRATIONS) + 1))

    def test_a_number_cannot_be_registered_twice(self):
        with pytest.raises(ValueError):
            database.migration(1)(lambda conn: None)


@pytest.mark.asyncio
class TestAFreshDatabase:
    async def test_is_stamped_at_the_newest_step(self, tmp_path):
        eng = _engine(tmp_path)
        await init_db(eng)
        assert await _version(eng) == [max(MIGRATIONS)]
        await eng.dispose()

    async def test_starting_twice_changes_nothing(self, tmp_path):
        eng = _engine(tmp_path)
        await init_db(eng)
        await init_db(eng)
        assert await _version(eng) == [max(MIGRATIONS)]
        await eng.dispose()


@pytest.mark.asyncio
class TestADatabaseFromBeforeTheStamp:
    async def test_is_brought_forward_and_keeps_its_rows(self, tmp_path):
        """A 0.1.0 database: a workflows table without the later columns,
        a row in it, and no schema_version table."""
        eng = _engine(tmp_path)
        async with eng.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE workflows (id INTEGER PRIMARY KEY, request TEXT)"))
            await conn.execute(text(
                "INSERT INTO workflows (id, request) VALUES (7, 'kept')"))
        await init_db(eng)
        async with eng.begin() as conn:
            cols = [r[1] for r in await conn.execute(text("PRAGMA table_info(workflows)"))]
            kept = (await conn.execute(text("SELECT request FROM workflows WHERE id = 7"))).all()
        assert {"error", "unreconciled_liability"} <= set(cols)
        assert kept == [("kept",)]
        assert await _version(eng) == [max(MIGRATIONS)]
        await eng.dispose()


@pytest.mark.asyncio
class TestADatabaseFromANewerRelease:
    async def test_is_refused_with_a_sentence_and_left_untouched(self, tmp_path):
        eng = _engine(tmp_path)
        await init_db(eng)
        newer = max(MIGRATIONS) + 5
        async with eng.begin() as conn:
            await conn.execute(text(f"UPDATE schema_version SET version = {newer}"))
        with pytest.raises(SchemaTooNew) as raised:
            await init_db(eng)
        assert f"schema {newer}" in str(raised.value)
        assert "Upgrade AutoRnD" in str(raised.value)
        assert await _version(eng) == [newer]
        await eng.dispose()

    async def test_the_server_start_does_not_swallow_it(self, tmp_path, monkeypatch):
        """init_db is the one place that opens the database at startup."""
        eng = _engine(tmp_path)
        await init_db(eng)
        async with eng.begin() as conn:
            await conn.execute(text("UPDATE schema_version SET version = 999"))
        monkeypatch.setattr(database, "engine", eng)
        with pytest.raises(SchemaTooNew):
            await init_db()
        await eng.dispose()


@pytest.mark.asyncio
class TestANewStepRunsOnceAndInOrder:
    async def test_a_later_step_is_applied_to_a_database_at_the_earlier_one(
            self, tmp_path, monkeypatch):
        eng = _engine(tmp_path)
        await init_db(eng)
        ran: list[int] = []
        newest = max(MIGRATIONS)

        def step(conn):
            ran.append(newest + 1)
            conn.execute(text("CREATE TABLE added_later (x INTEGER)"))

        monkeypatch.setitem(MIGRATIONS, newest + 1, step)
        await init_db(eng)
        await init_db(eng)
        assert ran == [newest + 1]
        assert await _version(eng) == [newest + 1]
        await eng.dispose()


@pytest.mark.asyncio
class TestTheLookupColumnsAreIndexed:
    """Audit of 2026-12-06 (F7): the list filters by owner and sorts by creation, and
    a run's phases are read by workflow id; none was indexed."""

    WANTED = {"ix_workflows_user_id", "ix_workflows_created_at",
              "ix_phase_results_workflow_id"}

    async def _indexes(self, eng):
        async with eng.begin() as conn:
            rows = await conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type = 'index'"))
            return {r[0] for r in rows}

    async def test_a_fresh_database_has_them(self, tmp_path):
        eng = _engine(tmp_path)
        await init_db(eng)
        assert self.WANTED <= await self._indexes(eng)
        await eng.dispose()

    async def test_a_database_made_before_gets_them_and_keeps_its_rows(self, tmp_path):
        """A database stamped at step 1, its tables made without the indexes."""
        eng = _engine(tmp_path)
        async with eng.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE workflows (id INTEGER PRIMARY KEY, request TEXT, "
                "user_id INTEGER, created_at DATETIME)"))
            await conn.execute(text(
                "CREATE TABLE phase_results (id INTEGER PRIMARY KEY, workflow_id INTEGER)"))
            await conn.execute(text("INSERT INTO workflows (id, request) VALUES (3, 'kept')"))
            await conn.execute(text(
                "CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER, note TEXT)"))
            await conn.execute(text("INSERT INTO schema_version VALUES (1, 1, 'step one')"))
        await init_db(eng)
        assert self.WANTED <= await self._indexes(eng)
        async with eng.begin() as conn:
            kept = (await conn.execute(text("SELECT request FROM workflows WHERE id = 3"))).all()
        assert kept == [("kept",)]
        await eng.dispose()


@pytest.mark.asyncio
class TestTheServersSqliteConnectionsWaitAndShare:
    """Audit of 2026-12-06 (F7): two runs commit a transaction per node while the
    dashboard polls; WAL lets a reader and a writer proceed together."""

    async def test_the_server_engine_sets_the_pragmas(self):
        from sqlalchemy import event

        assert database.engine.dialect.name == "sqlite"
        assert event.contains(database.engine.sync_engine, "connect", database.sqlite_pragmas)

    async def test_a_connection_reads_wal_and_the_wait(self, tmp_path):
        from sqlalchemy import event

        eng = _engine(tmp_path)
        event.listen(eng.sync_engine, "connect", database.sqlite_pragmas)
        async with eng.begin() as conn:
            mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            wait = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
        assert mode == "wal"
        assert wait == database.SQLITE_BUSY_TIMEOUT_MS
        await eng.dispose()
