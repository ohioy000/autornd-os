"""Compute first in the mathematics workflow (owner's ruling of 2026-12-07).

Before the answer, the answering model is told computation is available and
writes programs for the asks that need computing; the harness runs them with no
network, and the answer is written from their real output. A program that did
not exit 0 finished nothing, and the answer is told so. Skipped (computation
off, no mathematics domain, no sandbox) the answer is written exactly as before.
The compute check stays after the answer.

Provider-free: the real graph and engine run behind the recording double of
tests/test_domain_workflow.py; the sandbox is replaced by a scripted run except
in the one test that runs a real program.
"""

from __future__ import annotations

import json

import pytest

from autornd.config import settings
from autornd.engine import compute_check, compute_first
from autornd.engine.compute_check import Ran, isolation_available
from autornd.engine.compute_first import (MAX_PROGRAMS, ProgramPlan, render_computed,
                                          run_compute_plan)
from autornd.engine.workflow import WorkflowEngine
from autornd.models.verdicts import ComputePlanVerdict
from autornd.models.workflow import WorkflowStatus
from tests.test_domain_workflow import REQUEST, WRITES, _double

PLAN_WORDS = "You are preparing the computations for a mathematics request"
SCRIPT = "python3 -c 'print(\"ask 1: 12\")'"
PLAN = {"reasoning": "ask 1 is a count",
        "programs": [{"asks": [1], "purpose": "count the sets", "script": SCRIPT}]}


def finished(output="ask 1: 12\n"):
    return Ran("held", 0, output)


class TestTheComputedBlock:
    def test_nothing_ran_adds_nothing(self):
        assert render_computed(None) == ""
        assert render_computed(ComputePlanVerdict(skipped=True, reason="off")) == ""
        assert render_computed({"skipped": False, "programs": []}) == ""

    def test_a_finished_program_is_shown_with_its_script_and_output(self):
        text = render_computed({"skipped": False, "programs": [
            {"asks": [1], "purpose": "count", "script": SCRIPT, "finished": True,
             "exit_code": 0, "output": "ask 1: 12"}]})
        assert "COMPUTED RESULTS" in text
        assert "asks 1; count" in text
        assert "finished (exit status 0)" in text
        assert SCRIPT in text and "ask 1: 12" in text

    def test_an_unfinished_program_is_said_to_have_settled_nothing(self):
        text = render_computed({"skipped": False, "programs": [
            {"asks": [2], "script": "x", "finished": False, "exit_code": None,
             "output": "", "note": "stopped after 600 seconds"}]})
        assert "did not finish (exit status None: stopped after 600 seconds)" in text
        assert "never state a result it did not print" in text


@pytest.mark.asyncio
class TestRunningThePrograms:
    async def _plan(self, monkeypatch, plan, ran):
        seen: list[str] = []

        async def fake_run(script, seconds=None, memory_mb=None):
            seen.append(script)
            return ran(script)

        class Lead:
            router_function = "premium"

            async def run(self, client, prompt, **kw):
                self.prompt, self.kw = prompt, kw
                return dict(plan), None

        monkeypatch.setattr(compute_first, "run_isolated", fake_run)
        lead = Lead()
        verdict, _ = await run_compute_plan(None, lead, REQUEST, "1. Give the bound")
        return ComputePlanVerdict.model_validate(verdict), seen, lead

    async def test_each_program_runs_and_finished_is_its_exit_status(self, monkeypatch):
        plan = {"programs": [{"asks": [1], "script": "a"}, {"asks": [2], "script": "b"}]}
        verdict, seen, _ = await self._plan(
            monkeypatch, plan,
            lambda s: Ran("held", 0, "ok") if s == "a" else Ran("failed", 1, "ok"))
        assert seen == ["a", "b"]
        assert [p.finished for p in verdict.programs] == [True, False]
        assert [p.exit_code for p in verdict.programs] == [0, 1]

    async def test_programs_past_the_limit_are_not_run(self, monkeypatch):
        plan = {"programs": [{"script": str(i)} for i in range(MAX_PROGRAMS + 2)]}
        verdict, seen, _ = await self._plan(monkeypatch, plan, lambda s: finished())
        assert len(seen) == MAX_PROGRAMS
        assert verdict.dropped == 2

    async def test_the_prompt_names_the_tools_limits_and_asks(self, monkeypatch):
        monkeypatch.setattr(compute_first, "available_tools", lambda: ["GAP (groups)"])
        _, _, lead = await self._plan(monkeypatch, {"programs": []}, lambda s: finished())
        assert lead.prompt.startswith(PLAN_WORDS)
        assert "GAP (groups)" in lead.prompt
        assert f"{settings.compute_check_seconds} seconds" in lead.prompt
        assert "1. Give the bound" in lead.prompt and REQUEST in lead.prompt
        assert lead.kw["schema"] is ProgramPlan
        assert lead.kw["reasoning"] == {"effort": "xhigh"}

    @pytest.mark.skipif(not isolation_available(), reason="no sandbox can be made here")
    async def test_a_real_program_runs_in_the_sandbox(self, monkeypatch):
        monkeypatch.setattr(compute_first, "run_isolated", compute_check.run_isolated)

        class Lead:
            router_function = "premium"

            async def run(self, client, prompt, **kw):
                return {"programs": [{"asks": [1], "script": "echo ask 1: $((3*4))"}]}, None

        verdict, _ = await run_compute_plan(None, Lead(), REQUEST, "1. Give the bound")
        program = ComputePlanVerdict.model_validate(verdict).programs[0]
        assert program.finished is True
        assert "ask 1: 12" in program.output


