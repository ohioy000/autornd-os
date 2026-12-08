"""Empty, cut-off and reasoning-less replies are caught and put on the record (the serving plan of 2026-12-08).

Instrument repairs: each changes how reliably a call returns something and counts what it saw,
never what the harness concludes. From the December OpenRouter log: GLM 5.3 sent {} 65 times and
every one was accepted, so 28 of 43 runs lost a research step without a word; run 80 sent one
cut-off request three times to the provider that had cut it off, 24 minutes; and Together returned
0 reasoning tokens on every call that asked for reasoning. And a quarter of December's spend sat
on no phase row.

Each guarded line was proven by breaking it: {} accepted as before, the original payload re-sent
after a cut-off, every reply counted as reasoning-less, reasoning tokens read as 0, the call
record left unwritten, the node not set on a call, and migration 3 removed.
"""

from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from autornd.config import settings
from autornd.database import MIGRATIONS, SchemaTooNew, init_db
from autornd.routing import openrouter
from autornd.routing.openrouter import OpenRouterClient, ProviderFailure


def _reply(content: str, finish: str = "stop", provider: str = "Alpha",
           reasoning_tokens: int | None = None, completion: int = 10) -> dict:
    usage: dict = {"prompt_tokens": 5, "completion_tokens": completion, "cost": 0.001}
    if reasoning_tokens is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": usage, "provider": provider, "model": "vendor/research"}


class _Answer:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.request = None

    def json(self):
        return self._body


class _Scripted:
    """Answers each post with the next scripted reply: a body, or an error status."""

    is_closed = False

    def __init__(self, *replies):
        self.replies = list(replies)
        self.posts: list[dict] = []

    async def post(self, path, json):
        self.posts.append(copy.deepcopy(json))
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return _Answer(reply, {"error": {"message": "No endpoints found matching your data policy"}})
        return _Answer(200, reply)

    async def aclose(self):
        pass


@pytest.fixture
def quiet(monkeypatch):
    """No backoff waits, no serving settings: each test sets what it names."""
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    for name in ("openrouter_provider_order", "openrouter_provider_fallbacks",
                 "openrouter_quantizations", "openrouter_data_collection", "openrouter_zdr",
                 "openrouter_quantizations_skip", "openrouter_policy_exempt", "profile_models"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "openrouter_require_parameters", False)
    return monkeypatch


def _client(*replies) -> OpenRouterClient:
    client = OpenRouterClient(api_key="test")
    client._client = _Scripted(*replies)
    return client


async def _research(client, **kw):
    return await client.chat_json(function="research", system_prompt="s", user_message="u", **kw)


