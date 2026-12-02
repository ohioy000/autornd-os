"""Free guards on the documents a user reads.

Two failure classes have each happened more than once and neither is visible to
any other test, because both live in prose rather than in code.

**Model names in user-facing docs.** Selection is anonymous; the record is not.
No model id belongs in code, configuration defaults, profiles, workflow files or
any user-facing passage that recommends or defaults to a model. It has leaked
three times: a model-routing table in an earlier CLAUDE.md, a model nickname in
the changelog, and a named search model in the README and `.env.example`.

`HANDOVER.md` and everything under `docs/` are **exempt by policy**, not by
oversight. They are the lab notebook: §6 records what was measured and naming
the subject of a measurement is the whole point of a record. The rule tightens
the closer a document sits to configuration.

**A test count that drifts.** The README badge said 339 while the suite was 501.
"""

from __future__ import annotations

import pytest
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Read by users, so anonymous. HANDOVER.md and docs/ are deliberately absent.
#
# Shipped configuration counts too, and counts harder: a workflow file and a
# profile are copied and edited rather than read once, so a model id in one
# propagates into every fork of it. The policy calls this the strictest end of
# the rule — the closer a document sits to configuration, the less room there
# is for a vendor name.
USER_FACING = ["README.md", ".env.example", "AGENTS.md", "CLAUDE.md",
               "CONTRIBUTING.md", "CHANGELOG.md"]

SHIPPED_CONFIG = ["profiles/*.yaml", "workflows/*.yaml"]


def _scanned_paths(root):
    paths = [root / name for name in USER_FACING]
    for pattern in SHIPPED_CONFIG:
        paths.extend(sorted(root.glob(pattern)))
    return paths

# The families that have actually leaked, plus the vendor prefixes an id uses.
# The last line was added by the final audit of 2026-12-02, which found
# CHANGELOG.md naming three models this list did not know.
MODEL_NAMES = re.compile(
    r"glm|deepseek|minimax|sonar|perplexity|gemini|kimi|qwen|gpt-|mistral"
    r"|llama|claude|openai|anthropic|moonshot|z-ai"
    r"|haiku|sonnet|\bopus\b|hy4|\bflash\b",
    re.IGNORECASE,
)

# Not selections. "OpenAI chat-completions" is the wire protocol's industry
# name and there is no vendor-neutral synonym for it; the others are this
# repo's own filenames and tooling.
ALLOWED = [
    "OpenAI-compatible",
    "OpenAI chat-completions",
    "CLAUDE.md",
    # The agent-tooling directory, which is this repo's own filename in exactly
    # the sense CLAUDE.md is. Added when the on-demand context modules landed
    # and every `.claude/context/<topic>.md` reference in CLAUDE.md read as a
    # vendor-prefixed model id to the regex. Stripping the directory prefix
    # leaves the rest of the path scanned, so a real id inside one of those
    # names would still be caught.
    ".claude/",
    "Claude Code",
    # A review's file name, cited by path; renaming it would break the record.
    "2026-11-22-triage-model-hy4-flash.md",
]


def _offending_lines(text: str) -> list[tuple[int, str]]:
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line
        for allowed in ALLOWED:
            stripped = stripped.replace(allowed, "")
        if MODEL_NAMES.search(stripped):
            hits.append((n, line.strip()))
    return hits


class TestNoModelNamesInUserFacingDocs:
    def test_every_user_facing_doc_is_anonymous(self):
        found: list[str] = []
        paths = _scanned_paths(ROOT)
        assert len(paths) > len(USER_FACING), "the config globs matched nothing"
        for path in paths:
            assert path.exists(), f"{path} is missing"
            name = path.relative_to(ROOT)
            for n, line in _offending_lines(path.read_text(encoding="utf-8")):
                found.append(f"{name}:{n}: {line}")
        assert not found, (
            "model ids in user-facing documentation — keep the measurement, "
            "anonymize the subject, and put the named version in HANDOVER.md "
            "§6 or docs/handover-review.md:\n  " + "\n  ".join(found)
        )

    def test_the_guard_would_actually_catch_one(self):
        """A guard nobody has seen fail is a guard nobody knows works."""
        assert _offending_lines("we run deepseek-v4 on triage")
        assert not _offending_lines("any OpenAI-compatible endpoint works")


