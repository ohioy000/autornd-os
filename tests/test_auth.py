"""Tests for authentication — registration, login, JWT, per-user filtering."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
class TestRegistration:
    async def test_register_creates_user(self, api_client):
        resp = await api_client.post("/api/auth/register", json={
            "username": "alice", "email": "alice@test.com", "password": "testpass123"
        })
        assert resp.status_code == 201
        data = resp.json()["data"]
        assert data["username"] == "alice"
        assert "token" in data

    async def test_register_duplicate_username(self, api_client):
        await api_client.post("/api/auth/register", json={
            "username": "bob", "email": "bob@test.com", "password": "testpass123"
        })
        resp = await api_client.post("/api/auth/register", json={
            "username": "bob", "email": "bob2@test.com", "password": "testpass123"
        })
        assert resp.status_code == 409

    async def test_register_disabled(self, api_client, monkeypatch):
        from autornd import config
        monkeypatch.setattr(config.settings, "registration_enabled", False)
        resp = await api_client.post("/api/auth/register", json={
            "username": "carol", "email": "carol@test.com", "password": "testpass123"
        })
        assert resp.status_code == 403


@pytest.mark.asyncio
class TestLogin:
    async def test_login_success(self, api_client):
        await api_client.post("/api/auth/register", json={
            "username": "dave", "email": "dave@test.com", "password": "testpass123"
        })
        resp = await api_client.post("/api/auth/login", json={
            "username": "dave", "password": "testpass123"
        })
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["username"] == "dave"
        assert "token" in data

    async def test_login_wrong_password(self, api_client):
        await api_client.post("/api/auth/register", json={
            "username": "eve", "email": "eve@test.com", "password": "testpass123"
        })
        resp = await api_client.post("/api/auth/login", json={
            "username": "eve", "password": "wrong"
        })
        assert resp.status_code == 401

    async def test_login_nonexistent_user(self, api_client):
        resp = await api_client.post("/api/auth/login", json={
            "username": "nobody", "password": "testpass123"
        })
        assert resp.status_code == 401


@pytest.mark.asyncio
class TestJWT:
    async def test_me_anonymous(self, api_client):
        resp = await api_client.get("/api/auth/me")
        data = resp.json()["data"]
        assert data["anonymous"] is True

    async def test_me_authenticated(self, api_client):
        reg = await api_client.post("/api/auth/register", json={
            "username": "frank", "email": "frank@test.com", "password": "testpass123"
        })
        token = reg.json()["data"]["token"]
        resp = await api_client.get("/api/auth/me", headers={
            "Authorization": f"Bearer {token}"
        })
        data = resp.json()["data"]
        assert data["anonymous"] is False
        assert data["username"] == "frank"


@pytest.mark.asyncio
class TestPerUserWorkflows:
    async def test_workflows_filtered_by_user(self, api_client, db_session):
        r1 = await api_client.post("/api/auth/register", json={
            "username": "user1", "email": "u1@test.com", "password": "testpass123"
        })
        t1 = r1.json()["data"]["token"]
        r2 = await api_client.post("/api/auth/register", json={
            "username": "user2", "email": "u2@test.com", "password": "testpass123"
        })
        t2 = r2.json()["data"]["token"]

        # Final audit, 2026-12-02: this test created no run, so both lists were empty whatever the
        # filter did, and dropping the filter failed nothing. Each account now owns a run.
        from autornd.models.workflow import Workflow, WorkflowStatus
        db_session.add_all([
            Workflow(request="user1's own", status=WorkflowStatus.COMPLETED, user_id=r1.json()["data"]["id"]),
            Workflow(request="user2's own", status=WorkflowStatus.COMPLETED, user_id=r2.json()["data"]["id"])])
        await db_session.commit()

        resp1 = await api_client.get("/api/workflows", headers={"Authorization": f"Bearer {t1}"})
        resp2 = await api_client.get("/api/workflows", headers={"Authorization": f"Bearer {t2}"})
        assert [w["request"] for w in resp1.json()["data"]] == ["user1's own"]
        assert [w["request"] for w in resp2.json()["data"]] == ["user2's own"]

    async def test_workflow_detail_is_scoped_to_owner(self, api_client, db_session):
        """Regression: /api/workflows/{id} selected on id alone, so any account
        could read (and bill Double Check against) any other account's workflow."""
        from autornd.models.workflow import Workflow, WorkflowStatus

        owner = await api_client.post("/api/auth/register", json={
            "username": "owner", "email": "owner@test.com", "password": "testpass123"
        })
        owner_id = owner.json()["data"]["id"]
        owner_token = owner.json()["data"]["token"]

        other = await api_client.post("/api/auth/register", json={
            "username": "other", "email": "other@test.com", "password": "testpass123"
        })
        other_token = other.json()["data"]["token"]

        wf = Workflow(
            request="private to owner",
            status=WorkflowStatus.COMPLETED,
            user_id=owner_id,
        )
        db_session.add(wf)
        await db_session.commit()

        mine = await api_client.get(
            f"/api/workflows/{wf.id}", headers={"Authorization": f"Bearer {owner_token}"}
        )
        assert mine.status_code == 200
        assert mine.json()["data"]["request"] == "private to owner"

        theirs = await api_client.get(
            f"/api/workflows/{wf.id}", headers={"Authorization": f"Bearer {other_token}"}
        )
        assert theirs.status_code == 404, "another user's workflow must not be readable"

    async def test_doublecheck_routes_are_scoped_to_owner(self, api_client, db_session, monkeypatch):
        from autornd import config
        from autornd.models.workflow import Workflow, WorkflowStatus

        monkeypatch.setattr(config.settings, "model_premium", "vendor/premium")

        owner = await api_client.post("/api/auth/register", json={
            "username": "dcowner", "email": "dco@test.com", "password": "testpass123"
        })
        intruder = await api_client.post("/api/auth/register", json={
            "username": "dcother", "email": "dcx@test.com", "password": "testpass123"
        })
        intruder_token = intruder.json()["data"]["token"]

        wf = Workflow(
            request="premium spend target",
            status=WorkflowStatus.COMPLETED,
            user_id=owner.json()["data"]["id"],
        )
        db_session.add(wf)
        await db_session.commit()

        for path in (f"/api/workflows/{wf.id}/doublecheck/estimate",
                     f"/api/workflows/{wf.id}/doublecheck"):
            method = api_client.get if path.endswith("estimate") else api_client.post
            resp = await method(path, headers={"Authorization": f"Bearer {intruder_token}"})
            assert resp.status_code == 404, f"{path} leaked another user's workflow"


