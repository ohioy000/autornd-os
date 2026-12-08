"""The page reader is off in the two mathematics workflows (owner's ruling of 2026-12-08).

The serving plan of 2026-12-08: the reader stays on for the general harness, where
it serves lookup answers, and is off in exhaustive_deep and linear3. A context node
with readers: false clears it for its own lookup, so the lookup makes no reader
call even with MODEL_READER set; the stretches chosen by shared words are handed
on as before. Every other workflow keeps its readers.

Provider-free: the pages are served by a double, and the workflow tests run the
real graph and engine behind the recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

import glob
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from autornd.config import settings
from autornd.engine.workflow import WorkflowEngine
from autornd.graph.spec import load
from autornd.knowledge import research
from autornd.knowledge.research import readers_on
from tests.test_domain_workflow import DEFAULT, REQUEST, _double
from tests.test_reader_tier import TERMS, URL, reader_reply, served, tier  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
LINEAR3 = ROOT / "workflows" / "linear3.yaml"


@pytest.mark.asyncio
class TestTheLookupSkipsTheReader:
    async def test_off_no_reader_call_is_made_with_the_tier_set(self, monkeypatch, served):
        """Break-proof: take readers_on out of the reader gate in _read_documents
        and the reader is called."""
        tier(monkeypatch)
        client = AsyncMock()
        client.chat = AsyncMock(return_value=reader_reply([]))
        token = readers_on.set(False)
        try:
            quotes, docs = await research._read_documents(
                {URL: "p"}, TERMS, client, "what is the EIRP?")
        finally:
            readers_on.reset(token)
        client.chat.assert_not_called()
        assert "reader" not in docs[0]
        without, _ = await research._read_documents({URL: "p"}, TERMS)
        assert [q.text for q in quotes] == [q.text for q in without]

    async def test_on_by_default_the_reader_is_called_as_before(self, monkeypatch, served):
        tier(monkeypatch)
        client = AsyncMock()
        client.chat = AsyncMock(return_value=reader_reply([]))
        assert readers_on.get() is True
        await research._read_documents({URL: "p"}, TERMS, client, "what is the EIRP?")
        assert client.chat.await_count >= 1
        assert all(c.kwargs["function"] == "reader" for c in client.chat.await_args_list)


@pytest.mark.asyncio
class TestTheWorkflowSetsIt:
    async def _seen(self, db_session, monkeypatch, workflow_file=None):
        from autornd.graph import adapter
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        seen = []

        async def context(*a, **k):
            seen.append(readers_on.get())
            return ""

        monkeypatch.setattr(adapter, "build_phase_context", context)
        client, _ = _double()
        await WorkflowEngine(client, db_session).execute(REQUEST, workflow_file=workflow_file)
        return seen

    async def test_the_mathematics_context_node_turns_them_off_and_on_again(
            self, db_session, monkeypatch):
        """Break-proofs: the adapter never setting the arg, or never setting it
        back, each fail here."""
        assert await self._seen(db_session, monkeypatch) == [False]
        assert readers_on.get() is True

    async def test_linear3_turns_them_off(self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch, str(LINEAR3)) == [False]

    async def test_the_default_workflow_keeps_them(self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch, str(DEFAULT)) == [True]


class TestOnlyTheTwoMathematicsWorkflows:
    def test_exhaustive_deep_and_linear3_carry_the_arg_and_no_other_does(self):
        """Break-proof: remove the arg from either workflow and this fails."""
        off, named = [], []
        for path in sorted(glob.glob(str(ROOT / "workflows" / "*.yaml"))):
            for node in load(path).nodes:
                if "readers" in node.args:
                    named.append(Path(path).stem)
                    if node.args["readers"] is False and node.check == "build_context":
                        off.append(Path(path).stem)
        assert off == ["exhaustive_deep", "linear3"]
        assert named == off
