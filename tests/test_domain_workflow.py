"""A workflow per domain (owner's rulings of 2026-12-05).

Each domain gets its own wiring. A profile's domain entry may name an offered
workflow (`workflow:` beside `lead:`); a request that names no workflow runs
the default until triage names its domain, then goes on in the workflow its
first domain names, keeping triage's verdict. A workflow the request names
itself is run as named. The first is mathematics: `workflows/exhaustive_deep.yaml`
is answer-and-recompute with the answer written by applied_mathematician,
named outright, on the premium tier, and with no recompute.

The measured reason: run 47 (2026-12-05) was triaged into the mathematics
domain with an invented role, research_mathematician. The declared lead was
never staffed, so the invented role led as a generalist on the engineering
tier and was cut off three times at 32,768 tokens.

Provider-free: the real graph and the real engine run behind a recording
double.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from autornd.config import settings
from autornd.engine.workflow import (WorkflowEngine, WorkflowNotOffered,
                                     domain_workflow, pinned_roles)
from autornd.graph.executor import GraphExecutor
from autornd.graph.spec import load, parse
from autornd.models.verdicts import TriageVerdict
from autornd.models.workflow import WorkflowStatus
from autornd.profiles import get_profile
from autornd.routing.openrouter import OpenRouterClient
from tests.conftest import make_mock_response, seal_double
from tests.test_graph import ScriptedRunner

ROOT = Path(__file__).resolve().parent.parent
MATHEMATICS = ROOT / "workflows" / "exhaustive_deep.yaml"
DEFAULT = ROOT / "workflows" / "answer-and-recompute.yaml"


def _triage(*domains: str, specialists=("research_mathematician",)) -> TriageVerdict:
    return TriageVerdict(domains=list(domains), risk="medium",
                         specialists=list(specialists), summary="s")


class TestTheProfileNamesTheWorkflow:
    def test_mathematics_names_its_own_workflow(self):
        assert get_profile().get_domain_workflow("mathematics") == "exhaustive_deep"

    def test_a_domain_that_names_none_has_none(self):
        assert get_profile().get_domain_workflow("backend") is None
        assert get_profile().get_domain_workflow("no_such_domain") is None

    def test_the_first_domain_naming_a_workflow_decides(self):
        domain, path = domain_workflow(_triage("mathematics", "backend"),
                                       "answer-and-recompute")
        assert domain == "mathematics"
        assert Path(path) == MATHEMATICS

    def test_a_later_domain_naming_one_hands_over(self):
        # Run 80 (P24): triaged machine_learning, mathematics. Under the first
        # domain only it stayed on the default and blocked (owner's ruling of
        # 2026-12-06 corrects this test, which pinned that reading).
        domain, path = domain_workflow(_triage("backend", "mathematics"),
                                       "answer-and-recompute")
        assert domain == "mathematics"
        assert Path(path) == MATHEMATICS

    def test_the_earliest_of_two_naming_domains_wins(self, monkeypatch):
        monkeypatch.setitem(get_profile().domains, "backend",
                            {"lead": "systems_architect", "workflow": "verify-first"})
        domain, path = domain_workflow(_triage("mathematics", "backend"),
                                       "answer-and-recompute")
        assert domain == "mathematics"
        domain, path = domain_workflow(_triage("backend", "mathematics"),
                                       "answer-and-recompute")
        assert domain == "backend"
        assert Path(path).stem == "verify-first"

    def test_a_run_already_in_the_named_workflow_stays(self):
        assert domain_workflow(_triage("mathematics"), "exhaustive_deep") is None

    def test_no_domain_keeps_the_run_where_it_is(self):
        assert domain_workflow(_triage(), "answer-and-recompute") is None
        assert domain_workflow(None, "answer-and-recompute") is None

    def test_a_name_that_is_not_offered_is_refused_at_once(self, monkeypatch):
        monkeypatch.setitem(get_profile().domains, "mathematics",
                            {"lead": "applied_mathematician",
                             "workflow": "triage-only"})
        with pytest.raises(WorkflowNotOffered):
            domain_workflow(_triage("mathematics"), "answer-and-recompute")


class TestTheMathematicsWorkflow:
    def test_no_node_runs_on_the_architecture_tier(self):
        """Owner's ruling of 2026-12-06: the architecture tier stays out of
        mathematics. On mathematics requests its reasoning model returned no
        text on all four calls the server logs hold: run 6 (65,536 tokens) and
        run 80 (32,768 tokens, three times). Neither a node's tier nor the
        tier of a role it names outright may be architecture."""
        roles = get_profile().roles
        for node in load(MATHEMATICS).nodes:
            assert node.tier != "architecture", node.id
            if node.specialist in roles:
                assert roles[node.specialist].get("tier") != "architecture", node.id

    def test_it_is_answer_and_recompute_but_for_the_writer_and_the_recompute(self):
        """Owner's rulings of 2026-12-05: the mathematician writes, and there
        is no recompute. Every other node is the default's, unchanged."""
        maths, default = load(MATHEMATICS), load(DEFAULT)
        assert maths.offered is True
        dropped = {"recompute", "recompute_vote", "claims_hold", "claims_gate"}
        # Owner's ruling of 2026-12-06 (check rounds): one node added, the loop
        # that runs the answer and its compute check together. Owner's ruling of
        # 2026-12-07 (solve to completion): one more, the progress check.
        added = {"solve_loop", "progress"}
        assert [i for i in maths.ids if i not in added] == [
            i for i in default.ids if i not in dropped]
        by_id = {n.id: n for n in default.nodes}
        for a in maths.nodes:
            if a.id == "solve_loop":
                assert a.body == ["implement", "compute_check", "progress"]
                assert a.until == "progress.end_loop == true"
                assert a.max_iterations == 50
                assert a.depends_on == ["context", "request_switches"]
                continue
            if a.id == "progress":
                assert a.tier == "recompute" and a.prompt == "progress"
                assert a.advisory is True and a.depends_on == []
                continue
            b = by_id[a.id]
            if b.depends_on == ["implement"]:
                # What read the answer reads it after the loop that owns it.
                assert a.depends_on == ["solve_loop"], a.id
                b = dataclasses.replace(b, depends_on=["solve_loop"])
            if a.id == "compute_check":
                # Check review (owner, 2026-12-07): it reads, writes no program.
                assert a.args == {**b.args, "feedback": True, "review": True}
                assert a.depends_on == []
                continue
            if a.id == "implement":
                assert a.specialist == "applied_mathematician"
                assert b.specialist == "lead"
                assert a.args == {**b.args, "strict_asks": True, "ask_retries": 1}
                continue
            if a.id == "asks":
                # Owner's ruling of 2026-12-06: menu options are values.
                assert a.args == {**b.args, "menu_kinds": True}
                continue
            if a.id == "context":
                # Owner's ruling of 2026-12-07: its readers escape formulas.
                # Owner's ruling of 2026-12-08 (the serving plan): no readers.
                # Owner's word of 2026-12-10: no ranker (tests/test_ranker_off.py).
                assert a.args == {**b.args, "escape_formulas": True, "readers": False,
                                  "ranker": False}
                continue
            if a.id == "blocked_check":
                # Owner's ruling of 2026-12-06: strict ask numbers.
                assert a.args == {**b.args, "strict": True}
                continue
            if a.id == "answer_switches":
                # same_meaning reads the vote this workflow has not.
                assert a.args == {"ask": ["quote_answers"]}
                assert a.depends_on == ["consistency", "answer_end_gate"]
                continue
            assert a == b, a.id

    def test_no_node_runs_or_reads_a_recompute(self):
        spec = load(MATHEMATICS)
        assert [n.id for n in spec.nodes
                if n.prompt == "recompute"
                or n.check in ("recompute_vote", "answer_claims_hold")] == []
        for node in spec.nodes:
            named = " ".join(str(v) for v in (node.args or {}).values())
            assert "recompute" not in named + " ".join(node.depends_on), node.id

    def test_the_named_writer_is_the_premium_mathematician(self):
        from autornd.specialists.registry import get_specialist
        assert pinned_roles(load(MATHEMATICS)) == ["applied_mathematician"]
        assert get_specialist("applied_mathematician").router_function == "premium"
        assert pinned_roles(load(DEFAULT)) == []