@pytest.mark.asyncio
class TestRegistrationInputContract:
    """Regression: username/email/password were bare `str` with no constraints,
    so an account could be created — and logged into — with an empty password."""

    @pytest.mark.parametrize("password", ["", "a", "short7c"])
    async def test_weak_passwords_rejected(self, api_client, password):
        resp = await api_client.post("/api/auth/register", json={
            "username": "weakpw", "email": "weak@test.com", "password": password
        })
        assert resp.status_code == 422

    async def test_malformed_email_rejected(self, api_client):
        resp = await api_client.post("/api/auth/register", json={
            "username": "bademail", "email": "not-an-email", "password": "testpass123"
        })
        assert resp.status_code == 422

    async def test_short_username_rejected(self, api_client):
        resp = await api_client.post("/api/auth/register", json={
            "username": "ab", "email": "ab@test.com", "password": "testpass123"
        })
        assert resp.status_code == 422


@pytest.mark.asyncio
class TestTheApiAnswersWhatItCannotServeWithAFourHundred:
    """Final audit, 2026-12-02 (slice 6): each of these answered 500, or answered with too much."""

    async def test_the_settings_never_show_a_database_password(self, api_client, monkeypatch):
        from autornd import config
        monkeypatch.setattr(config.settings, "database_url", "postgresql+asyncpg://user:s3cret@db.example/rnd")
        data = (await api_client.get("/api/settings")).json()["data"]
        assert "s3cret" not in data["database_url"] and "db.example" in data["database_url"]

    async def test_a_key_that_is_not_ascii_is_refused_not_crashed_on(self, api_client, monkeypatch):
        from autornd import config
        monkeypatch.setattr(config.settings, "api_key", "owner-key")
        resp = await api_client.get("/api/workflows", headers={"Authorization": "Bearer caf\u00e9".encode("latin-1")})
        assert resp.status_code != 500

    async def test_an_unknown_profile_is_a_404_and_changes_nothing(self, api_client):
        from autornd import config
        before = config.settings.autornd_profile
        resp = await api_client.put("/api/settings", json={"autornd_profile": "nonexistent"})
        assert resp.status_code == 404
        assert config.settings.autornd_profile == before
        assert (await api_client.post("/api/profiles/nonexistent")).status_code == 404

    async def test_an_id_the_database_cannot_hold_is_not_found(self, api_client):
        resp = await api_client.get("/api/workflows/99999999999999999999")
        assert resp.status_code == 404

    @pytest.mark.parametrize("query", ["limit=-1", "limit=0", "limit=100000", "offset=-5"])
    async def test_a_list_size_out_of_bounds_is_refused(self, api_client, query):
        assert (await api_client.get(f"/api/workflows?{query}")).status_code == 422

    async def test_a_sync_run_gives_back_its_place_at_the_gate(self, api_client, monkeypatch):
        from autornd.api import routes

        class Engine:
            def __init__(self, client, session):
                pass

            async def execute(self, request, workflow=None, workflow_file=None, **_):
                return workflow
        monkeypatch.setattr(routes, "WorkflowEngine", Engine)
        resp = await api_client.post("/api/workflows/sync", json={"request": "Size a 12 V fuse for a 4 A load."})
        assert resp.status_code == 200
        assert routes._run_gate.count() == 0


