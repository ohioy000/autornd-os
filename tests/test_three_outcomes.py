"""The owner's three outcomes (ruling of 2026-12-05).

- **Completed:** at least one ask answered with a proof or a reproducible
  computation, and nothing claimed fails a check; the delivery lists which
  asks were answered and which remain open.
- **Partial:** no ask answered, but a proved lemma or reduction.
- **Blocked:** nothing usable, or a claim that fails a check.

The measured reason: on P3 v6 (runs 34 and 35, 2026-12-04) the same green
answer to one ask was blocked because the model listed the asks it left open,
and run 36 completed only because it listed one; the outcome turned on how
many asks were named, not on the answer. The owner chose a typed `answered`
field, a typed `proved` list, and the recompute vote as the check a claim
can fail.

Provider-free: the real graph runs behind the recording double of
tests/test_recompute_vote.py.
"""

from __future__ import annotations

from typing import Any

import pytest

from autornd.graph.checks import answer_claims_hold, blocked_on_unmet
from autornd.graph.spec import load
from autornd.models.verdicts import ImplementVerdict
from autornd.routing import openrouter
from autornd.routing.openrouter import OpenRouterClient
from tests.test_recompute_vote import ASKS, REQUEST, SUMMARY, _drive

WORKFLOW = "workflows/answer-and-recompute.yaml"


class TestTheVerdictFields:
    def test_both_default_to_empty_so_every_recorded_verdict_still_parses(self):
        v = ImplementVerdict(done=True, summary="s")
        assert v.answered == [] and v.proved == []

    def test_a_null_is_nothing_claimed(self):
        v = ImplementVerdict(done=True, summary="s", answered=None, proved=None)
        assert v.answered == [] and v.proved == []

    def test_answered_names_an_ask_as_blocked_on_does(self):
        v = ImplementVerdict(done=True, summary="s",
                             answered=[{"ask": 2, "why": "by computation"}, 3])
        assert [(a.ask, a.why) for a in v.answered] == [(2, "by computation"), (3, "")]

    def test_proved_keeps_statements_and_drops_empty_ones(self):
        v = ImplementVerdict(done=True, summary="s", proved=["Lemma 1.", "", "  ", None])
        assert v.proved == ["Lemma 1."]
        assert ImplementVerdict(done=True, summary="s", proved="One lemma.").proved == [
            "One lemma."]


class TestTheBlockedCheck:
    def _check(self, blocked_on, answered=None, proved=None):
        return blocked_on_unmet(blocked_on=blocked_on, asks=ASKS, request=REQUEST,
                                answered=answered, proved=proved)

    def test_a_run_that_blocks_on_one_ask_but_answers_another_passes(self):
        r = self._check([{"ask": 1, "why": "open"}], answered=[{"ask": 2}])
        assert r.passed is True
        assert r.data["answered"] == [2]
        assert r.data["open"] == [{"ask": 1, "why": "open"}]
        assert r.data["partial"] is False

    def test_an_ask_both_answered_and_blocked_answers_nothing(self):
        r = self._check([{"ask": 1, "why": "open"}], answered=[{"ask": 1}])
        assert r.passed is False
        assert r.data["answered"] == []

    def test_an_answered_entry_that_names_no_ask_answers_nothing(self):
        r = self._check([{"ask": 1, "why": "open"}], answered=[{"why": "something"}])
        assert r.passed is False

    def test_no_ask_answered_but_a_lemma_proved_is_partial(self):
        r = self._check([{"ask": 1}, {"ask": 2}], proved=["A reduction."])
        assert r.passed is False and r.data["partial"] is True

    def test_no_ask_answered_and_nothing_proved_is_blocked_not_partial(self):
        r = self._check([{"ask": 1}, {"ask": 2}])
        assert r.passed is False and r.data["partial"] is False

    def test_a_caller_that_passes_neither_reads_exactly_as_before(self):
        before = blocked_on_unmet(blocked_on=[{"ask": 1}], asks=ASKS, request=REQUEST)
        assert before.passed is False and before.data["partial"] is False
        clean = blocked_on_unmet(blocked_on=[], asks=ASKS, request=REQUEST)
        assert clean.passed is True and clean.data["partial"] is False


class TestTheClaimsCheck:
    VOTE = {"flagged": True, "disagreements": [
        {"ask": 1, "answer": 100.0, "majority": 200.0, "support": 3}]}

    def test_a_disagreement_on_a_claimed_ask_fails(self):
        r = answer_claims_hold(vote=self.VOTE, open=[], cleared=[])
        assert r.passed is False and r.data["disputed"] == [1]

    def test_a_disagreement_on_an_open_ask_is_only_a_note(self):
        r = answer_claims_hold(vote=self.VOTE, open=[{"ask": 1, "why": ""}], cleared=[])
        assert r.passed is True

    def test_a_disagreement_same_meaning_cleared_is_only_a_note(self):
        r = answer_claims_hold(vote=self.VOTE, open=[], cleared=["ask 1"])
        assert r.passed is True

    def test_a_skipped_or_missing_vote_passes(self):
        assert answer_claims_hold(vote={"skipped": True}, open=[], cleared=[]).passed
        assert answer_claims_hold(vote=None, open=None, cleared=None).passed


