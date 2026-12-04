"""Run memory (owner's ruling, 2026-12-04).

**Why.** p3 took eight runs on one request and each started from nothing, so what an
earlier run had worked out was lost. Every run that reaches an answer now writes it as
JSON under docs/run-memory (git-ignored), and a rerun of the same request that asks is
shown the earlier answers. Only a byte-identical request is ever shown one, the leak
#363 closed in the shared knowledge store.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from autornd.config import settings
from autornd.engine import run_memory
from autornd.engine.workflow import WorkflowEngine
from autornd.models.verdicts import ImplementVerdict
from autornd.routing.openrouter import OpenRouterClient

REQUEST = "Prove the bound."
VERDICT = {"done": False, "green": True, "summary": "A partial result.", "blocked_on": []}


@pytest.fixture(autouse=True)
def _memory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "run_memory_dir", str(tmp_path / "memory"))
    monkeypatch.setattr(settings, "run_memory_enabled", True)
    return tmp_path / "memory"


class TestAnAnswerIsKept:
    def test_it_is_written_as_json_keyed_by_the_request(self, _memory):
        path = run_memory.save(REQUEST, 7, "blocked", "no qualifying answer", 1.25, VERDICT)
        assert path == _memory / run_memory.request_key(REQUEST) / "run-7.json"
        record = json.loads(path.read_text())
        assert record["verdict"] == VERDICT
        assert (record["run_id"], record["status"], record["cost"]) == (7, "blocked", 1.25)

    def test_the_request_text_is_never_written(self, _memory):
        path = run_memory.save(REQUEST, 7, "blocked", None, 0.0, VERDICT)
        assert REQUEST not in path.read_text()
        assert REQUEST not in str(path)

    def test_a_run_with_no_answer_writes_nothing(self, _memory):
        assert run_memory.save(REQUEST, 7, "blocked", "x", 0.0, None) is None
        assert not _memory.exists()

    def test_it_can_be_switched_off(self, _memory, monkeypatch):
        monkeypatch.setattr(settings, "run_memory_enabled", False)
        assert run_memory.save(REQUEST, 7, "completed", None, 0.0, VERDICT) is None

    def test_a_failure_to_write_never_fails_the_run(self, tmp_path, monkeypatch):
        blocker = tmp_path / "file"
        blocker.write_text("not a folder")
        monkeypatch.setattr(settings, "run_memory_dir", str(blocker / "inside"))
        assert run_memory.save(REQUEST, 7, "completed", None, 0.0, VERDICT) is None

    def test_a_relative_folder_is_under_the_repository_root(self, monkeypatch):
        monkeypatch.setattr(settings, "run_memory_dir", "docs/run-memory")
        assert run_memory.memory_dir() == run_memory.REPO_ROOT / "docs" / "run-memory"

    def test_the_answer_is_the_implement_verdict_as_json(self):
        verdict = ImplementVerdict(done=False, summary="work", blocked_on=[])
        state = SimpleNamespace(outputs={"implement": verdict})
        assert run_memory.answer_of(state)["summary"] == "work"
        assert run_memory.answer_of(SimpleNamespace(outputs={})) is None


class TestOnlyTheSameRequestSeesIt:
    def test_a_different_request_is_shown_nothing(self):
        run_memory.save(REQUEST, 7, "blocked", None, 0.0, VERDICT)
        assert run_memory.prior_attempts_note("Prove another bound.") == ""
        assert run_memory.prior_attempts_note(REQUEST + " ") == ""

    def test_the_same_request_is_shown_the_json_newest_first(self):
        run_memory.save(REQUEST, 7, "blocked", None, 0.0, {**VERDICT, "summary": "SEVEN"})
        run_memory.save(REQUEST, 9, "blocked", None, 0.0, {**VERDICT, "summary": "NINE"})
        note = run_memory.prior_attempts_note(REQUEST)
        assert note.index("NINE") < note.index("SEVEN")
        assert '"summary"' in note and "re-derive" in note

    def test_only_the_newest_attempts_are_shown(self):
        for run_id in range(1, 7):
            run_memory.save(REQUEST, run_id, "blocked", None, 0.0,
                            {**VERDICT, "summary": f"ATTEMPT-{run_id}"})
        note = run_memory.prior_attempts_note(REQUEST)
        assert "ATTEMPT-6" in note and "ATTEMPT-4" in note
        assert "ATTEMPT-3" not in note

    def test_the_note_is_bounded(self, monkeypatch):
        monkeypatch.setattr(run_memory, "ATTEMPT_CHARS", 500)
        for run_id in (1, 2):
            run_memory.save(REQUEST, run_id, "blocked", None, 0.0,
                            {**VERDICT, "summary": "x" * 400})
        assert len(run_memory.prior_attempts_note(REQUEST)) < 1500

    def test_a_run_that_did_not_ask_is_shown_nothing(self):
        run_memory.save(REQUEST, 7, "blocked", None, 0.0, VERDICT)
        assert run_memory.note_if_asked(REQUEST, False) == ""
        assert "A partial result." in run_memory.note_if_asked(REQUEST, True)

    def test_no_earlier_attempt_is_no_note(self):
        assert run_memory.prior_attempts_note(REQUEST) == ""


class TestTheImplementPromptCarriesIt:
    @pytest.mark.asyncio
    async def test_a_rerun_prompt_holds_the_note_and_another_does_not(self):
        from unittest.mock import AsyncMock

        from autornd.engine.phases import run_implement
        from autornd.models.verdicts import PlanVerdict, SpecialistRole
        from autornd.specialists.base import Specialist
        from tests.conftest import make_mock_response

        lead = Specialist(role=SpecialistRole.SYSTEMS_ARCHITECT, name="Lead", domain="x",
                          system_prompt="s", router_function="engineering")
        plan = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=[])
        impl = {"done": True, "green": True, "red_cause": None, "iteration": 1, "summary": "w"}
        seen: list[str] = []

        async def cap(function, system_prompt, user_message, **kw):
            seen.append(user_message)
            return impl, make_mock_response(impl)

        client = OpenRouterClient(api_key="test")
        client.chat_json = AsyncMock(side_effect=cap)
        await run_implement(client, REQUEST, plan, [lead], 1, earlier_attempts="\n\nEARLIER-NOTE")
        await run_implement(client, REQUEST, plan, [lead], 1)
        assert seen[0].endswith("EARLIER-NOTE") and "EARLIER-NOTE" not in seen[1]


class TestTheEngineSavesAndReuses:
    def _workflow(self, status="blocked"):
        return SimpleNamespace(id=11, status=SimpleNamespace(value=status),
                               error="stopped", total_cost=1.5)

    def test_the_engine_keeps_a_blocked_runs_answer(self, _memory):
        state = SimpleNamespace(outputs={"implement": ImplementVerdict(
            done=False, summary="partial", blocked_on=[])})
        WorkflowEngine._remember(REQUEST, self._workflow(), state)
        record = json.loads(next(_memory.rglob("run-11.json")).read_text())
        assert record["status"] == "blocked" and record["verdict"]["summary"] == "partial"

    def test_a_run_that_never_started_is_not_remembered(self, _memory):
        WorkflowEngine._remember(REQUEST, self._workflow(), None)
        assert not _memory.exists()


class TestTheFolderIsGitIgnored:
    @pytest.mark.skipif(shutil.which("git") is None, reason="no git")
    def test_an_answer_under_docs_run_memory_cannot_be_committed(self):
        root = run_memory.REPO_ROOT
        if not (root / ".git").exists():
            pytest.skip("not a git checkout")
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "docs/run-memory/abc/run-1.json"], cwd=root)
        assert ignored.returncode == 0, "docs/run-memory/ must stay in .gitignore"


class TestTheApiAsksForIt:
    def test_the_field_defaults_off(self):
        from autornd.api.routes import WorkflowRequest
        assert WorkflowRequest(request="x").build_on_previous is False
        assert WorkflowRequest(request="x", build_on_previous=True).build_on_previous is True