@pytest.mark.asyncio
class TestTheServerEndsStrandedRunsWhenItStarts:
    async def test_the_start_up_calls_the_sweep(self, monkeypatch):
        """Final audit, 2026-12-02: replacing the call with `stranded = 0` failed no test."""
        from unittest.mock import AsyncMock

        from autornd import main
        from autornd.routing import openrouter
        sweep = AsyncMock(return_value=0)
        monkeypatch.setattr(main, "init_db", AsyncMock())
        monkeypatch.setattr(main, "end_stranded_runs", sweep)
        monkeypatch.setattr(openrouter, "check_models", AsyncMock(side_effect=RuntimeError("offline")))
        async with main.lifespan(main.app):
            pass
        sweep.assert_awaited_once()


@pytest.fixture
def _fresh_throttle(monkeypatch):
    from autornd.api import routes
    monkeypatch.setattr(routes, "_login_throttle", None)


@pytest.mark.asyncio
class TestLoginResistsGuessing:
    """Audit of 2026-12-06 (F9): login was public and unthrottled, an unknown name
    skipped the hash (and so answered sooner), two registrations of one name at once
    answered 500, and passwords were hashed at 260,000 PBKDF2 rounds."""

    async def _register(self, api_client, name):
        resp = await api_client.post("/api/auth/register", json={
            "username": name, "email": f"{name}@test.com", "password": "testpass123"})
        assert resp.status_code == 201

    async def test_five_failures_lock_that_name_from_that_address(self, api_client, _fresh_throttle):
        await self._register(api_client, "guessed")
        for _ in range(5):
            bad = await api_client.post("/api/auth/login",
                                        json={"username": "guessed", "password": "wrong-guess"})
            assert bad.status_code == 401
        locked = await api_client.post("/api/auth/login",
                                       json={"username": "guessed", "password": "testpass123"})
        assert locked.status_code == 429
        assert "try again in" in locked.json()["detail"]

    async def test_a_good_login_clears_the_count(self, api_client, _fresh_throttle):
        await self._register(api_client, "forgetful")
        for _ in range(4):
            await api_client.post("/api/auth/login",
                                  json={"username": "forgetful", "password": "wrong-guess"})
        good = await api_client.post("/api/auth/login",
                                     json={"username": "forgetful", "password": "testpass123"})
        assert good.status_code == 200
        again = await api_client.post("/api/auth/login",
                                      json={"username": "forgetful", "password": "wrong-guess"})
        assert again.status_code == 401

    async def test_an_unknown_name_is_checked_against_a_hash(self, api_client, monkeypatch,
                                                             _fresh_throttle):
        from autornd.api import auth

        checked: list[str] = []
        real = auth.verify_password

        def _spy(password, hashed):
            checked.append(hashed)
            return real(password, hashed)

        monkeypatch.setattr(auth, "verify_password", _spy)
        resp = await api_client.post("/api/auth/login",
                                     json={"username": "nobody-here", "password": "whatever1"})
        assert resp.status_code == 401
        assert checked == [auth._NO_ACCOUNT_HASH]

    async def test_a_registration_that_loses_the_race_is_a_409(self, api_client, monkeypatch):
        """Both passed the duplicate check; the second insert met the unique constraint."""
        from sqlalchemy.ext.asyncio import AsyncSession

        await self._register(api_client, "racer")
        real = AsyncSession.execute

        async def _blind_check(self, statement, *args, **kwargs):
            result = await real(self, statement, *args, **kwargs)
            if "FROM users" in str(statement) and "INSERT" not in str(statement):
                class _Nothing:
                    def scalar_one_or_none(self):
                        return None
                return _Nothing()
            return result

        monkeypatch.setattr(AsyncSession, "execute", _blind_check)
        resp = await api_client.post("/api/auth/register", json={
            "username": "racer", "email": "racer2@test.com", "password": "testpass123"})
        assert resp.status_code == 409


