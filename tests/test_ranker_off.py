"""The ranker is off in the two mathematics workflows (owner's ruling of 2026-12-10).

The ranker stays on for the general harness and is off in exhaustive_deep and
linear3, whose pages are self-contained: there it chose among earlier runs'
stored passages and billed the whole page once per candidate ('$0.063' to
'$0.076' a P41 run). A context node with ranker: false clears it for its own
lookup, which makes no ranking call and keeps the candidates in
embedding-distance order. Every other workflow keeps its ranker.

Provider-free: the ranking client is a double, and the workflow tests run the
real graph and engine behind the recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

import glob
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import autornd.knowledge.context as ctx
from autornd.config import settings
from autornd.engine.workflow import WorkflowEngine
from autornd.graph.spec import load
from autornd.knowledge.context import ranker_on
from tests.test_domain_workflow import DEFAULT, REQUEST, _double

ROOT = Path(__file__).resolve().parent.parent
LINEAR3 = ROOT / "workflows" / "linear3.yaml"

CANDIDATES = [
    {"text": f"chunk {i}", "tag": f"t{i}", "source": "s", "distance": i / 10}
    for i in range(8)
]


def _ranking_client():
    client = AsyncMock()
    client.rerank = AsyncMock(return_value=[(6, 0.98), (1, 0.4)])
    client.chat_json = AsyncMock(return_value=({"ranking": [5, 0]}, None))
    return client


@pytest.mark.asyncio
class TestTheLookupSkipsTheRanker:
    async def test_off_no_ranking_call_is_made_and_distance_order_is_kept(
            self, monkeypatch):
        """Break-proof: take ranker_on out of the early return in rerank_chunks
        and the rerank model is called."""
        monkeypatch.setattr(ctx, "_rerank_mode", None)
        client = _ranking_client()
        token = ranker_on.set(False)
        try:
            out = await ctx.rerank_chunks(client, "q", CANDIDATES, keep=2)
        finally:
            ranker_on.reset(token)
        client.rerank.assert_not_called()
        client.chat_json.assert_not_called()
        assert [c["tag"] for c in out] == ["t0", "t1"]

    async def test_on_by_default_the_ranker_is_called_as_before(self, monkeypatch):
        monkeypatch.setattr(ctx, "_rerank_mode", None)
        client = _ranking_client()
        assert ranker_on.get() is True
        out = await ctx.rerank_chunks(client, "q", CANDIDATES, keep=2)
        assert client.rerank.await_count == 1
        assert [c["tag"] for c in out] == ["t6", "t1"]


@pytest.mark.asyncio
class TestTheWorkflowSetsIt:
    async def _seen(self, db_session, monkeypatch, workflow_file=None):
        from autornd.graph import adapter
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        seen = []

        async def context(*a, **k):
            seen.append(ranker_on.get())
            return ""

        monkeypatch.setattr(adapter, "build_phase_context", context)
        client, _ = _double()
        await WorkflowEngine(client, db_session).execute(REQUEST, workflow_file=workflow_file)
        return seen

    async def test_the_mathematics_context_node_turns_it_off_and_on_again(
            self, db_session, monkeypatch):
        """Break-proofs: the adapter never setting the arg, or never setting it
        back, each fail here."""
        assert await self._seen(db_session, monkeypatch) == [False]
        assert ranker_on.get() is True

    async def test_linear3_turns_it_off(self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch, str(LINEAR3)) == [False]

    async def test_the_default_workflow_keeps_it(self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch, str(DEFAULT)) == [True]


class TestOnlyTheTwoMathematicsWorkflows:
    def test_exhaustive_deep_and_linear3_carry_the_arg_and_no_other_does(self):
        """Break-proof: remove the arg from either workflow and this fails."""
        off, named = [], []
        for path in sorted(glob.glob(str(ROOT / "workflows" / "*.yaml"))):
            for node in load(path).nodes:
                if "ranker" in node.args:
                    named.append(Path(path).stem)
                    if node.args["ranker"] is False and node.check == "build_context":
                        off.append(Path(path).stem)
        assert off == ["exhaustive_deep", "linear3"]
        assert named == off
