"""Check rounds in the mathematics workflow (owner's ruling of 2026-12-06).

The answer and its compute check run as one loop, solve_loop. When a claim the
check tested fails (the program exits 1), the answer goes back to the premium
model as a revision. Since the owner's ruling of 2026-12-07 (solve to
completion) the loop runs until the answer is truly green or, from round two,
the progress judge says it is not improving and names nothing fixed; the
premium limit bounds it. A skipped check ends the loop after one round, so
with the check off the workflow runs as before. The default workflow
keeps its single check after the answer.

Provider-free: the real graph and the real engine run behind the recording
double of tests/test_domain_workflow.py, and the program run is replaced by a
scripted sequence of check verdicts.
"""

from __future__ import annotations

import pytest

from autornd.config import settings
from autornd.engine import compute_check
from autornd.engine.compute_check import render_check_failure
from autornd.models.verdicts import ComputeCheckVerdict
from autornd.models.workflow import WorkflowStatus
from tests.test_domain_workflow import DEFAULT, WRITES, TestTheEngineHandsOver

FAILED = {"skipped": False, "outcome": "failed", "exit_code": 1,
          "claims": ["the bound is 100 at k = 4"],
          "script": "python3 check.py", "output": "k=4: found 101, not 100"}
HELD = {**FAILED, "outcome": "held", "exit_code": 0, "output": "k=4: 100 holds"}
UNTESTABLE = {**FAILED, "outcome": "untestable", "exit_code": 2, "output": "nothing"}
FEEDBACK = "The compute check failed"
# The mathematics workflow's red cause, from the critical review (2026-12-07).
REVIEW_FEEDBACK = "The critical review failed"


@pytest.mark.asyncio
class TestCheckRounds:
    _engine_run = TestTheEngineHandsOver._run

    async def _run(self, db_session, monkeypatch, checks, enabled=True,
                   workflow_file=None, judged=None, judge_model="vendor/judge-tier"):
        monkeypatch.setattr(settings, "compute_check_enabled", enabled)
        from autornd.engine import progress
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(OpenRouterClient, "check_model",
                            lambda self: "vendor/check-tier")
        monkeypatch.setattr(OpenRouterClient, "recompute_model",
                            lambda self: judge_model)
        made: list[str] = []
        # The progress judge (owner's ruling, 2026-12-07, solve to completion):
        # scripted per call, the last entry repeating; by default no progress.
        verdicts = judged or [{"progress": False, "fixed": [], "unchanged": ["x"]}]
        self.judged: list[tuple[int, int]] = []

        async def judge(client, request, before, after):
            self.judged.append((before["iteration"], after["iteration"]))
            return dict(verdicts[min(len(self.judged) - 1, len(verdicts) - 1)]), []

        monkeypatch.setattr(progress, "judge_progress", judge)

        async def fake(client, question, answer):
            made.append(answer)
            return dict(checks[min(len(made) - 1, len(checks) - 1)]), []

        async def fake_review(client, question, answer, function="check"):
            made.append(answer)
            return {**checks[min(len(made) - 1, len(checks) - 1)], "mode": "review"}, []

        monkeypatch.setattr(compute_check, "run_compute_check", fake)
        # The mathematics workflow's check reviews (owner's ruling, 2026-12-07).
        monkeypatch.setattr(compute_check, "run_compute_review", fake_review)
        row, _, _ = await self._engine_run(
            db_session, monkeypatch, workflow_file=workflow_file)
        implement = [c for c in self.calls if c["user"].startswith(WRITES)]
        return row, implement, made

    async def test_a_failed_claim_sends_the_answer_back_with_the_output(
            self, db_session, monkeypatch):
        row, implement, made = await self._run(db_session, monkeypatch, [FAILED, HELD])
        assert len(implement) == 2
        assert len(made) == 2
        assert REVIEW_FEEDBACK not in implement[0]["user"]
        assert REVIEW_FEEDBACK in implement[1]["user"]
        assert "the bound is 100 at k = 4" in implement[1]["user"]
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_no_progress_at_round_two_stops_the_loop(self, db_session, monkeypatch):
        row, implement, made = await self._run(db_session, monkeypatch, [FAILED])
        assert len(implement) == 2
        assert len(made) == 2
        assert self.judged == [(1, 2)]
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_progress_keeps_the_loop_going(self, db_session, monkeypatch):
        going = {"progress": True, "fixed": ["a"], "unchanged": []}
        stop = {"progress": False, "fixed": [], "unchanged": ["b"]}
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], judged=[going, going, stop])
        assert len(implement) == 4
        assert self.judged == [(1, 2), (2, 3), (3, 4)]

    async def test_a_named_fix_keeps_the_loop_going_even_without_progress(
            self, db_session, monkeypatch):
        fixed = {"progress": False, "fixed": ["a"], "unchanged": []}
        stop = {"progress": False, "fixed": [], "unchanged": ["b"]}
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], judged=[fixed, stop])
        assert len(implement) == 3

    async def test_a_failing_review_then_a_held_one_ends_green(
            self, db_session, monkeypatch):
        going = {"progress": True, "fixed": ["a"], "unchanged": []}
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED, FAILED, HELD], judged=[going])
        assert len(implement) == 3
        assert self.judged == [(1, 2)]

    async def test_a_held_check_ends_after_one_round(self, db_session, monkeypatch):
        row, implement, made = await self._run(db_session, monkeypatch, [HELD])
        assert len(implement) == 1
        assert len(made) == 1

    async def test_with_no_judge_only_the_cap_ends_the_loop(self, db_session, monkeypatch):
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], judge_model=None)
        assert len(implement) == 50
        assert self.judged == []

    async def test_the_judge_runs_on_its_own_tier_with_no_recompute_model(
            self, db_session, monkeypatch):
        """The owner, 2026-12-08: the judge may have a model of its own, the recompute
        tier being the general samples'. With only that set, the judge still runs.
        Break-proof: skip the judge whenever the recompute tier is unset and this fails."""
        from autornd.routing.openrouter import OpenRouterClient

        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "progress", "vendor/progress-tier")
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], judge_model=None)
        assert len(implement) == 2
        assert self.judged == [(1, 2)]

    async def test_with_the_check_off_the_workflow_runs_once(
            self, db_session, monkeypatch):
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], enabled=False)
        assert len(implement) == 1
        assert made == []
        assert row.status is WorkflowStatus.COMPLETED, row.error

    async def test_the_default_workflow_keeps_its_single_check(
            self, db_session, monkeypatch):
        row, implement, made = await self._run(
            db_session, monkeypatch, [FAILED], workflow_file=str(DEFAULT))
        assert len(implement) == 1
        assert FEEDBACK not in implement[0]["user"]