class TestPasswordHashes:
    def test_a_new_hash_records_the_current_work_factor(self):
        from autornd.api.auth import PBKDF2_ITERATIONS, hash_password, needs_rehash, verify_password

        hashed = hash_password("correct horse")
        assert int(hashed.split("$")[1]) == PBKDF2_ITERATIONS >= 600_000
        assert verify_password("correct horse", hashed)
        assert not verify_password("wrong horse", hashed)
        assert not needs_rehash(hashed)

    def test_a_hash_from_before_still_verifies_and_is_marked_for_rewriting(self):
        import hashlib
        import os

        from autornd.api.auth import needs_rehash, verify_password

        salt = os.urandom(16)
        legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac(
            "sha256", b"correct horse", salt, 260_000).hex()
        assert verify_password("correct horse", legacy)
        assert needs_rehash(legacy)


@pytest.mark.asyncio
class TestALegacyHashIsRewrittenOnLogin:
    async def test_the_stored_hash_moves_to_the_current_factor(self, api_client, db_session,
                                                              _fresh_throttle):
        import hashlib
        import os

        from sqlalchemy import select

        from autornd.api.auth import PBKDF2_ITERATIONS
        from autornd.models.user import User

        salt = os.urandom(16)
        legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac(
            "sha256", b"testpass123", salt, 260_000).hex()
        db_session.add(User(username="oldtimer", email="old@test.com", password_hash=legacy))
        await db_session.commit()
        resp = await api_client.post("/api/auth/login",
                                     json={"username": "oldtimer", "password": "testpass123"})
        assert resp.status_code == 200
        user = (await db_session.execute(select(User).where(User.username == "oldtimer"))).scalar_one()
        assert user.password_hash.startswith(f"pbkdf2_sha256${PBKDF2_ITERATIONS}$")


class TestTheLoginThrottleStaysBounded:
    """Login is public: a caller sending a new name with every request must not grow
    the throttle's table without end (follow-up to the audit of 2026-12-06, F9)."""

    def test_the_table_never_holds_more_than_its_bound(self, monkeypatch):
        from autornd.api.auth import LoginThrottle

        monkeypatch.setattr(LoginThrottle, "MAX_KEYS", 50)
        throttle = LoginThrottle()
        for i in range(500):
            throttle.failed(("203.0.113.9", f"name-{i}"), now=1000.0 + i)
        assert len(throttle._failures) <= 50

    def test_a_locked_pair_survives_a_sweep_of_expired_ones(self, monkeypatch):
        from autornd.api.auth import LoginThrottle

        monkeypatch.setattr(LoginThrottle, "MAX_KEYS", 10)
        throttle = LoginThrottle()
        for i in range(10):
            throttle.failed(("198.51.100.1", f"old-{i}"), now=0.0)
        for _ in range(5):
            throttle.failed(("198.51.100.2", "target"), now=2000.0)
        assert throttle.retry_after(("198.51.100.2", "target"), now=2001.0) is not None
        assert all(not k[1].startswith("old-") for k in throttle._failures)
