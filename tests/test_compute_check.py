"""The compute check (owner's ruling, 2026-12-03).

**Why.** Run 11's answer to a hard mathematics question carried a misread definition that its own
reasoning and three recompute samples agreed with; a short program at the next size up showed it at
once. So a second model writes a program from the question and the full answer, and the harness runs
it with shell privilege, no network, in a fresh folder, under a time and memory cap. A failed claim is
a caution on the delivery, never a block. Off unless the owner turns it on (G-3).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autornd.api import routes
from autornd.config import settings
from autornd.engine import compute_check
from autornd.engine.compute_check import run_isolated
from autornd.graph.adapter import PhaseRunner

needs_isolation = pytest.mark.skipif(
    not compute_check.isolation_available(),
    reason="no unprivileged network namespace on this machine")


@needs_isolation
@pytest.mark.asyncio
class TestTheProgramRunsShutIn:
    async def test_the_exit_status_is_the_outcome(self):
        assert (await run_isolated("python3 -c 'print(6*7)'; exit 0", seconds=20)).outcome == "held"
        assert (await run_isolated("exit 1", seconds=20)).outcome == "failed"
        assert (await run_isolated("exit 2", seconds=20)).outcome == "untestable"
        ran = await run_isolated("exit 7", seconds=20)
        assert ran.outcome == "error" and "status 7" in ran.note

    async def test_it_has_no_network(self):
        ran = await run_isolated(
            "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)\" "
            "&& exit 0 || exit 1", seconds=20)
        assert ran.outcome == "failed", ran.output

    async def test_it_is_stopped_at_its_time_cap(self):
        ran = await run_isolated("python3 -c 'while True: pass'", seconds=2)
        assert ran.outcome == "error"

    async def test_its_memory_is_capped(self):
        ran = await run_isolated("python3 -c 'x = bytearray(3 << 30)' && exit 0 || exit 1",
                                 seconds=20, memory_mb=512)
        assert ran.outcome == "failed" and "MemoryError" in ran.output

    async def test_it_runs_in_its_own_empty_folder(self):
        ran = await run_isolated('[ "$(pwd)" = "$HOME" ] && [ -z "$(ls -A | grep -v check.sh)" ] '
                                 '&& exit 0 || exit 1', seconds=20)
        assert ran.outcome == "held", ran.output


@needs_isolation
@pytest.mark.asyncio
class TestTheProgramSeesNoneOfTheServersFiles:
    """Audit of 2026-12-06 (F2), on the owner's word. The network namespace hid the
    network and nothing else: the program could read the server's .env, and its
    output is kept in the record and returned by the API."""

    async def test_a_file_of_the_server_cannot_be_read(self, tmp_path):
        secret = tmp_path / "server.env"
        secret.write_text("OPENROUTER_API_KEY=sk-not-a-real-key\n", encoding="utf-8")
        ran = await run_isolated(f"cat {secret} && exit 0 || exit 1", seconds=20)
        assert ran.outcome == "failed", ran.output
        assert "sk-not-a-real-key" not in ran.output

    async def test_the_tree_it_sees_is_its_own(self):
        ran = await run_isolated(
            '[ -z "$(ls -A / | grep -vxE \'bin|dev|etc|lib|lib32|lib64|libx32|proc|sbin|tmp|usr|work\')" ] '
            '&& [ ! -e /home ] && [ ! -e /root ] && exit 0 || { ls -A /; exit 1; }', seconds=20)
        assert ran.outcome == "held", ran.output

    async def test_the_system_it_borrows_is_read_only_and_cannot_be_remounted(self):
        ran = await run_isolated(
            "touch /usr/autornd-probe 2>/dev/null && exit 1; "
            "mount -o remount,rw /usr 2>/dev/null && exit 1; exit 0", seconds=20)
        assert ran.outcome == "held", ran.output

    async def test_it_sees_only_its_own_processes(self):
        ran = await run_isolated(
            '[ "$(ls /proc | grep -cE \'^[0-9]+$\')" -lt 10 ] && exit 0 || exit 1', seconds=20)
        assert ran.outcome == "held", ran.output


    async def test_tmp_and_shared_memory_work_as_they_did(self):
        """A script that writes a helper to /tmp, or a Python program that uses
        multiprocessing (which needs /dev/shm), runs as it did with the host's."""
        ran = await run_isolated(
            "printf 'print(6*7)\\n' > /tmp/helper.py && [ \"$(python3 /tmp/helper.py)\" = 42 ] && "
            "head -c 20000000 /dev/zero > /tmp/big && "
            "python3 -c 'from multiprocessing import Pool; "
            "assert Pool(2).map(abs, [-1, -2]) == [1, 2]' && exit 0 || exit 1", seconds=60)
        assert ran.outcome == "held", ran.output