@pytest.mark.asyncio
class TestTheWorkflowComputesFirst:
    async def _run(self, db_session, monkeypatch, enabled=True, sandbox=True,
                   workflow_file=None):
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        monkeypatch.setattr(settings, "compute_check_enabled", enabled)
        monkeypatch.setattr(compute_check, "_isolation", sandbox)
        monkeypatch.setattr(compute_first, "available_tools", lambda: [])

        async def fake_run(script, seconds=None, memory_mb=None):
            return finished()

        async def no_check(client, question, answer):
            return {"skipped": True, "reason": "not under test"}, []

        monkeypatch.setattr(compute_first, "run_isolated", fake_run)
        monkeypatch.setattr(compute_check, "run_compute_check", no_check)
        client, calls = _double()
        inner = client.chat_json.side_effect

        async def chat_json(function, system_prompt, user_message, **kw):
            data, response = await inner(function, system_prompt, user_message, **kw)
            if user_message.startswith(PLAN_WORDS):
                data = dict(PLAN)
            return data, response

        client.chat_json.side_effect = chat_json
        row = await WorkflowEngine(client, db_session).execute(
            REQUEST, workflow_file=workflow_file)
        await db_session.refresh(row, ["phases"])
        self.calls = calls
        plans = [c for c in calls if c["user"].startswith(PLAN_WORDS)]
        answers = [c for c in calls if c["user"].startswith(WRITES)]
        return row, plans, answers

    async def test_the_answer_reads_the_programs_output(self, db_session, monkeypatch):
        row, plans, answers = await self._run(db_session, monkeypatch)
        assert len(plans) == 1
        assert plans[0]["function"] == "premium"
        assert "COMPUTED RESULTS" in answers[0]["user"]
        assert "ask 1: 12" in answers[0]["user"] and SCRIPT in answers[0]["user"]
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_the_programs_are_written_before_the_answer(self, db_session, monkeypatch):
        await self._run(db_session, monkeypatch)
        firsts = [c["user"][:60] for c in self.calls]
        plan = next(i for i, u in enumerate(firsts) if u.startswith(PLAN_WORDS))
        answer = next(i for i, u in enumerate(firsts) if u.startswith(WRITES))
        assert plan < answer

    async def test_with_computation_off_nothing_is_asked_and_the_answer_is_unchanged(
            self, db_session, monkeypatch):
        row, plans, answers = await self._run(db_session, monkeypatch, enabled=False)
        assert plans == []
        assert "COMPUTED RESULTS" not in answers[0]["user"]
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_with_no_sandbox_nothing_is_asked(self, db_session, monkeypatch):
        row, plans, answers = await self._run(db_session, monkeypatch, sandbox=False)
        assert plans == []
        assert "COMPUTED RESULTS" not in answers[0]["user"]

    async def test_the_default_workflow_does_not_compute_first(self, db_session, monkeypatch):
        from tests.test_domain_workflow import DEFAULT
        row, plans, answers = await self._run(db_session, monkeypatch,
                                              workflow_file=str(DEFAULT))
        assert plans == []
        assert "COMPUTED RESULTS" not in answers[0]["user"]


def test_the_record_keeps_every_program():
    verdict = ComputePlanVerdict(skipped=False, programs=[
        {"asks": [1], "script": SCRIPT, "finished": True, "exit_code": 0, "output": "x"}])
    assert json.loads(verdict.model_dump_json())["programs"][0]["script"] == SCRIPT


@pytest.mark.asyncio
class TestTheRepairsOfRunOne:
    """Run 1 on kaylab (2026-12-07): the check model returned no text after
    16,384 tokens of thinking, and the loop's condition then raised on the
    bare skip record, ending the run blocked."""

    async def test_a_check_that_raises_ends_the_loop_and_the_run_goes_on(
            self, db_session, monkeypatch):
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        monkeypatch.setattr(settings, "compute_check_enabled", True)
        monkeypatch.setattr(compute_check, "_isolation", False)
        monkeypatch.setattr(OpenRouterClient, "check_model", lambda self: "vendor/check")

        async def boom(client, question, answer):
            raise RuntimeError("model returned no text")

        monkeypatch.setattr(compute_check, "run_compute_check", boom)
        client, calls = _double()
        row = await WorkflowEngine(client, db_session).execute(REQUEST)
        assert row.status is WorkflowStatus.COMPLETED, row.error
        assert len([c for c in calls if c["user"].startswith(WRITES)]) == 1

    async def test_the_check_model_has_the_plan_sized_ceiling(self, monkeypatch):
        seen = {}

        class Client:
            async def chat_json(self, **kw):
                seen.update(kw)
                return {"claims": [], "script": "exit 2"}, None

        async def ran(script, seconds=None, memory_mb=None):
            return Ran("untestable", 2, "")

        monkeypatch.setattr(compute_check, "run_isolated", ran)
        await compute_check.run_compute_check(Client(), "q", "a")
        assert seen["max_tokens"] == settings.compute_check_max_tokens


def test_the_skip_of_each_compute_node_has_every_field_a_loop_reads():
    from autornd.graph.adapter import PhaseRunner
    from autornd.graph.spec import load
    from tests.test_domain_workflow import MATHEMATICS
    nodes = {n.id: n for n in load(MATHEMATICS).nodes}
    runner = PhaseRunner.__new__(PhaseRunner)
    check = runner.skip_output(nodes["compute_check"], "raised")
    assert check["skipped"] is True and check["outcome"] == ""
    plan = runner.skip_output(nodes["compute_plan"], "raised")
    assert plan["skipped"] is True and plan["programs"] == []