class TestReadmeBadgeMatchesTheSuite:
    """The badge is a claim about this repo, so it is checked like one.

    Collection is run in a subprocess rather than read off the current session,
    because the session count is wrong whenever anyone runs a subset — which is
    most of the time while developing.
    """

    def test_badge_count_matches_collected_tests(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        badge = re.search(r"tests-(\d+)%20passing", readme)
        assert badge, "the README tests badge is missing or has changed shape"

        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/", "--collect-only", "-q"],
            cwd=ROOT, capture_output=True, text=True,
        )
        collected = re.search(r"(\d+) tests? collected", proc.stdout)
        assert collected, f"could not read a collected count:\n{proc.stdout[-500:]}"

        assert int(badge.group(1)) == int(collected.group(1)), (
            f"README badge says {badge.group(1)} tests, collection found "
            f"{collected.group(1)}. Update the badge, the Testing section and "
            f"the Project Structure comment together — they drifted to 339 "
            f"against a real 501 once already."
        )


class TestTheReadmeYamlExcerptIsTheRealThing:
    """A hand-copied YAML excerpt drifts. This one is the third exhibit.

    HANDOVER §3.1 carried a hand-copied node table for twelve blueprints and
    was wrong about the loop by two exits when it was finally read; the fix
    there was to generate the table. The README's *Workflows Are Files*
    excerpt is the same shape of claim — real node ids, presented as the file
    — and it drifted the same way: it showed a five-node `build_loop` exiting
    on `validate.green` long after the fold and the block nodes landed.

    So it is compared rather than eyeballed. The excerpt may show a SUBSET of
    the file's nodes and of each node's fields — it is an illustration, and a
    short one is better — but every field it does show must equal the file.
    Drop a node from the excerpt and this says nothing about it; misquote one
    and it fails.
    """

    WORKFLOW = "workflows/full-team.yaml"

    @staticmethod
    def _excerpt() -> list[dict]:
        import yaml

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", readme, re.DOTALL)
        for block in blocks:
            if "id: build_loop" not in block:
                continue
            return yaml.safe_load(block)
        raise AssertionError(
            "the README no longer carries a yaml block naming build_loop — if "
            "the excerpt moved, move this guard with it rather than deleting it")

    def test_every_excerpted_field_matches_the_workflow_file(self):
        import yaml

        real = {n["id"]: n for n in
                yaml.safe_load((ROOT / self.WORKFLOW).read_text())["nodes"]}
        wrong = []
        for shown in self._excerpt():
            node = real.get(shown["id"])
            if node is None:
                wrong.append(f"{shown['id']}: not a node in {self.WORKFLOW}")
                continue
            for key, value in shown.items():
                if node.get(key) != value:
                    wrong.append(
                        f"{shown['id']}.{key}: README says {value!r}, "
                        f"the file says {node.get(key)!r}")
        assert not wrong, "; ".join(wrong)


