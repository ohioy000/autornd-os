"""The compute agent in the mathematics workflow (owner's ruling of 2026-12-07).

With the compute tier set, the premium model writes a specification for each
computation (definitions, method, sanity checks with expected values), and a
small model on the compute tier writes the program; the harness runs it, and
on a failure the model is shown its script and the output and fixes it, three
fixes at most. Unset, the premium model writes the programs itself, as before.

Provider-free: model replies are scripted and the sandbox is replaced by a
scripted run; the workflow tests run the real graph and engine behind the
recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

import pytest

from autornd.config import settings
from autornd.engine import compute_check, compute_first
from autornd.engine.compute_check import Ran
from autornd.engine.compute_first import (MAX_FIXES, ProgramSpecs, SpecifiedProgram,
                                          _agent_program, run_compute_plan)
from autornd.engine.workflow import WorkflowEngine
from autornd.models.verdicts import ComputePlanVerdict
from autornd.models.workflow import WorkflowStatus
from tests.test_domain_workflow import REQUEST, WRITES, _double

SPEC_WORDS = "You are planning the computations for a mathematics request"
SCRIPT_WORDS = "You are preparing the computations for a mathematics request"
AGENT_WORDS = "Write one bash script that carries out the specification below exactly"
FIX_WORDS = "YOUR PREVIOUS SCRIPT FAILED"
SPEC = SpecifiedProgram(asks=[1], purpose="count", spec="Count the sets; sanity: n=2 gives 3.")


class Agent:
    """A compute tier whose scripts are numbered in call order."""

    def __init__(self):
        self.calls = []

    async def chat_json(self, function, system_prompt, user_message, **kw):
        self.calls.append({"function": function, "user": user_message, **kw})
        return {"script": f"script {len(self.calls)}"}, None


def runs(*codes):
    """A sandbox whose runs exit with these statuses in turn, the last repeated."""
    seen = []

    async def run(script, seconds=None, memory_mb=None):
        seen.append(script)
        code = codes[min(len(seen) - 1, len(codes) - 1)]
        return Ran("held" if code == 0 else "failed", code, f"{script} printed {code}")
    return run, seen


@pytest.mark.asyncio
class TestTheFixLoop:
    async def test_a_failed_program_is_fixed_with_its_script_and_output(self, monkeypatch):
        run, seen = runs(1, 0)
        monkeypatch.setattr(compute_first, "run_isolated", run)
        agent = Agent()
        program, _ = await _agent_program(agent, SPEC)
        assert seen == ["script 1", "script 2"]
        assert program["finished"] is True and program["attempts"] == 2
        assert program["script"] == "script 2"
        assert FIX_WORDS not in agent.calls[0]["user"]
        assert FIX_WORDS in agent.calls[1]["user"]
        assert "script 1" in agent.calls[1]["user"]
        assert "script 1 printed 1" in agent.calls[1]["user"]

    async def test_three_fixes_at_most(self, monkeypatch):
        run, seen = runs(1)
        monkeypatch.setattr(compute_first, "run_isolated", run)
        agent = Agent()
        program, _ = await _agent_program(agent, SPEC)
        assert MAX_FIXES == 3
        assert len(agent.calls) == len(seen) == 1 + MAX_FIXES
        assert program["finished"] is False and program["attempts"] == 1 + MAX_FIXES

    async def test_a_program_that_finishes_first_time_is_not_touched(self, monkeypatch):
        run, seen = runs(0)
        monkeypatch.setattr(compute_first, "run_isolated", run)
        agent = Agent()
        program, _ = await _agent_program(agent, SPEC)
        assert len(agent.calls) == 1 and program["attempts"] == 1

    async def test_the_agent_is_given_the_spec_on_the_compute_tier(self, monkeypatch):
        run, _ = runs(0)
        monkeypatch.setattr(compute_first, "run_isolated", run)
        agent = Agent()
        await _agent_program(agent, SPEC)
        call = agent.calls[0]
        assert call["function"] == "compute"
        assert call["user"].startswith(AGENT_WORDS)
        assert SPEC.spec in call["user"]
        assert "Never change an expected value" in call["user"]


@pytest.mark.asyncio
class TestTheSpecifications:
    async def test_with_the_agent_the_premium_model_specifies_and_writes_no_script(
            self, monkeypatch):
        run, seen = runs(0)
        monkeypatch.setattr(compute_first, "run_isolated", run)

        class Lead:
            router_function = "premium"

            async def run(self, client, prompt, **kw):
                self.prompt, self.kw = prompt, kw
                return {"programs": [{"asks": [1], "spec": "spec one"},
                                     {"asks": [2], "spec": "spec two"}]}, None

        lead, agent = Lead(), Agent()
        verdict, _ = await run_compute_plan(agent, lead, REQUEST, "1. Give the bound",
                                            agent=True)
        assert lead.prompt.startswith(SPEC_WORDS)
        assert lead.kw["schema"] is ProgramSpecs
        record = ComputePlanVerdict.model_validate(verdict)
        assert [p.spec for p in record.programs] == ["spec one", "spec two"]
        assert seen == ["script 1", "script 2"]


@pytest.mark.asyncio
class TestTheWorkflow:
    async def _run(self, db_session, monkeypatch, compute_model):
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        monkeypatch.setattr(settings, "compute_check_enabled", True)
        monkeypatch.setattr(compute_check, "_isolation", True)
        monkeypatch.setattr(compute_first, "available_tools", lambda: [])
        monkeypatch.setattr(OpenRouterClient, "compute_model", lambda self: compute_model)
        run, _ = runs(1, 0)
        monkeypatch.setattr(compute_first, "run_isolated", run)

        async def no_check(*a, **k):
            return {"skipped": True, "reason": "not under test"}, []

        monkeypatch.setattr(compute_check, "run_compute_check", no_check)
        monkeypatch.setattr(compute_check, "run_compute_review", no_check)
        client, calls = _double()
        inner = client.chat_json.side_effect

        async def chat_json(function, system_prompt, user_message, **kw):
            data, response = await inner(function, system_prompt, user_message, **kw)
            if user_message.startswith(SPEC_WORDS):
                data = {"programs": [{"asks": [1], "spec": "count them"}]}
            elif user_message.startswith(SCRIPT_WORDS):
                data = {"programs": [{"asks": [1], "script": "premium script"}]}
            elif user_message.startswith(AGENT_WORDS):
                data = {"script": "agent script"}
            return data, response

        client.chat_json.side_effect = chat_json
        row = await WorkflowEngine(client, db_session).execute(REQUEST)
        return row, calls

    async def test_with_the_compute_tier_set_the_agent_writes_and_fixes(
            self, db_session, monkeypatch):
        row, calls = await self._run(db_session, monkeypatch, "vendor/compute")
        firsts = [c["user"] for c in calls]
        assert any(u.startswith(SPEC_WORDS) for u in firsts)
        assert not any(u.startswith(SCRIPT_WORDS) for u in firsts)
        agent = [c for c in calls if c["user"].startswith(AGENT_WORDS)]
        assert len(agent) == 2 and {c["function"] for c in agent} == {"compute"}
        answer = next(c["user"] for c in calls if c["user"].startswith(WRITES))
        assert "after 2 attempts" in answer and "agent script" in answer
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_unset_the_premium_model_writes_the_programs(self, db_session, monkeypatch):
        row, calls = await self._run(db_session, monkeypatch, None)
        firsts = [c["user"] for c in calls]
        assert any(u.startswith(SCRIPT_WORDS) for u in firsts)
        assert not any(u.startswith(SPEC_WORDS) or u.startswith(AGENT_WORDS) for u in firsts)


class TestTheTier:
    def test_the_compute_tier_is_its_setting_with_no_fallback(self, monkeypatch):
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "compute", "vendor/compute")
        assert OpenRouterClient(api_key="test").compute_model() == "vendor/compute"
        monkeypatch.delitem(OpenRouterClient.FUNCTION_MODELS, "compute")
        assert OpenRouterClient(api_key="test").compute_model() is None

    def test_preflight_knows_the_tier(self):
        from autornd import preflight
        assert "compute" in preflight.OPTIONAL_TIERS
        assert "compute" in preflight.CALL_FUNCTIONS and "compute" in preflight.PIN_FUNCTIONS
