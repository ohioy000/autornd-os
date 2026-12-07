"""linear3, the linear mathematics workflow (owner's ruling of 2026-12-07).

The same base as exhaustive_deep, with no loop: the premium model answers
once, the recompute tier reviews the answer, and the check tier reviews the
answer and the first review. Each step checks the last, and the gates wait for
both reviews, so the run finishes at the end of the line.

Provider-free: the reviews are scripted; the real graph and engine run behind
the recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from autornd.config import settings
from autornd.engine import compute_check
from autornd.engine.workflow import WorkflowEngine
from autornd.graph.spec import load
from autornd.models.workflow import WorkflowStatus
from tests.test_domain_workflow import REQUEST, WRITES, _double

ROOT = Path(__file__).resolve().parent.parent
LINEAR3 = ROOT / "workflows" / "linear3.yaml"
DEEP = ROOT / "workflows" / "exhaustive_deep.yaml"


class TestTheShape:
    def test_it_is_offered_and_has_no_loop(self):
        spec = load(LINEAR3)
        assert spec.offered is True and spec.name == "linear3"
        assert all(not n.body for n in spec.nodes)

    def test_each_review_checks_the_last(self):
        by_id = {n.id: n for n in load(LINEAR3).nodes}
        first, last = by_id["first_review"], by_id["compute_check"]
        assert first.tier == "recompute" and first.depends_on == ["implement"]
        assert first.args == {"review": True, "reviewer": "recompute"}
        assert last.tier == "check" and last.depends_on == ["first_review"]
        assert last.args == {"review": True, "after": "first_review"}

    def test_the_gates_wait_for_both_reviews(self):
        by_id = {n.id: n for n in load(LINEAR3).nodes}
        for node in ("blocked_check", "answer_end", "coverage", "consistency"):
            assert by_id[node].depends_on == ["compute_check"], node

    def test_the_base_is_exhaustive_deeps(self):
        deep = {n.id: n for n in load(DEEP).nodes}
        for n in load(LINEAR3).nodes:
            if n.id in ("triage", "asks", "asks_anchored", "context",
                        "request_switches", "implement"):
                assert n == deep[n.id], n.id


@pytest.mark.asyncio
class TestTheLine:
    async def _run(self, db_session, monkeypatch, first, recompute="vendor/step"):
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "compute_check_enabled", True)
        monkeypatch.setattr(OpenRouterClient, "check_model", lambda self: "vendor/check")
        monkeypatch.setattr(OpenRouterClient, "recompute_model", lambda self: recompute)
        self.reviews: list[tuple[str, str]] = []

        async def review(client, question, answer, function="check"):
            self.reviews.append((function, answer))
            failed = function == "recompute" and first
            return {"skipped": False, "mode": "review",
                    "outcome": "failed" if failed else "held",
                    "claims": first if failed else []}, []

        monkeypatch.setattr(compute_check, "run_compute_review", review)
        client, calls = _double()
        row = await WorkflowEngine(client, db_session).execute(
            REQUEST, workflow_file=str(LINEAR3))
        return row, [c for c in calls if c["user"].startswith(WRITES)]

    async def test_premium_then_recompute_then_check_once_each(self, db_session, monkeypatch):
        row, written = await self._run(db_session, monkeypatch, ["ask 1: gap in case 2"])
        assert len(written) == 1
        assert [f for f, _ in self.reviews] == ["recompute", "check"]
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_the_last_review_reads_the_first_reviews_findings(
            self, db_session, monkeypatch):
        await self._run(db_session, monkeypatch, ["ask 1: gap in case 2"])
        first, last = self.reviews[0][1], self.reviews[1][1]
        assert "FIRST REVIEWER'S FINDINGS" not in first
        assert "FIRST REVIEWER'S FINDINGS" in last and "- ask 1: gap in case 2" in last

    async def test_with_no_recompute_model_the_first_review_skips(
            self, db_session, monkeypatch):
        row, _ = await self._run(db_session, monkeypatch, [], recompute=None)
        assert [f for f, _ in self.reviews] == ["check"]
        assert "(it found none)" in self.reviews[0][1]
        assert row.status is WorkflowStatus.COMPLETED, row.error