class TestTheWorkflowComparisonTableIsTheRealThing:
    """The README's cheapest claim about the graph, re-derived rather than read.

    The table under *Workflows Are Files* says what two shapes cost against the
    same expectations. It said `11`/`24` and `8`/`15` while the harness it
    describes reported `10`/`17` and `7`/`14` — the full-team
    never-converges figure was out by seven, which is a whole rework loop. The
    provenance of the old numbers is recorded nowhere, so they could not be
    reconciled, only re-measured (convention 18: a reading is a reading).

    Re-derived here with the apparatus the README names — the same scripted
    client and settings as
    `test_evals.py::TestSuiteReports::test_the_same_suite_can_compare_two_workflows`,
    which is what "measured against each other with mocks, in under a second,
    for nothing" refers to. Deterministic: three consecutive runs agreed.

    A number in a document that no test derives is a number that drifts. This
    is the second such guard in this file and the fourth hand-copied fact in
    this repo to have gone stale.
    """

    @staticmethod
    async def _calls(workflow: str, *, green: bool) -> int:
        from tests.test_evals import SETTINGS, make_client, scripted
        from autornd.evals.runner import run_suite
        from autornd.evals.scenario import parse
        from autornd.graph.spec import load

        scenarios = [parse({"id": "s", "request": "Add retry",
                            "expect": {"status": "completed"}})]
        report = await run_suite(
            scenarios, load(f"workflows/{workflow}.yaml"),
            lambda: make_client(scripted(green=green)), SETTINGS)
        return report.calls

    @staticmethod
    def _table() -> dict[str, tuple[int, int]]:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        rows = re.findall(
            r"^\|\s*`(full-team|lean)`\s*\|\s*\*{0,2}(\d+) calls\*{0,2}\s*"
            r"\|\s*\*{0,2}(\d+) calls\*{0,2}\s*\|$",
            readme, re.MULTILINE)
        assert len(rows) == 2, (
            "the README's workflow comparison table is missing or reshaped — if "
            "it moved, move this guard with it rather than deleting it")
        return {name: (int(happy), int(never)) for name, happy, never in rows}

    @pytest.mark.asyncio
    async def test_both_rows_match_the_harness(self):
        claimed = self._table()
        wrong = []
        for workflow, (happy, never) in claimed.items():
            for label, stated, green in (("happy path", happy, True),
                                         ("never converges", never, False)):
                actual = await self._calls(workflow, green=green)
                if actual != stated:
                    wrong.append(f"{workflow} {label}: README says {stated}, "
                                 f"the harness reports {actual}")
        assert not wrong, "; ".join(wrong)

    @pytest.mark.asyncio
    async def test_lean_is_still_the_cheaper_shape_on_both_arms(self):
        """The table's actual argument, independent of the exact figures."""
        claimed = self._table()
        assert claimed["lean"][0] < claimed["full-team"][0]
        assert claimed["lean"][1] < claimed["full-team"][1]


class TestCIAsksAboutStateNotOnlyEvents:
    """ARCH-20260922-013. `main` was red for about 87 hours and CI produced
    ZERO failed runs in that window.

    Not a discipline failure — a **trigger-shape** failure. `on: push` and
    `on: pull_request` can only answer *"did this change break anything"*. When
    nobody is pushing, the only question with an answer is *"is main green right
    now"*, and nothing was asking it. The two failures that opened the window
    (runs #52 and #53, the only failures in 116 runs) mark its beginning, not
    its duration.

    The guard is on the trigger, not on the jobs: a schedule silently removed
    would restore the blind spot without failing anything else.
    """

    CI = ROOT / ".github" / "workflows" / "ci.yml"

    def _on(self) -> dict:
        import yaml
        loaded = yaml.safe_load(self.CI.read_text(encoding="utf-8"))
        # YAML 1.1 reads a bare `on` as the boolean True. Both spellings are
        # accepted so this guard cannot be defeated by a parser quirk.
        return loaded.get("on") or loaded.get(True) or {}

    def test_ci_declares_a_schedule(self):
        schedule = self._on().get("schedule")
        assert schedule, (
            "CI has no schedule trigger. Without one it reports events and not "
            "state, which is how main stayed red for 87 hours with no failed run.")
        assert any(entry.get("cron") for entry in schedule)

    def test_the_push_and_pull_request_triggers_are_still_there(self):
        """The schedule is additive. Losing either existing trigger would trade
        one blind spot for two."""
        on = self._on()
        assert "push" in on and "pull_request" in on

    def test_the_workflow_is_one_workflow(self):
        """Two copies of a check drift — convention 24's own exhibit. The
        scheduled run must be the same workflow, not a second file."""
        workflows = sorted(p.name for p in (ROOT / ".github" / "workflows").glob("*.yml"))
        assert workflows == ["ci.yml"], workflows