class TestAnEmptyObjectIsAnEmptyReply:
    async def test_an_empty_object_is_asked_again(self, quiet):
        client = _client(_reply("{}"), _reply('{"queries": ["a"]}'))
        data, _ = await _research(client)
        assert data == {"queries": ["a"]}
        assert len(client._client.posts) == 2
        assert client.retries_by_kind == {client.RETRY_EMPTY_REPLY: 1}
        assert client.lost_to_empty == []

    async def test_an_object_with_none_of_the_expected_keys_is_asked_again(self, quiet):
        client = _client(_reply('{"answer": "x"}'), _reply('{"queries": ["a"]}'))
        data, _ = await _research(client, expect_keys=("queries",))
        assert data == {"queries": ["a"]}
        assert len(client._client.posts) == 2

    async def test_an_object_with_one_expected_key_is_taken(self, quiet):
        client = _client(_reply('{"queries": []}'))
        data, _ = await _research(client, expect_keys=("queries", "other"))
        assert data == {"queries": []} and len(client._client.posts) == 1

    async def test_with_no_expected_keys_any_filled_object_is_taken(self, quiet):
        client = _client(_reply('{"anything": true}'))
        data, _ = await _research(client)
        assert data == {"anything": True} and len(client._client.posts) == 1

    async def test_when_the_retries_run_out_the_call_returns_what_it_did_before(self, quiet):
        """The conclusion path is unchanged: the caller gets the {} it always got, and the
        loss is on the record."""
        client = _client(_reply("{}"), _reply("{}"), _reply("{}", provider="Beta"))
        data, response = await _research(client)
        assert data == {}
        assert len(client._client.posts) == 3
        assert client.lost_to_empty == [{"function": "research", "provider": "Beta",
                                         "model": settings.model_research, "attempts": 3,
                                         "reply": "{}"}]
        assert [r["outcome"] for r in client.call_records] == ["empty_object"] * 3

    async def test_a_failed_retry_leaves_the_empty_object_standing(self, quiet):
        """A retry this repair added must not fail a call that had a reply."""
        client = _client(_reply("{}"), 500, 500)
        data, _ = await _research(client)
        assert data == {}
        assert len(client.lost_to_empty) == 1

    async def test_the_research_step_falls_back_as_it_always_has(self, quiet):
        from autornd.knowledge.context import expand_queries
        client = _client(_reply("{}"), _reply('{"unrelated": 1}'), _reply("{}"))
        queries = await expand_queries(client, "Size the fuse.")
        assert queries == ["Size the fuse."]
        assert len(client._client.posts) == 3
        assert client.lost_to_empty and client.lost_to_empty[0]["function"] == "research"

    async def test_the_three_research_calls_name_their_keys(self, quiet, monkeypatch):
        from autornd.knowledge import context
        seen: list[tuple] = []

        async def chat_json(**kw):
            seen.append(kw.get("expect_keys"))
            raise RuntimeError("stop here")

        client = OpenRouterClient(api_key="test")
        client.chat_json = chat_json
        await context.expand_queries(client, "r")
        await context.analyze_request(client, "r")
        chunks = [{"tag": "t", "text": "x", "distance": 0.1}]
        await context.synthesize_briefing(client, "r", chunks)
        assert seen == [("queries",),
                        ("objective", "unknowns", "blocking_unknowns", "assumptions",
                         "considerations"),
                        ("briefing", "gaps", "blocking_gaps")]


class TestACutOffIsNotResentAsIs:
    CUT = dict(content="", finish="length", completion=32768)

    async def test_the_next_attempt_ignores_the_provider_that_cut_it_off(self, quiet):
        client = _client(_reply(**self.CUT, provider="Deep Infra"), _reply('{"queries": ["a"]}'))
        data, _ = await _research(client)
        assert data == {"queries": ["a"]}
        first, second = client._client.posts
        assert "provider" not in first
        assert second["provider"] == {"ignore": ["deep-infra"]}

    async def test_a_second_cut_off_ignores_both(self, quiet):
        client = _client(_reply(**self.CUT, provider="Alpha"), _reply(**self.CUT, provider="Beta"),
                         _reply('{"queries": ["a"]}'))
        await _research(client)
        assert client._client.posts[2]["provider"]["ignore"] == ["alpha", "beta"]

    async def test_a_one_provider_seat_fails_after_one_attempt(self, quiet):
        quiet.setattr(settings, "openrouter_provider_order", "research:alpha/fp8")
        client = _client(_reply(**self.CUT, provider="Alpha"))
        with pytest.raises(ProviderFailure) as failed:
            await _research(client)
        assert len(client._client.posts) == 1
        assert "finish_reason=length" in str(failed.value)
        assert client.provider_failures[0]["attempts"] == 1

    async def test_an_order_with_another_provider_tries_it(self, quiet):
        quiet.setattr(settings, "openrouter_provider_order", "research:alpha/fp8,research:beta")
        client = _client(_reply(**self.CUT, provider="Alpha"), _reply('{"queries": ["a"]}'))
        await _research(client)
        assert client._client.posts[1]["provider"] == {
            "order": ["alpha/fp8", "beta"], "allow_fallbacks": False, "ignore": ["alpha"]}

    async def test_when_the_router_has_no_other_the_cut_off_error_stands(self, quiet):
        client = _client(_reply(**self.CUT, provider="Alpha"), 404)
        with pytest.raises(ProviderFailure) as failed:
            await _research(client)
        assert len(client._client.posts) == 2
        assert "finish_reason=length" in str(failed.value)
        assert "404" not in str(failed.value)

    async def test_a_blank_reply_that_was_not_cut_off_is_asked_again_as_before(self, quiet):
        client = _client(_reply("", finish="stop"), _reply('{"queries": ["a"]}'))
        await _research(client)
        assert "provider" not in client._client.posts[1]