TWO = """
name: first
nodes:
  - {id: triage, kind: ai, tier: triage, prompt: triage}
  - {id: a, kind: ai, tier: engineering, prompt: a, depends_on: [triage]}
"""
OTHER = """
name: other
nodes:
  - {id: triage, kind: ai, tier: triage, prompt: triage}
  - {id: b, kind: ai, tier: engineering, prompt: b, depends_on: [triage]}
  - {id: c, kind: ai, tier: engineering, prompt: c, depends_on: [b]}
"""


@pytest.mark.asyncio
class TestTheExecutorHandsOver:
    async def test_the_run_goes_on_in_the_new_workflow_without_a_second_triage(self):
        runner = ScriptedRunner({"triage": {"domains": ["mathematics"]}})
        asked: list[object] = []

        def hand_over(state):
            asked.append(state.outputs.get("triage"))
            return parse(yaml.safe_load(OTHER))

        executor = GraphExecutor(parse(yaml.safe_load(TWO)), runner, hand_over=hand_over)
        state = await executor.run("r")
        assert runner.ai_calls == ["triage", "b", "c"]
        assert len(asked) == 1 and asked[0] == {"domains": ["mathematics"]}
        assert executor.spec.name == "other"
        assert state.status == "completed"

    async def test_the_question_is_asked_once_per_run(self):
        """A workflow handed to may itself classify again; that second
        triage-prompt node does not hand the run over a second time."""
        again = yaml.safe_load(OTHER)
        again["nodes"].insert(1, {"id": "retriage", "kind": "ai",
                                  "tier": "triage", "prompt": "triage",
                                  "depends_on": ["triage"]})
        runner = ScriptedRunner({"triage": {"domains": ["mathematics"]},
                                 "retriage": {"domains": ["mathematics"]}})
        asked: list[object] = []

        def hand_over(state):
            asked.append(state.outputs.get("triage"))
            return parse(again)

        await GraphExecutor(parse(yaml.safe_load(TWO)), runner,
                            hand_over=hand_over).run("r")
        assert len(asked) == 1
        assert runner.ai_calls == ["triage", "retriage", "b", "c"]

    async def test_no_hand_over_runs_the_workflow_as_written(self):
        runner = ScriptedRunner({"triage": {"domains": ["mathematics"]}})
        state = await GraphExecutor(parse(yaml.safe_load(TWO)), runner,
                                    hand_over=lambda s: None).run("r")
        assert runner.ai_calls == ["triage", "a"]
        assert state.status == "completed"
        runner = ScriptedRunner({"triage": {}})
        await GraphExecutor(parse(yaml.safe_load(TWO)), runner).run("r")
        assert runner.ai_calls == ["triage", "a"]


