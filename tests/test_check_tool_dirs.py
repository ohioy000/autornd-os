"""The compute check's tool folders (owner, 2026-12-07).

The owner's mathematics software lives in conda envs and an elan home under the
home folder, which the shut-in program cannot see: its root holds /usr and a
few system files only, and its PATH is fixed. COMPUTE_CHECK_TOOL_DIRS names
folders that are bound read-only into the root at their own paths, with their
bins first on PATH. Nothing else under the home folder becomes visible, and a
folder that would expose the server's own files is refused.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from autornd.config import settings
from autornd.engine import compute_check
from autornd.engine.compute_check import run_isolated, tool_dirs

needs_isolation = pytest.mark.skipif(
    not compute_check.isolation_available(),
    reason="no user namespaces here, so no program is run")


def _tool(base: Path, name: str, says: str) -> Path:
    folder = base / name
    (folder / "bin").mkdir(parents=True)
    exe = folder / "bin" / "kaytool"
    exe.write_text(f"#!/bin/bash\necho {says}\n")
    exe.chmod(0o755)
    return folder


class TestWhichFoldersAreKept:
    def test_absolute_existing_folders_are_kept_in_order(self, tmp_path, monkeypatch):
        a, b = _tool(tmp_path, "a", "a"), _tool(tmp_path, "b", "b")
        monkeypatch.setattr(settings, "compute_check_tool_dirs", f" {a} ,{b},{a}")
        assert tool_dirs() == [str(a.resolve()), str(b.resolve())]

    def test_missing_and_relative_folders_are_left_out(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "compute_check_tool_dirs",
                            f"{tmp_path}/nope,relative/env")
        assert tool_dirs() == []

    def test_a_folder_holding_the_server_is_refused(self, monkeypatch):
        here = Path.cwd().resolve()
        monkeypatch.setattr(settings, "compute_check_tool_dirs",
                            f"{here},{here.parent},/,{Path.home()},/home")
        assert tool_dirs() == []

    def test_unset_is_the_old_environment(self, monkeypatch):
        monkeypatch.setattr(settings, "compute_check_tool_dirs", "")
        assert compute_check._environment()["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert compute_check._shut_in_command("r", "w")[-2:] == ["r", "w"]


class TestTheEnvironment:
    def test_tool_bins_come_first_and_elan_is_told_its_home(self, tmp_path, monkeypatch):
        a = _tool(tmp_path, "kaymath", "a")
        elan = _tool(tmp_path, ".elan", "lean")
        monkeypatch.setattr(settings, "compute_check_tool_dirs", f"{a},{elan}")
        env = compute_check._environment()
        assert env["PATH"].split(":")[:2] == [f"{a.resolve()}/bin", f"{elan.resolve()}/bin"]
        assert env["PATH"].endswith("/usr/local/bin:/usr/bin:/bin")
        assert env["ELAN_HOME"] == str(elan.resolve())
        assert env["HOME"] == "/work"


@needs_isolation
@pytest.mark.asyncio
class TestTheShutInProgramUsesThem:
    async def test_a_tool_runs_and_the_first_listed_wins(self, tmp_path, monkeypatch):
        first, second = _tool(tmp_path, "first", "FIRST"), _tool(tmp_path, "second", "SECOND")
        monkeypatch.setattr(settings, "compute_check_tool_dirs", f"{first},{second}")
        ran = await run_isolated('[ "$(kaytool)" = FIRST ] && exit 0 || exit 1', seconds=20)
        assert ran.outcome == "held", ran.output

    async def test_the_folder_is_read_only(self, tmp_path, monkeypatch):
        tool = _tool(tmp_path, "kaymath", "x")
        monkeypatch.setattr(settings, "compute_check_tool_dirs", str(tool))
        ran = await run_isolated(f'touch {tool}/written 2>/dev/null && exit 1 || exit 0',
                                 seconds=20)
        assert ran.outcome == "held", ran.output
        assert not (tool / "written").exists()

    async def test_nothing_beside_it_is_visible(self, tmp_path, monkeypatch):
        tool = _tool(tmp_path, "kaymath", "x")
        secret = tmp_path / "secret.env"
        secret.write_text("KEY=not-for-the-program\n")
        monkeypatch.setattr(settings, "compute_check_tool_dirs", str(tool))
        ran = await run_isolated(f'[ -e {secret} ] && exit 1 || exit 0', seconds=20)
        assert ran.outcome == "held", ran.output
        assert os.path.exists(secret)
