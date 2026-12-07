"""The critical review in the mathematics workflow (owner's ruling of 2026-12-07).

Where the answer was computed first, the check model writes no program of its
own: it reads the completion critically against the request and the programs'
real output. It fails only when it says the answer is flawed and names a
problem, and a failure sends the answer back for its one revision, as the
check rounds do. The default workflow keeps the program check.

Provider-free: the review's reply is scripted; the workflow tests run the real
graph and engine behind the recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

import pytest

from autornd.config import settings
from autornd.engine import compute_check, compute_first
from autornd.engine.compute_check import Ran, render_review_failure, run_compute_review
from autornd.engine.workflow import WorkflowEngine
from autornd.models.verdicts import ComputeCheckVerdict
from autornd.models.workflow import WorkflowStatus
from tests.test_domain_workflow import DEFAULT, REQUEST, WRITES, _double

PROBLEM = {"where": "ask 1", "problem": "the count includes the empty set"}
PLAN_WORDS = "You are preparing the computations for a mathematics request"


class Client:
    def __init__(self, reply):
        self.reply, self.seen = reply, {}

    async def chat_json(self, **kw):
        self.seen.update(kw)
        return dict(self.reply), None


@pytest.mark.asyncio
class TestTheReviewsVerdict:
    async def test_a_named_flaw_fails(self):
        client = Client({"flawed": True, "problems": [PROBLEM]})
        verdict, _ = await run_compute_review(client, "q", "a", "Program 1 ...")
        assert verdict["outcome"] == "failed" and verdict["mode"] == "review"
        assert verdict["claims"] == ["ask 1: the count includes the empty set"]

    async def test_a_flaw_with_nothing_named_holds(self):
        verdict, _ = await run_compute_review(Client({"flawed": True}), "q", "a", "")
        assert verdict["outcome"] == "held"

    async def test_a_sound_answer_holds(self):
        verdict, _ = await run_compute_review(
            Client({"flawed": False, "problems": [PROBLEM]}), "q", "a", "")
        assert verdict["outcome"] == "held"

    async def test_the_prompt_carries_the_request_programs_and_answer(self):
        client = Client({"flawed": False})
        await run_compute_review(client, "THE REQUEST", "THE ANSWER", "PROGRAM OUTPUT")
        user = client.seen["user_message"]
        assert "THE REQUEST" in user and "THE ANSWER" in user and "PROGRAM OUTPUT" in user
        assert client.seen["function"] == "check"
        assert client.seen["max_tokens"] == settings.compute_check_max_tokens

    async def test_no_programs_is_said_plainly(self):
        client = Client({"flawed": False})
        await run_compute_review(client, "q", "a", "")
        assert "(none ran)" in client.seen["user_message"]


def test_the_red_cause_names_each_problem_and_allows_a_reasoned_rebuttal():
    text = render_review_failure(ComputeCheckVerdict(
        skipped=False, mode="review", outcome="failed",
        claims=["ask 1: the count includes the empty set"]))
    assert text.startswith("The critical review failed")
    assert "- ask 1: the count includes the empty set" in text
    assert "say so and show why" in text


def test_a_failed_review_is_a_caution_in_its_own_words():
    from autornd.api.routes import _gaps
    review = {"skipped": False, "mode": "review", "outcome": "failed",
              "claims": ["ask 1: the count includes the empty set"]}
    gaps = _gaps([("implement", {"summary": "The bound is 12."}),
                  ("compute_check", review)], REQUEST)
    assert any(g.startswith("A second model reviewing this answer") and "empty set" in g
               for g in gaps)
    assert not any("A program written by a second model" in g for g in gaps)


@pytest.mark.asyncio
class TestTheWorkflowReviews:
    async def _run(self, db_session, monkeypatch, workflow_file=None):
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        monkeypatch.setattr(settings, "compute_check_enabled", True)
        monkeypatch.setattr(compute_check, "_isolation", True)
        monkeypatch.setattr(compute_first, "available_tools", lambda: [])
        monkeypatch.setattr(OpenRouterClient, "check_model", lambda self: "vendor/check")
        self.reviewed, self.programmed = [], []

        async def ran(script, seconds=None, memory_mb=None):
            return Ran("held", 0, "ask 1: 12")

        async def review(client, question, answer, programs):
            self.reviewed.append((answer, programs))
            return {"skipped": False, "mode": "review", "outcome": "held"}, []

        async def program(client, question, answer):
            self.programmed.append(answer)
            return {"skipped": False, "outcome": "held", "exit_code": 0}, []

        monkeypatch.setattr(compute_first, "run_isolated", ran)
        monkeypatch.setattr(compute_check, "run_compute_review", review)
        monkeypatch.setattr(compute_check, "run_compute_check", program)
        client, calls = _double()
        inner = client.chat_json.side_effect

        async def chat_json(function, system_prompt, user_message, **kw):
            data, response = await inner(function, system_prompt, user_message, **kw)
            if user_message.startswith(PLAN_WORDS):
                data = {"programs": [{"asks": [1], "script": "echo ask 1: 12"}]}
            return data, response

        client.chat_json.side_effect = chat_json
        row = await WorkflowEngine(client, db_session).execute(
            REQUEST, workflow_file=workflow_file)
        return row, [c for c in calls if c["user"].startswith(WRITES)]

    async def test_the_mathematics_check_reviews_with_the_programs_output(
            self, db_session, monkeypatch):
        row, _ = await self._run(db_session, monkeypatch)
        assert self.programmed == []
        assert len(self.reviewed) == 1
        answer, programs = self.reviewed[0]
        assert "ask 1: 12" in programs and "echo ask 1: 12" in programs
        assert "THE ANSWER'S TYPED CLAIMS" in answer and '"answered"' in answer
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_the_default_workflow_keeps_the_program_check(
            self, db_session, monkeypatch):
        await self._run(db_session, monkeypatch, workflow_file=str(DEFAULT))
        assert self.reviewed == []
        assert len(self.programmed) == 1


@pytest.mark.asyncio
class TestTheTopEffort:
    """The owner, 2026-12-07: both the premium answer and the check model ask
    for the owner's default effort, xhigh, until further notice."""

    async def test_the_review_asks_for_the_default_effort(self):
        client = Client({"flawed": False})
        await run_compute_review(client, "q", "a", "")
        assert client.seen["reasoning"] == {"effort": "xhigh"}

    async def test_the_program_check_asks_for_the_default_effort(self, monkeypatch):
        client = Client({"claims": [], "script": "exit 2"})

        async def ran(script, seconds=None, memory_mb=None):
            return Ran("untestable", 2, "")

        monkeypatch.setattr(compute_check, "run_isolated", ran)
        await compute_check.run_compute_check(client, "q", "a")
        assert client.seen["reasoning"] == {"effort": "xhigh"}


def test_the_check_models_ceiling_is_its_own_and_above_the_plans():
    """Run 4 on kaylab: at the plan ceiling the check model returned no text."""
    from autornd.config import Settings
    assert Settings.model_fields["compute_check_max_tokens"].default == 65536
    assert (Settings.model_fields["compute_check_max_tokens"].default
            > Settings.model_fields["plan_max_tokens"].default)
