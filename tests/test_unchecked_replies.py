"""A reply the phases do not validate cannot crash a paid run, and a workflow that would run wrongly is
refused at load (final audit, 2026-12-02, slice 2).

**Why.** The feasibility, domain-review and review phases read replies with no schema. A model's
`"blockers": null`, `"concerns": null`, `"findings": null` or a null or list `verdict` raised TypeError
after every reviewer had been paid, and the run ended blocked with no review. A triage that assigned
nobody raised IndexError at the implement node. The loader accepted a gate with no `on_fail` (the run
ended "completed" with its downstream nodes never run), a misspelt `on_exhausted_status`, a bound of -1,
and a loop that owns itself (the run completed with nothing run). Each test fails if the line it guards is
put back.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autornd.engine import phases
from autornd.graph.adapter import PhaseRunner
from autornd.graph.spec import SpecError, parse
from autornd.models.verdicts import PlanVerdict, TriageVerdict
from autornd.routing.openrouter import ModelResponse, OpenRouterClient
from autornd.specialists.registry import get_specialist
from tests.conftest import seal_double


def _client(reply: dict) -> OpenRouterClient:
    client = OpenRouterClient(api_key="test")

    async def chat_json(function, system_prompt, user_message, **kw):
        client._account(function, 0.001)
        return dict(reply), ModelResponse(content=json.dumps(reply), model="mock",
                                          prompt_tokens=1, completion_tokens=1, cost=0.001)
    client.chat_json = AsyncMock(side_effect=chat_json)
    return seal_double(client)


TRIAGE = TriageVerdict(domains=["backend"], risk="medium", specialists=["backend_engineer"], summary="s")
PLAN = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=["Backoff capped at 60s"])


class TestANullListIsNoEntries:
    async def test_null_blockers_in_a_feasibility_reply_are_none(self):
        _, blockers = await phases.run_plan_feasibility(
            _client({"feasible": True, "blockers": None, "concerns": None}), "add retry", TRIAGE, PLAN,
            [get_specialist("backend_engineer")])
        assert blockers == []

    async def test_a_string_of_blockers_is_not_read_letter_by_letter(self):
        _, blockers = await phases.run_plan_feasibility(
            _client({"feasible": True, "blockers": "none"}), "add retry", TRIAGE, PLAN,
            [get_specialist("backend_engineer")])
        assert blockers == []

    async def test_null_concerns_in_a_domain_review_are_none(self):
        concerns, critical, _ = await phases.run_domain_review(
            _client({"concerns": None}), "add retry", "done", [get_specialist("backend_engineer")])
        assert concerns == [] and critical is False

    def test_a_null_or_list_verdict_is_read_as_text(self):
        assert phases._words(None) == ""
        assert phases._words(["Ship.", None, "Fine."]) == "Ship. Fine."
        assert phases._items(None) == [] and phases._items("none") == []


class TestATriageThatAssignsNobodyStillHasABuilder:
    def test_the_domain_lead_builds_when_nobody_is_assigned(self):
        triage = SimpleNamespace(specialists=[], domains=["backend"])
        runner = SimpleNamespace(_triage=lambda state: triage, _primary_domain=lambda state: "backend")
        builders = PhaseRunner._builders(runner, state=None)
        assert len(builders) == 1
        lead, _ = phases.select_lead(builders, "backend")
        assert lead is builders[0]


def _ai(node_id, **extra):
    return {"id": node_id, "kind": "ai", "tier": "triage", "prompt": "triage", **extra}


class TestAWorkflowThatWouldRunWronglyIsRefusedAtLoad:
    def test_a_gate_with_no_on_fail_is_refused(self):
        with pytest.raises(SpecError, match="on_fail"):
            parse({"name": "w", "nodes": [_ai("a"), {"id": "g", "kind": "gate", "condition": "a.ok",
                                                     "depends_on": ["a"]}]})

    def test_a_misspelt_exhausted_status_is_refused(self):
        with pytest.raises(SpecError, match="terminal status"):
            parse({"name": "w", "nodes": [_ai("b"), {"id": "l", "kind": "ai", "body": ["b"], "until": "b.ok",
                                                     "max_iterations": 2, "on_exhausted_status": "escalted"}]})

    @pytest.mark.parametrize("bound", [-1, 0, True])
    def test_a_bound_that_is_not_a_positive_whole_number_is_refused(self, bound):
        with pytest.raises(SpecError, match="max_iterations"):
            parse({"name": "w", "nodes": [_ai("b"), {"id": "l", "kind": "ai", "body": ["b"], "until": "b.ok",
                                                     "max_iterations": bound}]})

    def test_a_loop_that_owns_itself_is_refused(self):
        with pytest.raises(SpecError, match="circle"):
            parse({"name": "w", "nodes": [_ai("b"), {"id": "l", "kind": "ai", "body": ["b", "l"],
                                                     "until": "b.ok", "max_iterations": 2}]})

    def test_a_node_that_is_not_a_mapping_is_refused(self):
        with pytest.raises(SpecError, match="mapping"):
            parse({"name": "w", "nodes": [_ai("a"), "b"]})