@pytest.mark.asyncio
class TestNothingRunsWithoutIsolation:
    async def test_no_namespace_means_no_program_is_run(self, monkeypatch, tmp_path):
        monkeypatch.setattr(compute_check, "isolation_available", lambda: False)
        marker = tmp_path / "ran"
        ran = await run_isolated(f"touch {marker}; exit 0", seconds=5)
        assert ran.outcome == "error" and "nothing was run" in ran.note
        assert not marker.exists()


def _runner(monkeypatch, domains=("mathematics",), enabled=True, model="vendor/check",
            answer="The bound holds for every k."):
    monkeypatch.setattr(settings, "compute_check_enabled", enabled)
    client = SimpleNamespace(check_model=lambda: model, chat_json=AsyncMock())
    runner = PhaseRunner(client)
    state = SimpleNamespace(
        request="Prove the bound.",
        outputs={"triage": SimpleNamespace(domains=list(domains)),
                 "implement": SimpleNamespace(summary=answer)})
    return runner, state, client


@pytest.mark.asyncio
class TestTheCheckRunsOnlyWhenItShould:
    @pytest.mark.parametrize("kw, why", [
        ({"enabled": False}, "COMPUTE_CHECK_ENABLED"),
        ({"model": None}, "no model configured"),
        ({"domains": ("electrical",)}, "no mathematics domain"),
        ({"answer": "  "}, "no text"),
    ])
    async def test_it_skips_and_says_why(self, monkeypatch, kw, why):
        runner, state, client = _runner(monkeypatch, **kw)
        verdict, responses = await runner._phase_compute_check(None, state)
        assert verdict["skipped"] is True and why in verdict["reason"]
        assert responses == [] and client.chat_json.await_count == 0

    async def test_the_checker_sees_the_question_and_the_full_answer(self, monkeypatch):
        runner, state, client = _runner(monkeypatch, domains=("Mathematics",))
        client.chat_json.return_value = (
            {"claims": ["the bound at k = 4"], "script": "exit 1"}, "response")
        monkeypatch.setattr(compute_check, "run_isolated", AsyncMock(
            return_value=compute_check.Ran("failed", 1, "k=4: 101, not 100")))
        verdict, responses = await runner._phase_compute_check(None, state)
        prompt = client.chat_json.await_args.kwargs["user_message"]
        assert "Prove the bound." in prompt and "The bound holds for every k." in prompt
        assert client.chat_json.await_args.kwargs["function"] == "check"
        assert verdict["outcome"] == "failed" and verdict["claims"] == ["the bound at k = 4"]
        assert responses == ["response"]


class TestAFailedClaimIsACaution:
    def _verdicts(self, outcome):
        return [("implement", {"summary": "The bound holds.", "results": []}),
                ("compute_check", {"skipped": False, "outcome": outcome,
                                   "claims": ["the bound at k = 6"]})]

    def test_a_failed_check_puts_a_caution_on_the_delivery(self):
        gaps = routes._gaps(self._verdicts("failed"), "Prove the bound.")
        assert any("found one false" in g and "the bound at k = 6" in g for g in gaps)

    @pytest.mark.parametrize("outcome", ["held", "untestable", "error", ""])
    def test_any_other_outcome_says_nothing(self, outcome):
        assert not any("found one false" in g
                       for g in routes._gaps(self._verdicts(outcome), "Prove the bound."))