# ── end to end, through the engine ───────────────────────────────────

SUMMARY = "The bound is 12, by the counting argument stated in full."


ANSWER = {"reasoning": "r", "done": True, "green": True,
          "red_cause": None, "blocked_on": [], "summary": SUMMARY,
          "answered": [{"ask": 1, "why": "counted"}],
          "results": [{"ask": 1, "value": 12, "unit": ""}]}


# The implement prompt's first words: a first answer, or a revision of it in a
# loop (check rounds, 2026-12-06).
WRITES = ("Produce the answer to the following request",
          "Revise your previous implementation for the following request")


def _double(answers=None):
    """Every phase of answer-and-recompute, answered by the prompt's first
    words; the system prompt of each call is recorded with its function.
    `answers` are the implement replies in call order, the last repeated."""
    client = OpenRouterClient(api_key="test")
    calls: list[dict[str, str]] = []
    answers = list(answers or [ANSWER])

    def route(user: str):
        if user.startswith("Classify this engineering request"):
            return {"domains": ["mathematics"], "risk": "medium",
                    "specialists": ["research_mathematician"],
                    "summary": "A bound."}
        if user.startswith("List what this request asks"):
            return {"asks": [{"quote": "Give the bound", "kind": "value"}]}
        if user.startswith(WRITES):
            made = sum(1 for c in calls if c["user"].startswith(WRITES))
            return dict(answers[min(made - 1, len(answers) - 1)])
        return {}

    async def chat_json(function, system_prompt, user_message, **kw):
        calls.append({"function": function, "system": system_prompt,
                      "user": user_message})
        data = route(user_message)
        response = make_mock_response(data, f"mock-{function}")
        client._account(function, response.cost)
        return data, response

    client.chat_json = AsyncMock(side_effect=chat_json)
    seal_double(client)
    client.close = AsyncMock()
    return client, calls


REQUEST = "Give the bound on the size of the set, with its proof."