class TestUnguardedCountsStayDeleted:
    """A5 (ARCH-20260930-100), in the spirit of D29: CLAUDE.md and
    .claude/context/testing.md stated test and class counts no guard read,
    and they drifted (215 classes across 55 files against 240 across 61;
    58 files and 1045 tests). The examples stay; the numbers are deleted,
    and the counts that remain are generated or guarded elsewhere."""

    FILES = ("CLAUDE.md", ".claude/context/testing.md")
    # A stated count of tests, test files or test classes, in any wording.
    COUNT = re.compile(r"\b\d+\s+(?:such\s+classes|test\s+files|tests\b|"
                       r"test\s+classes|classes\s+across)", re.I)

    @pytest.mark.parametrize("name", FILES)
    def test_no_test_count_is_stated(self, name):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert text.strip(), f"{name} read empty; the check saw nothing"
        found = self.COUNT.findall(text)
        assert not found, f"{name} states an unguarded test count again: {found}"


# ── The README's lists, derived rather than kept ─────────────────────────────
#
# 2026-10-21: an outside reader found the README contradicting itself four
# ways. Its scope named seven workflows and its table "six ship", while eight
# files sat in workflows/. It said "publishes no dollar figures" beside a dozen
# of them. It said auth was open by default, a sentence D45 had made false on
# 2026-10-02. And it cited ruling numbers a reader cannot look up. None of
# those lines had a guard, so each drifted the way the badge did in 2026-09.
# The fix states mechanisms in the README and checks every list that stays
# against the thing it lists.

def _section(text: str, heading: str) -> str:
    """The body of one `## heading` section, up to the next `## `."""
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start:end if end != -1 else len(text)]


def _first_cells(text: str, lead: str) -> list[str]:
    """The first cell of each body row of the table that follows `lead`."""
    after = text[text.index(lead):].splitlines()[1:]
    rows: list[str] = []
    for line in after:
        if not line.strip():
            if rows:
                break
            continue
        if not line.startswith("|"):
            break
        cell = line.split("|")[1].strip()
        if set(cell) <= {"-", ":", " "}:
            continue
        rows.append(cell)
    return rows[1:]  # the header row


def _workflow_drift(readme: str) -> list[str]:
    listed = {c.strip("`") for c in _first_cells(
        _section(readme, "Workflows Are Files"), "The workflows that ship")}
    shipped = {p.stem for p in (ROOT / "workflows").glob("*.yaml")}
    return ([f"workflows/{w}.yaml is not in the README table" for w in sorted(shipped - listed)]
            + [f"the README lists {w}, which is not a file in workflows/" for w in sorted(listed - shipped)])


def _tier_drift(readme: str) -> list[str]:
    from autornd.config import _OPTIONAL_TIERS, _TIER_HELP

    tiers = _section(readme, "Model Tiers")
    wrong = []
    for lead, source in (("**Required**", _TIER_HELP), ("**Optional**", _OPTIONAL_TIERS)):
        listed = {c.strip("*").strip().lower() for c in _first_cells(tiers, lead)}
        configured = {k.removeprefix("model_") for k in source}
        if listed != configured:
            wrong.append(f"{lead} tiers: README {sorted(listed)}, config {sorted(configured)}")
    return wrong


def _check_drift(readme: str) -> list[str]:
    from autornd.graph.checks import registry

    named = [c.strip("`") for c in _first_cells(
        _section(readme, "Deterministic Checks"), "Some of them")]
    assert named, "the check table read empty; the guard saw nothing"
    return [f"the README names check {c!r}, which is not registered" for c in named
            if c not in registry]