class TestIgnoredReasoningIsCounted:
    async def _call(self, reasoning, reply):
        client = _client(reply)
        await client.chat(function="research", system_prompt="s", user_message="u",
                          reasoning=reasoning)
        return client

    async def test_a_reply_with_no_reasoning_to_a_call_that_asked_is_counted(self, quiet):
        client = await self._call({"effort": "xhigh"}, _reply("x", provider="Together"))
        assert client.no_reasoning_by_provider == {"Together": 1}
        assert client.no_reasoning_by_function == {"research": 1}

    async def test_a_reported_zero_is_counted_too(self, quiet):
        client = await self._call({"effort": "medium"},
                                  _reply("x", provider="Together", reasoning_tokens=0))
        assert client.no_reasoning_by_provider == {"Together": 1}

    @pytest.mark.parametrize("reasoning", [None, {"enabled": False}, {"effort": "none"}])
    async def test_a_call_that_asked_for_none_is_not(self, quiet, reasoning):
        client = await self._call(reasoning, _reply("x", provider="Together"))
        assert client.no_reasoning_by_provider == {}

    async def test_a_reply_that_reasoned_is_not_and_its_tokens_are_summed(self, quiet):
        client = await self._call({"effort": "xhigh"},
                                  _reply("x", provider="Alpha", reasoning_tokens=500))
        assert client.no_reasoning_by_provider == {}
        assert client.reasoning_tokens_by_function == {"research": 500}

    async def test_counting_never_changes_the_reply(self, quiet):
        client = await self._call({"effort": "xhigh"}, _reply("x", provider="Together"))
        assert len(client._client.posts) == 1
        assert client.retries_by_kind == {}


class TestReasoningTokensAreRead:
    async def test_they_reach_the_response_and_the_call_record(self, quiet):
        client = _client(_reply('{"queries": ["a"]}', reasoning_tokens=1234))
        _, response = await _research(client, reasoning={"effort": "xhigh"})
        assert response.reasoning_tokens == 1234
        (row,) = client.take_call_records()
        assert row["reasoning_tokens"] == 1234 and row["effort"] == "xhigh"
        assert row["provider"] == "Alpha" and row["outcome"] == "ok" and row["attempt"] == 1

    async def test_every_attempt_has_its_own_row(self, quiet):
        client = _client(_reply(""), _reply("not json"), _reply('{"queries": ["a"]}'))
        await _research(client)
        rows = client.take_call_records()
        assert [(r["attempt"], r["outcome"]) for r in rows] == [
            (1, "empty"), (2, "parse_failure"), (3, "ok")]
        assert client.take_call_records() == [], "a take empties the record"

    async def test_a_failed_attempt_has_a_row(self, quiet):
        client = _client(500)
        with pytest.raises(httpx.HTTPStatusError):
            await client.chat(function="research", system_prompt="s", user_message="u")
        (row,) = client.take_call_records()
        assert row["outcome"].startswith("failed")

    async def test_the_ranker_and_decision_calls_have_rows(self, quiet):
        client = _client({"results": [], "usage": {"total_tokens": 7, "cost": 0.0002}})
        await client.rerank("vendor/reranker", "q", ["a"], 1)
        (row,) = client.take_call_records()
        assert (row["tier"], row["prompt_tokens"], row["cost"]) == ("ranker", 7, 0.0002)

    async def test_a_call_inside_a_node_is_put_against_it(self, quiet):
        from types import SimpleNamespace

        from autornd.graph.adapter import PhaseRunner

        client = _client(_reply('{"queries": ["a"]}'))
        runner = PhaseRunner(client)

        async def _phase_probe(node, state):
            await _research(client)
            return SimpleNamespace(model_dump=lambda: {}), []

        runner._phase_probe = _phase_probe
        runner._record = lambda *a, **k: None
        node = SimpleNamespace(id="lookup_node", prompt="probe", args={})
        await runner.run_ai(node, SimpleNamespace())
        (row,) = client.take_call_records()
        assert row["phase"] == "lookup_node"
        assert openrouter.call_phase.get() is None, "the node is reset after it ends"