@pytest.mark.asyncio
class TestTheEngineHandsOver:
    async def _run(self, db_session, monkeypatch, workflow_file=None,
                   no_limit=False, answers=None):
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        client, calls = _double(answers)
        if no_limit:
            # A premium model is set and the caller gave no premium limit.
            client.needs_premium_limit = lambda: True
            client.get_model = lambda function: "vendor/premium-tier"
            client._estimate_cost = lambda model, i, o: 0.00001
        row = await WorkflowEngine(client, db_session).execute(
            REQUEST, workflow_file=workflow_file)
        await db_session.refresh(row, ["phases"])
        records = [json.loads(p.verdict_json) for p in row.phases
                   if p.phase == "workflow"]
        self.calls = calls
        implement = [c for c in calls if c["user"].startswith(
            "Produce the answer to the following request")]
        return row, records, implement

    @pytest.mark.usefixtures("calculation_request")
    async def test_a_mathematics_request_is_answered_by_the_mathematician(
            self, db_session, monkeypatch):
        # A recompute tier is configured and the request routed to a
        # calculation, so the default workflow would run its samples.
        from autornd.routing import openrouter
        monkeypatch.setattr(openrouter.settings, "model_recompute",
                            "vendor/recompute-tier")
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "recompute",
                            "vendor/recompute-tier")
        row, records, implement = await self._run(db_session, monkeypatch)
        assert row.status is WorkflowStatus.COMPLETED, row.error
        assert [r["name"] for r in records] == ["answer-and-recompute",
                                               "exhaustive_deep"]
        assert records[1]["domain"] == "mathematics"
        assert records[1]["handed_over_from"] == "answer-and-recompute"
        assert len(implement) == 1
        assert "Applied Mathematician" in implement[0]["system"]
        assert "Research Mathematician" not in implement[0]["system"]
        # No recompute is run, even for a request switched to a calculation.
        assert [c for c in self.calls if c["function"] == "recompute"] == []
        # Triage is paid once.
        assert [p.phase for p in row.phases].count("triage") == 1

    async def test_a_workflow_the_request_names_is_run_as_named(
            self, db_session, monkeypatch):
        row, records, implement = await self._run(
            db_session, monkeypatch, workflow_file=str(DEFAULT))
        assert [r["name"] for r in records] == ["answer-and-recompute"]
        assert len(implement) == 1
        assert "Research Mathematician" in implement[0]["system"]

    async def test_the_pinned_premium_lead_is_asked_for_a_limit(
            self, db_session, monkeypatch):
        """Triage named no premium role, so triage's own check let the run
        on; the mathematics workflow pins one, and the hand-over asks for
        the limit before the lookup and the answer are paid for."""
        row, records, implement = await self._run(
            db_session, monkeypatch, no_limit=True)
        assert row.status is WorkflowStatus.BLOCKED
        assert "PremiumLimitNeeded" in (row.error or "")
        assert "premium_limit" in [p.phase for p in row.phases]
        assert implement == []


# ── strict ask numbers (owner's ruling of 2026-12-06) ─────────────────

STRICT_SENTENCE = ("Every entry in answered and in blocked_on is an object whose ask "
                   "field holds the ask's number.")
# Run 56's shape: every open entry carries its number inside why.
UNNUMBERED = {**ANSWER, "answered": [], "proved": ["Lemma 1."],
              "blocked_on": [{"ask": None, "why": "1: not proved"}]}


@pytest.mark.asyncio
class TestStrictAskNumbers:
    _run = TestTheEngineHandsOver._run

    async def test_the_mathematics_prompt_asks_for_numbers_and_the_default_does_not(
            self, db_session, monkeypatch):
        await self._run(db_session, monkeypatch)
        implement = [c for c in self.calls if c["user"].startswith(
            "Produce the answer to the following request")]
        assert STRICT_SENTENCE in implement[0]["user"]
        await self._run(db_session, monkeypatch, workflow_file=str(DEFAULT))
        implement = [c for c in self.calls if c["user"].startswith(
            "Produce the answer to the following request")]
        assert STRICT_SENTENCE not in implement[0]["user"]

    async def test_an_unnumbered_answer_is_written_again_once(
            self, db_session, monkeypatch):
        row, _, implement = await self._run(
            db_session, monkeypatch, answers=[UNNUMBERED, ANSWER])
        assert len(implement) == 2
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_an_answer_still_unnumbered_with_a_lemma_ends_partial(
            self, db_session, monkeypatch):
        """Run 56: every ask open, none answered, lemmas proved. It ended
        completed; read strictly it is partial."""
        row, _, implement = await self._run(
            db_session, monkeypatch, answers=[UNNUMBERED])
        assert len(implement) == 2          # one rewrite, no more
        assert row.status is WorkflowStatus.PARTIAL, row.error

    async def test_nothing_answered_and_nothing_proved_ends_blocked(
            self, db_session, monkeypatch):
        bare = {**UNNUMBERED, "proved": []}
        row, _, _ = await self._run(db_session, monkeypatch, answers=[bare])
        assert row.status is WorkflowStatus.BLOCKED

    async def test_the_default_workflow_still_reads_leniently(
            self, db_session, monkeypatch):
        """The ruling is scoped to the mathematics workflow: the default
        workflow writes once and reads an unnumbered entry as a note."""
        row, _, implement = await self._run(
            db_session, monkeypatch, workflow_file=str(DEFAULT),
            answers=[UNNUMBERED])
        assert len(implement) == 1
        assert row.status is WorkflowStatus.COMPLETED