def _roster_drift(readme: str) -> list[str]:
    from autornd.models.verdicts import normalise_key
    from autornd.profiles import load_profile

    listed = {normalise_key(c) for c in _first_cells(
        _section(readme, "Specialists"), "The engineering profile's roster")}
    shipped = {normalise_key(r) for r in load_profile("engineering").roles}
    return ([f"role {r} is not in the README roster" for r in sorted(shipped - listed)]
            + [f"the README roster lists {r}, which is not a shipped role" for r in sorted(listed - shipped)])


# A dollar amount; and a ruling number or the word a reader would search for.
_DOLLARS = re.compile(r"\$\s?\d")
_RULING = re.compile(r"\bD\d{2}\b|\bRuling\b")


class TestTheReadmeListsAreTheRealThing:
    """Every list the README keeps is compared with what it lists."""

    @staticmethod
    def _readme() -> str:
        return (ROOT / "README.md").read_text(encoding="utf-8")

    def test_the_workflow_table_is_the_workflows_directory(self):
        assert not _workflow_drift(self._readme())

    def test_the_tier_tables_are_the_configured_tiers(self):
        assert not _tier_drift(self._readme())

    def test_every_check_the_readme_names_is_registered(self):
        assert not _check_drift(self._readme())

    def test_the_specialist_table_is_the_shipped_roster(self):
        assert not _roster_drift(self._readme())

    def test_the_readme_states_no_dollar_figures(self):
        found = _DOLLARS.findall(self._readme())
        assert not found, f"the README states dollar figures again: {found}"

    def test_the_env_example_states_no_dollar_figures(self):
        """Owner's ruling, 2026-12-02 (final audit S8-12): rule 4 says no prices in config."""
        found = _DOLLARS.findall((ROOT / ".env.example").read_text(encoding="utf-8"))
        assert not found, f".env.example states dollar figures again: {found}"

    def test_the_readme_cites_no_ruling_numbers(self):
        found = _RULING.findall(self._readme())
        assert not found, f"the README cites rulings a reader cannot look up: {found}"


class TestTheReadmeListGuardsWouldCatchDrift:
    """Each guard above, shown failing on the drift it exists for."""

    @staticmethod
    def _readme() -> str:
        return (ROOT / "README.md").read_text(encoding="utf-8")

    def test_a_dropped_workflow_row_is_caught(self):
        text = re.sub(r"^\| `plan-probe` \|.*\n", "", self._readme(), flags=re.M)
        assert _workflow_drift(text) == ["workflows/plan-probe.yaml is not in the README table"]

    def test_a_dropped_optional_tier_is_caught(self):
        text = re.sub(r"^\| \*\*Recompute\*\* \|.*\n", "", self._readme(), flags=re.M)
        assert _tier_drift(text) and "recompute" in _tier_drift(text)[0]

    def test_an_unregistered_check_is_caught(self):
        text = self._readme().replace("| `totals_reconcile` |", "| `totals_balance` |")
        assert _check_drift(text) == ["the README names check 'totals_balance', which is not registered"]

    def test_a_dropped_specialist_is_caught(self):
        text = re.sub(r"^\| Supply Chain \|.*\n", "", self._readme(), flags=re.M)
        assert _roster_drift(text) == ["role supply_chain is not in the README roster"]

    def test_a_dollar_figure_and_a_ruling_number_are_caught(self):
        assert _DOLLARS.findall("a run cost $0.06")
        assert _RULING.findall("see Ruling D53")
        assert not _DOLLARS.findall("costs are in dollars")


def test_the_names_the_final_audit_found_are_caught():
    """Final audit, 2026-12-02: CHANGELOG.md named three models the list did not know."""
    for line in ("a Haiku reading", "on the Flash model", "the hy4 triage", "a Sonnet judge", "Opus did"):
        assert _offending_lines(line), line
    assert not _offending_lines("a flashing light and an opuscule")