class TestTheCallRecordIsWritten:
    async def test_the_engine_writes_the_rows_and_the_api_returns_them(
            self, quiet, db_session, api_client):
        from autornd.engine.workflow import WorkflowEngine
        from autornd.models.workflow import CallRecord, Workflow

        client = _client(_reply('{"queries": ["a"]}', reasoning_tokens=321))
        await _research(client, reasoning={"effort": "xhigh"})
        workflow = Workflow(request="r")
        db_session.add(workflow)
        await db_session.flush()
        engine = WorkflowEngine(client, db_session)
        engine._add_call_records(workflow.id)
        await db_session.commit()
        rows = (await db_session.execute(select(CallRecord))).scalars().all()
        assert [(r.tier, r.reasoning_tokens, r.provider) for r in rows] == [
            ("research", 321, "Alpha")]
        calls = (await api_client.get(f"/api/workflows/{workflow.id}")).json()["data"]["calls"]
        assert calls[0]["reasoning_tokens"] == 321 and calls[0]["effort"] == "xhigh"

    async def test_a_node_write_carries_the_calls_made_before_it(self, quiet, db_session):
        """The engine's progress write, the one each finished node makes, adds the rows."""
        from autornd.engine.workflow import WorkflowEngine
        from autornd.models.workflow import CallRecord, Workflow

        client = _client(_reply('{"queries": ["a"]}'))
        engine = WorkflowEngine(client, db_session)
        await _research(client)
        workflow = Workflow(request="r")
        db_session.add(workflow)
        await db_session.flush()
        item = {"node_id": "context", "verdict": {}, "responses": [], "iteration": 1,
                "written": False}
        await engine._write_progress(workflow, item)
        rows = (await db_session.execute(select(CallRecord))).scalars().all()
        assert len(rows) == 1 and rows[0].workflow_id == workflow.id


class TestTheCallRecordMigration:
    def _engine(self, tmp_path):
        return create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")

    async def test_a_database_at_step_two_gets_the_table(self, tmp_path):
        eng = self._engine(tmp_path)
        async with eng.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER, note TEXT)"))
            await conn.execute(text("INSERT INTO schema_version VALUES (1, 2, 'step two')"))
            await conn.run_sync(MIGRATIONS[3])
            tables = {r[0] for r in await conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type = 'table'"))}
            indexes = {r[0] for r in await conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type = 'index'"))}
        assert "call_records" in tables and "ix_call_records_workflow_id" in indexes
        await eng.dispose()

    async def test_the_step_is_safe_on_a_database_that_has_the_table(self, tmp_path):
        eng = self._engine(tmp_path)
        await init_db(eng)
        async with eng.begin() as conn:
            await conn.execute(text(
                "INSERT INTO call_records (workflow_id, tier, prompt_tokens, completion_tokens, "
                "reasoning_tokens, attempt, cost, outcome, created_at) "
                "VALUES (1, 'research', 1, 1, 0, 1, 0, 'ok', '2026-12-08 00:00:00')"))
            await conn.run_sync(MIGRATIONS[3])
            kept = (await conn.execute(text("SELECT tier FROM call_records"))).all()
            version = (await conn.execute(text("SELECT version FROM schema_version"))).scalar()
        assert kept == [("research",)] and version == 3
        await eng.dispose()

    async def test_a_newer_database_is_still_refused(self, tmp_path):
        eng = self._engine(tmp_path)
        await init_db(eng)
        async with eng.begin() as conn:
            await conn.execute(text("UPDATE schema_version SET version = 4"))
        with pytest.raises(SchemaTooNew):
            await init_db(eng)
        await eng.dispose()