class TestTheFeedback:
    def test_it_names_the_claims_and_the_end_of_the_output(self):
        verdict = ComputeCheckVerdict(**{**FAILED, "output": "x" * 5000 + "TAIL"})
        text = render_check_failure(verdict)
        assert text.startswith(FEEDBACK)
        assert "- the bound is 100 at k = 4" in text
        assert text.count("x") <= compute_check.FEEDBACK_OUTPUT_CHARS + 50
        assert "TAIL" in text

    def test_it_allows_a_reasoned_rebuttal_not_a_bare_repeat(self):
        text = render_check_failure(ComputeCheckVerdict(**FAILED))
        assert "the check itself is wrong, say so and show why" in text


class TestTheToolsTheCheckIsTold:
    """Owner's ruling of 2026-12-06: the check model is told which installed
    mathematics tools its program may use, found where the shut-in program can
    see them. With none installed the prompt says what it always said."""

    def test_with_none_installed_the_sentence_is_unchanged(self):
        assert compute_check.tools_sentence([]) == (
            "bash, python3 and the standard library only")
        assert ("The script runs with {tools}, with no network"
                in compute_check.CHECK_PROMPT)

    def test_installed_tools_are_named_in_the_prompt(self):
        text = compute_check.tools_sentence(["GAP (groups, finite fields, orbits)",
                                             "the Python package sympy"])
        assert "GAP (groups, finite fields, orbits); the Python package sympy" in text
        assert "only" not in text

    def test_detection_reads_the_shut_in_path_and_is_found_once(self, monkeypatch):
        seen: list[str] = []

        def which(name, path=None):
            seen.append(path)
            return f"/usr/bin/{name}" if name in ("gap", "python3") else None

        monkeypatch.setattr(compute_check, "_tools", None)
        monkeypatch.setattr(compute_check.shutil, "which", which)
        monkeypatch.setattr(compute_check.subprocess, "run", lambda *a, **k: type(
            "Done", (), {"stdout": "sympy\n"})())
        tools = compute_check.available_tools()
        assert tools == ["GAP (groups, finite fields, orbits)",
                         "the Python package sympy"]
        assert set(seen) == {compute_check._environment()["PATH"]}
        calls = len(seen)
        assert compute_check.available_tools() == tools
        assert len(seen) == calls

    @pytest.mark.asyncio
    async def test_the_check_call_carries_the_sentence(self, monkeypatch):
        sent: list[str] = []

        class Client:
            async def chat_json(self, function, system_prompt, user_message, **kw):
                sent.append(user_message)
                return {"claims": [], "script": "exit 2"}, None

        monkeypatch.setattr(compute_check, "_tools", ["GAP (groups, finite fields, orbits)"])

        async def ran(script, seconds=None):
            return compute_check.Ran("untestable", 2, "")

        monkeypatch.setattr(compute_check, "run_isolated", ran)
        await compute_check.run_compute_check(Client(), "Q", "A")
        assert "these installed mathematics tools" in sent[0]
        assert "GAP (groups, finite fields, orbits)" in sent[0]