def _router(implement: dict[str, Any], samples: list[float]):
    """The answer-and-recompute double, with the implement reply given."""

    def route(user_message: str, calls: list[dict[str, str]]):
        if user_message.startswith("Classify this engineering request"):
            return {"domains": ["backend"], "risk": "medium",
                    "specialists": ["backend_engineer"], "summary": "A sizing question."}
        if user_message.startswith("List what this request asks"):
            return {"asks": [{"quote": a["quote"], "kind": a["kind"]} for a in ASKS]}
        if user_message.startswith("Produce the answer to the following request"):
            return {"reasoning": "r", "green": True, "red_cause": None,
                    "summary": SUMMARY, **implement}
        if user_message.startswith(REQUEST):
            index = sum(1 for c in calls if c["function"] == "recompute") - 1
            return {"results": [{"ask": 1, "value": samples[index], "unit": "s"},
                                {"ask": 2, "value": "yes", "unit": ""}]}
        raise AssertionError(f"unrouted prompt: {user_message[:80]}")

    return route


@pytest.fixture
def _recompute_tier(monkeypatch):
    monkeypatch.setattr(openrouter.settings, "model_recompute", "vendor/recompute-tier")
    monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "recompute", "vendor/recompute-tier")


RESULTS = [{"ask": 1, "value": 200.0, "unit": "s"}, {"ask": 2, "value": "yes", "unit": ""}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_recompute_tier", "calculation_request")
class TestTheRun:
    async def test_one_ask_answered_and_one_open_completes_and_delivers_the_answer(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [{"ask": 2, "why": "open"}],
            "answered": [{"ask": 1, "why": "computed"}], "results": RESULTS},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "completed"
        assert state.outputs["blocked_check"]["answered"] == [1]

    async def test_the_default_workflows_answer_is_asked_for_both_fields(self):
        _, _, calls = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [], "results": RESULTS},
            [200.0, 200.0, 200.0]), REQUEST)
        implement = next(c["user"] for c in calls if c["user"].startswith(
            "Produce the answer to the following request"))
        assert "- answered:" in implement and "- proved:" in implement

    async def test_no_ask_answered_but_a_lemma_proved_ends_partial(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [{"ask": 1}, {"ask": 2}],
            "proved": ["A reduction to one case."], "results": []},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "partial"

    async def test_no_ask_answered_and_nothing_proved_ends_blocked(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [{"ask": 1}, {"ask": 2}], "results": []},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "blocked"

    async def test_not_done_with_a_lemma_proved_ends_partial(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": False, "blocked_on": [], "proved": ["Lemma 1."],
            "results": RESULTS}, [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "partial"

    async def test_not_done_with_nothing_proved_ends_blocked(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": False, "blocked_on": [], "results": RESULTS},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "blocked"

    async def test_a_vote_disputing_a_claimed_ask_blocks(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [],
            "results": [{"ask": 1, "value": 100.0, "unit": "s"},
                        {"ask": 2, "value": "yes", "unit": ""}]},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "blocked"
        assert state.outputs["claims_hold"]["disputed"] == [1]

    async def test_a_vote_disputing_only_an_open_ask_completes(self):
        state, _, _ = await _drive(load(WORKFLOW), _router({
            "done": True, "blocked_on": [{"ask": 1, "why": "open"}],
            "answered": [{"ask": 2}],
            "results": [{"ask": 1, "value": 100.0, "unit": "s"},
                        {"ask": 2, "value": "yes", "unit": ""}]},
            [200.0, 200.0, 200.0]), REQUEST)
        assert state.status == "completed"


@pytest.mark.asyncio
class TestThePrompt:
    async def _prompt(self, outcomes: bool) -> str:
        from unittest.mock import AsyncMock

        from autornd.engine.phases import run_implement
        from autornd.models.verdicts import PlanVerdict, SpecialistRole
        from autornd.specialists.base import Specialist
        from tests.conftest import make_mock_response

        lead = Specialist(role=SpecialistRole.SYSTEMS_ARCHITECT, name="Lead", domain="x",
                          system_prompt="s", router_function="engineering")
        plan = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=[])
        seen: list[str] = []
        reply = {"done": True, "green": True, "summary": "w"}

        async def cap(function, system_prompt, user_message, **kw):
            seen.append(user_message)
            return reply, make_mock_response(reply)

        client = OpenRouterClient(api_key="test")
        client.chat_json = AsyncMock(side_effect=cap)
        await run_implement(client, REQUEST, plan, [lead], 1, outcomes=outcomes)
        return seen[0]

    async def test_a_node_that_asks_gets_both_fields(self):
        p = await self._prompt(True)
        assert "- answered:" in p and "- proved:" in p
        assert "goes in blocked_on, not in answered" in p

    async def test_a_node_that_does_not_ask_is_byte_identical_to_before(self):
        p = await self._prompt(False)
        assert "- answered:" not in p and "- proved:" not in p
        assert "In answered" not in p


class TestTheDelivery:
    def test_a_partial_runs_answer_is_delivered_with_its_outcome(self):
        import json
        from datetime import datetime, timezone
        from types import SimpleNamespace

        from autornd.api.routes import _detail
        from autornd.models.workflow import WorkflowStatus

        now = datetime.now(timezone.utc)
        verdict = {"done": True, "summary": "the proof", "blocked_on": [{"ask": 1, "why": "x"}],
                   "answered": [], "proved": ["Lemma 1."], "results": []}
        phase = SimpleNamespace(phase="implement", verdict_json=json.dumps(verdict),
                                created_at=now, iteration=1, model_used="m", cost=0.0, id=1)
        w = SimpleNamespace(id=1, request=REQUEST, status=WorkflowStatus.PARTIAL,
                            risk_level=None, iteration=1, created_at=now, updated_at=now,
                            total_cost=0.0, unreconciled_liability=0.0, error="Partial",
                            phases=[phase])
        d = _detail(w)
        assert d.answer == "the proof"
        assert d.outcome == {"answered": [], "open": [{"ask": 1, "why": "x"}],
                             "proved": ["Lemma 1."]}
