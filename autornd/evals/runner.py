"""Runs scenarios against a workflow and reports what held.

Bounded on purpose. An eval sweep that can run away is one you stop running,
and a suite you do not run is worth nothing — so every run carries a call
ceiling and a wall-clock deadline, and exceeding either is a recorded failure
rather than a hang.

The same runner drives mocked and live clients. Mocked is free and instant and
catches regressions in shape; live costs money and measures quality. Both score
against the same expectations.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from autornd.evals.assertions import AssertionResult, RunOutcome, score
from autornd.evals.scenario import Scenario
from autornd.graph.adapter import PhaseRunner
from autornd.graph.checks import (
    asks_anchored, criteria_addressed, numbers_consistent,
)
from autornd.graph.executor import GraphExecutor
from autornd.graph.spec import WorkflowSpec
from autornd.routing.openrouter import (
    BudgetExceeded, OpenRouterClient, ProviderFailure,
)

logger = logging.getLogger(__name__)

__all__ = [
    "EvalReport",
    "ResultsLog",
    "SweepBudget",
    "RepeatedReport",
    "RepeatedRun",
    "ScenarioRun",
    "replay_reading_sheet",
    "run_repeated",
    "run_scenario",
    "run_suite",
]

DEFAULT_CALL_CEILING = 40
DEFAULT_TIMEOUT_SECONDS = 600.0


# 0.1 + 0.1 + 0.1 is 0.30000000000000004, which is larger than a 0.30 cap. A
# budget that refuses the last unit it was sized for is worse than useless, so
# every comparison carries a tolerance far below a cent.
_BUDGET_EPSILON = 1e-9


@dataclass
class SweepBudget:
    """An aggregate ceiling across a whole invocation.

    `--max-spend` bounds one scenario-run, and every repetition builds a fresh
    client carrying that ceiling — so it says nothing about what an invocation
    costs. Thirty-six scenarios at three repetitions with `--max-spend 0.25` is
    a $27 ceiling. This is the same defect as B10, which was a budget counting
    nodes when the thing worth counting was calls: a limit on the wrong unit
    reads like a limit.

    Two enforcement modes, both decided before any paid call is made:

    **Fit rule** — when a per-unit cap is also set, a unit starts only if it
    could not possibly overrun the sweep cap. That makes the sweep cap a hard
    guarantee and means no unit is ever killed mid-flight by it. It is
    deliberately conservative: a unit is skipped even when it would have cost
    far less than its cap. The guarantee is worth the occasional early stop.

    **Backstop** — with no per-unit cap there is nothing to reason about in
    advance, so the unit starts with its client ceiling set to whatever is left
    and the existing BudgetExceeded machinery stops it at the crossing.

    Overshoot is then bounded by the calls already in flight — NOT by one call,
    which is what this was designed assuming. Feasibility, domain review and
    final review each fan out with asyncio.gather, so a whole roster can be
    billed between the crossing and the raise; measured at two calls with a
    two-specialist roster. The bound is the widest fan-out. That is the price
    of the parallelism, and it is why the fit rule is the stronger guarantee:
    with a per-unit cap set there is no overshoot at all.
    """

    cap: float
    spent: float = 0.0
    # For the summary line: how much of the sweep actually ran.
    started: int = 0
    skipped: int = 0

    @property
    def remaining(self) -> float:
        return max(0.0, self.cap - self.spent)

    def can_start(self, per_unit_cap: float | None) -> bool:
        if per_unit_cap is not None:
            return self.spent + per_unit_cap <= self.cap + _BUDGET_EPSILON
        return self.spent < self.cap - _BUDGET_EPSILON

    def unit_ceiling(self, per_unit_cap: float | None) -> float:
        """Compose the two ceilings rather than duplicating either.

        Under the fit rule the remaining budget is never the binding one, so
        this returns the per-unit cap; under the backstop there is no per-unit
        cap and it returns the remainder. One expression covers both.
        """
        if per_unit_cap is None:
            return self.remaining
        return min(per_unit_cap, self.remaining)

    def record(self, cost: float) -> None:
        """Called after every unit that started, including failed and aborted
        ones — an abort still cost whatever it spent before it stopped."""
        self.spent += cost
        self.started += 1

    def skip(self, per_unit_cap: float | None = None) -> str:
        """Mark one unit as never started, and say so in its own words.

        The words matter, and they were wrong. Measured 2026-09-22 on the
        B17-R1 validation: one unit ran at $0.1547 against a $0.50 sweep cap
        and the second was skipped with "sweep budget exhausted". **31% of a
        cap is not exhaustion.** The unit was skipped by the FIT RULE — with a
        $0.50 per-unit cap and $0.3453 remaining, no unit could be guaranteed
        to fit, which is the conservative behaviour the fit rule exists to
        provide and is not the same fact as running out of money.

        Reporting the conservative case as the exhausted case cost half a
        registered sample and sent an investigation after an arithmetic bug
        that was not there (B19).
        """
        self.skipped += 1
        if per_unit_cap is not None and self.remaining > _BUDGET_EPSILON:
            return (f"skipped: ${self.remaining:.4f} left of ${self.cap:.2f} "
                    f"cannot guarantee a unit capped at ${per_unit_cap:.2f} "
                    f"(fit rule — the budget is not exhausted)")
        return (f"skipped: sweep budget exhausted "
                f"(${self.spent:.4f} of ${self.cap:.2f} spent)")

    def units_that_can_ever_start(self, per_unit_cap: float | None) -> int | None:
        """How many units this configuration permits, before anything is paid.

        Free, and it would have caught a pre-registration that asked for n=2
        under `--max-spend 0.50 --max-spend-sweep 0.50`: two units at a $0.50
        cap need $1.00 of a $0.50 sweep, so **exactly one unit could ever
        start** and the registered sample size was impossible on arrival.
        Nothing said so, and the shortfall was read as a defect afterwards.

        None when no per-unit cap is set — the backstop mode has nothing to
        reason about in advance, which is the same reason the fit rule does
        not apply to it.
        """
        if per_unit_cap is None or per_unit_cap <= 0:
            return None
        return int((self.cap + _BUDGET_EPSILON) // per_unit_cap)


class ResultsLog:
    """Append-only JSONL, one line per unit, flushed as each unit finishes.

    A sweep used to hold every result in memory and render once at the end, so
    killing it threw away everything it had paid for — measured at about $0.018
    on a single interrupted run, and the reason a whole invocation had to be
    repeated. A line appended and flushed is durable the moment it is written,
    which needs no signal handling and survives a kill -9 just as well as a
    clean exit.

    The header line carries the run's configuration, so a results file answers
    "which model, served by whom, under what caps" without anyone re-running
    anything. That is the B4 lesson made durable: a sector that fails is priced
    against its serving before a prompt is blamed.
    """

    def __init__(self, path: str | Path, config: dict[str, Any] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8")

        # B20. Flushing was never the problem and already worked; what killed a
        # $0.1547 run on 2026-09-22 was `git stash -u` UNLINKING the file while
        # the handle was open. Flushed bytes went to an inode with no directory
        # entry and died with the handle.
        #
        # The default results path is git-IGNORED and was never exposed —
        # `stash -u` takes untracked files, not ignored ones. The loss happened
        # because `--results-file` was aimed at `docs/traces/`, which is TRACKED
        # (60 committed files) and is the evidence model: ignoring it, which is
        # the obvious-looking fix, would stop traces being committed at all.
        #
        # So the repair is a mirror outside the working tree rather than a
        # change to where the evidence lives. No git operation on this
        # repository can reach it.
        self.mirror_path = _durable_mirror(self.path)
        self._mirror = None
        if self.mirror_path is not None:
            self.mirror_path.parent.mkdir(parents=True, exist_ok=True)
            self._mirror = self.mirror_path.open("a", encoding="utf-8")

        self._write({"record": "header",
                     "written_at": datetime.now(timezone.utc).isoformat(),
                     **(config or {})})

    def _write(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, default=str)
        for handle in (self._handle, self._mirror):
            if handle is None:
                continue
            handle.write(line + "\n")
            # Durability is the entire point; buffering it away would restore
            # the bug this class exists to fix.
            handle.flush()

    def record(self, run: "ScenarioRun", workflow: str, repetition: int) -> None:
        self._write({
            "record": "unit",
            "scenario": run.scenario.id,
            "workflow": workflow,
            "repetition": repetition,
            "passed": run.passed,
            "skipped": run.skipped,
            "status": run.status,
            "error": run.error,
            # Ruling D23: the runner's stop-reason travels beside the
            # workflow terminal, never inside it. None when the workflow
            # concluded on its own.
            "stop_reason": run.stop_reason,
            "calls": run.calls,
            "seconds": round(run.seconds, 3),
            "cost": run.cost,
            "cost_by_tier": run.cost_by_tier,
            "calls_by_tier": run.calls_by_tier,
            "providers_by_function": run.providers_by_tier,
            "models_by_function": run.models_by_tier,
            "refused_lookups": run.refused_lookups,
            "normalised_verdicts": run.normalised_verdicts,
            "normalised_by_kind": run.normalised_by_kind,
            "tokens_by_tier": run.tokens_by_tier,
            "rejections_by_tier": run.rejections_by_tier,
            "rejections_by_provider": run.rejections_by_provider,
            "provider_failures": run.provider_failures,
            "reasoning_tokens_by_tier": run.reasoning_tokens_by_tier,
            "no_reasoning_by_provider": run.no_reasoning_by_provider,
            "lost_to_empty": run.lost_to_empty,
            "spend_guard_blind": run.spend_guard_blind,
            # Ruling D45 (5): the worst case kept from calls that failed after
            # dispatch, and those calls with their kind. What a run is on the
            # hook for is part of what it cost to start.
            "unreconciled_liability": run.unreconciled_liability,
            "failed_after_dispatch": run.failed_after_dispatch,
            "retries": run.retries,
            "seconds_by_phase": run.seconds_by_phase,
            # Ruling D38: one entry per executed node, in path order, so pace
            # and the judging share are read off the record instead of
            # estimated (094's eleven minutes were an estimate, bounds 4-22).
            "steps": run.steps,
            # Ruling D38's typed record. Null only for a unit that never ran.
            "watchdog": run.watchdog,
            # Ruling D37's block. Instrument repair found by 094: ScenarioRun
            # carried these three since 093, and this writer dropped all of
            # them. 093's tests read the in-memory block and never the file
            # (convention 22).
            "regrounding": run.regrounding,
            "feasibility_blockers": run.feasibility_blockers,
            "reason": run.reason,
            "regrounding_rounds": run.regrounding_rounds,
            "assumptions_declared": run.assumptions_declared,
            "assertions": [
                {"name": r.name, "passed": r.passed,
                 "wanted": r.wanted, "got": r.got, "detail": r.detail}
                for r in run.results
            ],
            "path": run.path,
            "iterations": run.iterations,
            # Ruling D48 (and 111's first question, answered): every check
            # that did not check, on the unit record beside the per-iteration
            # list that keeps its own. Written field by field like the rest.
            "checks_not_checked": run.checks_not_checked,
            "verdicts": run.verdicts,
            # Ruling D51 (7): the unendorsed candidate — the
            # last answer a non-completed terminal kept, with
            # its open dissents and their anchors. Null on a
            # completed run and one with no implementation.
            "candidate": run.candidate,
        })

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()
        if self._mirror is not None and not self._mirror.closed:
            self._mirror.close()

    def __enter__(self) -> "ResultsLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _git_ignored(path: Path) -> bool:
    """Would git leave this path alone? Asked of git, not guessed from a name."""
    try:
        return subprocess.run(
            ["git", "check-ignore", "-q", str(path)],
            cwd=path.parent if path.parent.exists() else Path.cwd(),
            capture_output=True,
        ).returncode == 0
    except Exception:
        return False


def _durable_mirror(path: Path) -> Path | None:
    """Where to keep a second copy a git operation cannot reach, or None.

    None when there is nothing to protect against: a path outside any working
    tree, or one git is already ignoring — the default `evals/results/` is
    ignored and was never at risk. Mirroring those would be storage spent on a
    hazard that does not exist.

    The mirror lives under XDG state, which is deliberately not configurable
    from inside the repository: a mirror a repository can relocate is a mirror
    a repository can delete.
    """
    resolved = path.resolve()
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=resolved.parent, capture_output=True, text=True,
        )
    except Exception:
        return None
    if inside.returncode != 0:
        return None                       # not in a working tree
    if _git_ignored(resolved):
        return None                       # git already leaves it alone

    root = Path(inside.stdout.strip())
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "autornd" / "traces" / root.name / resolved.name


def default_results_path(suite: str) -> Path:
    """evals/results/<utc-timestamp>-<suite>.jsonl"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = Path(suite).name.replace(".yaml", "") or "suite"
    return Path("evals/results") / f"{stamp}-{slug}.jsonl"


@contextlib.contextmanager
def _isolated_store():
    """Give each scenario its own knowledge store.

    Research ingests what it looks up, which is right for a real workflow and
    wrong for an experiment: in a twelve-scenario sweep the first scenario's
    findings grounded all eleven after it, so only one was a genuine
    empty-store test. Product behaviour is unchanged; the harness just stops
    letting scenarios contaminate each other.
    """
    from autornd.config import settings

    # The store builds a fresh client from settings.chromadb_path on every call,
    # so redirecting the path is all the isolation needed.
    original = settings.chromadb_path
    with tempfile.TemporaryDirectory(prefix="autornd-eval-") as tmp:
        settings.chromadb_path = tmp
        try:
            yield tmp
        finally:
            settings.chromadb_path = original


def _provider_line(runs) -> str:
    """Which upstream served each tier across the whole suite.

    A model id is not a system. The same id served by a different provider gave
    70-token replies at a thirtieth of the price and classified four sectors
    differently between two runs of this suite — so the answer to "did my change
    break this?" often lives on this line.
    """
    seen: dict[str, set[str]] = {}
    for run in runs:
        for tier, providers in (run.providers_by_tier or {}).items():
            seen.setdefault(tier, set()).update(providers)
    if not seen:
        return ""
    return "served by: " + ", ".join(
        f"{tier} via {'/'.join(sorted(p))}" for tier, p in sorted(seen.items()))


def _refusal_line(runs) -> str:
    """Say it loudly when lookups were refused.

    A unit whose lookups were all refused scores zero and reads exactly like a
    model that found nothing. In 007 that difference was recoverable only by
    going and counting lookups per unit by hand, after the scores had already
    been written down.
    """
    refused = sum(getattr(r, "refused_lookups", 0) or 0 for r in runs)
    if not refused:
        return ""
    affected = sum(1 for r in runs if getattr(r, "refused_lookups", 0))
    return (f"!! {refused} lookup(s) refused across {affected} unit(s) — "
            f"their scores are not a measurement of the model")


def _tier_line(by_tier: dict[str, float]) -> str:
    """Where the money went, biggest first.

    A single total hides the thing worth knowing: one search tier can outweigh
    every other call in a workflow combined, and until now it did not appear in
    any total at all.
    """
    if not by_tier:
        return "spend by tier: nothing billed"
    ordered = sorted(by_tier.items(), key=lambda kv: -kv[1])
    return "spend by tier: " + ", ".join(f"{t} ${c:.4f}" for t, c in ordered)


# Kept as an alias: the budget is now enforced by the client, so research
# lookups and reranking count against it too. They never did before — the
# ceiling only saw nodes that passed through run_ai.
CallCeilingExceeded = BudgetExceeded


class BoundedRunner(PhaseRunner):
    """A PhaseRunner whose client refuses to exceed its budget.

    MAX_ITERATIONS bounds loops but not total spend: a workflow with a wide
    fan-out can make many calls per iteration, and research lookups are made
    outside the node machinery entirely. Setting the ceiling on the client
    bounds every path, including the ones that used to be free.
    """

    def __init__(self, client: OpenRouterClient, ceiling: int,
                 spend_ceiling: float | None = None) -> None:
        super().__init__(client)
        self.ceiling = ceiling
        client.reset_accounting()
        client.call_ceiling = ceiling
        client.spend_ceiling = spend_ceiling

    @property
    def calls(self) -> int:
        return self.client.calls


@dataclass
class ScenarioRun:
    scenario: Scenario
    results: list[AssertionResult]
    calls: int
    seconds: float
    cost: float = 0.0
    error: str | None = None
    path: list[str] = field(default_factory=list)
    # Where the money went. A total hides the thing worth seeing: one search
    # tier can outweigh every other call in a workflow.
    cost_by_tier: dict[str, float] = field(default_factory=dict)
    calls_by_tier: dict[str, int] = field(default_factory=dict)
    # Who served each tier. Recorded because a suite that drops six sectors
    # between runs looks like a code regression until you can see that a model
    # id changed hands.
    providers_by_tier: dict[str, list[str]] = field(default_factory=dict)
    # The model each reply named, per tier: what a pin changes and the provider alone cannot show.
    models_by_tier: dict[str, list[str]] = field(default_factory=dict)
    # Every node's typed verdict, as plain dicts. The harness used to throw
    # these away the moment it had scored them, which made diagnosing a past
    # sweep impossible: Blueprint 005 set out to read eighteen triage verdicts
    # it had already paid for and found nothing left to read. Scoring tells you
    # *that* a sector failed; only the verdict says why, and re-buying it costs
    # money and cannot reproduce the run that actually failed.
    verdicts: dict[str, Any] = field(default_factory=dict)
    # The terminal status of the run — completed, blocked, escalated. Scored by
    # the `status` assertion already, but a result file needs it in its own
    # right: "blocked" and "failed an assertion" are different outcomes.
    status: str = ""
    # Ruling D23: how the runner stopped the run, separate from the
    # workflow's terminal. None when the workflow concluded on its own;
    # "runner stopped the run: ..." when a bound (deadline, ceiling) ended
    # it from outside. A reader must be able to tell the two apart.
    stop_reason: str | None = None
    # The ruling of 2026-10-15: the provider answered 402 — the
    # account's credit is exhausted. The run's own terminal names it;
    # this flag is the typed surface the tier-3 sweep reads to stop
    # the sweep and record the units it never started.
    credit_exhausted: bool = False
    # One entry per build-loop iteration; see PhaseRunner.iterations.
    iterations: list[dict[str, Any]] = field(default_factory=list)
    # Ruling D48 (111's first question, answered): every check that did not
    # check, run-wide. The per-iteration record keeps its own list; this is
    # the unit's. A measured empty list, not an absent field (convention 28).
    checks_not_checked: list[str] = field(default_factory=list)
    # Lookups the provider refused during this unit. A unit that scored zero
    # with refusals is a poisoned reading, not a bad model.
    refused_lookups: int = 0
    # Where the wall clock went, phase -> seconds, summed across iterations. A
    # run that expires should not need buying again to say what was slow.
    seconds_by_phase: dict[str, float] = field(default_factory=dict)
    # How many verdicts had their `green` resolved from `red_cause`. This is the
    # malformed-verdict rate, and it is recorded rather than swallowed: a fix
    # that hides its own trigger stops anyone noticing when it is no longer
    # needed — or when it starts firing far more than it used to.
    normalised_verdicts: int = 0
    # And which kind. One number could say that something was normalised and
    # not what — the truth table deriving a missing `green`, coercing a
    # contradictory one, or the evidence fold — which are three different facts
    # about three different model behaviours.
    normalised_by_kind: dict[str, int] = field(default_factory=dict)
    # Prompt and completion tokens per tier. Cost alone cannot separate "this
    # tier got dearer" from "this tier was handed more to read".
    tokens_by_tier: dict[str, dict[str, int]] = field(default_factory=dict)
    # Replies the schema refused, per tier, retries included. Read beside
    # `normalised_verdicts`: a normalisation is a reply the truth table
    # repaired, a rejection is one it could not, and the pair is the whole
    # malformed rate. Both are needed because the resolution converts the
    # second into the first — without the counts, that conversion is invisible.
    rejections_by_tier: dict[str, int] = field(default_factory=dict)
    # The same refusals attributed to the serving that produced them. A tier is
    # not a system: the engineering tier is served by a dozen providers inside a
    # single run, and "the engineering tier refused" names no one.
    rejections_by_provider: dict[str, int] = field(default_factory=dict)
    # EVERY retry, reconciled: total, attributed, unattributed, by_kind, and the
    # classes the two counters above exclude. The pair of counters is correct
    # and narrow; without this, an empty pair reads as "nothing was refused"
    # when it can equally mean "the refusals were a class these do not count".
    # Measured 2026-09-22: three retries in stderr, both counters empty, and
    # nothing in the record able to tell those two readings apart.
    retries: dict[str, object] = field(default_factory=dict)
    # Provider failures that ended a call: one entry per exhausted empty-reply
    # sequence, naming the tier and the serving. Beside `rejections_by_tier`,
    # not inside it — an empty reply is not a schema rejection. A truncated
    # reply must be countable and attributable to the serving that produced
    # it; providers_by_tier already carries the serving, this carries the
    # failure.
    provider_failures: list[dict[str, Any]] = field(default_factory=list)
    # The serving plan of 2026-12-08: reasoning tokens per tier, beside
    # tokens_by_tier; the calls that asked for reasoning and got a reply
    # reporting none, by provider (NO_REASONING, counted and never acted on);
    # and the calls whose retries ran out on an empty object, whose step was lost.
    reasoning_tokens_by_tier: dict[str, int] = field(default_factory=dict)
    no_reasoning_by_provider: dict[str, int] = field(default_factory=dict)
    lost_to_empty: list[dict[str, Any]] = field(default_factory=list)
    # Ruling D37 (owner-supplied, recorded by the advisor, 2026-09-30): the
    # re-grounding block. rounds is 0 or 1 (once is ruled); blockers_first_
    # pass names what the first plan could not answer; novel/asked/findings
    # describe the one lookup; blockers_second_pass names what the second
    # plan still could not answer; assumptions lists only blockers named by
    # a plan that went on to proceed, each with its basis. Defaults are the
    # honest zero: a run that never re-grounded reports the block present
    # with zeros (convention 28 — an absent block and a measured zero are
    # different claims).
    regrounding_rounds: int = 0
    assumptions_declared: list[dict[str, Any]] = field(default_factory=list)
    # The full typed block, read off the runner like rounds/assumptions
    # above. Flat fields stay for back-compat with readers that already
    # consume them; this carries the whole round on its own keys.
    regrounding: dict[str, Any] = field(default_factory=dict)
    # R7 (ARCH-20261001-101): the hard blockers feasibility's reviewers added
    # to the plan, under their own key rather than mistaken for a plan pass.
    feasibility_blockers: list[str] = field(default_factory=list)
    # R8 (ARCH-20261001-101): the workflow's terminal sentence (state.reason)
    # for every terminal, the watchdog's included. 098's records carried
    # error null and no sentence, though each run ended on its own terminal.
    reason: str | None = None
    # F3 (ARCH-20261001-104): calls the pre-call spend guard could not bound
    # (no catalogue rate), so convention 28's "no evidence" is visible.
    spend_guard_blind: list[dict[str, Any]] = field(default_factory=list)
    # Ruling D45 (5): the worst case of every call that failed after dispatch,
    # kept as unreconciled liability for the rest of the run, and the calls
    # themselves with their kind. 0.0 and [] are measured zeros, not absent
    # fields (convention 28).
    unreconciled_liability: float = 0.0
    failed_after_dispatch: list[dict[str, Any]] = field(default_factory=list)
    # Ruling D38: every executed node as {node, iteration, kind, tier,
    # seconds, cancelled}, in path order. Empty for a unit that never ran.
    steps: list[dict[str, Any]] = field(default_factory=list)
    # Ruling D38: the watchdog's typed record (WatchdogRecord.as_dict()).
    # None only for a unit that never ran, which had no clock to watch.
    watchdog: dict[str, Any] | None = None
    # Ruling D51 (7): the unendorsed candidate a terminal that is not
    # completed keeps — the last answer, labelled unendorsed, with its
    # open dissents and their anchors. None for a completed run and one
    # that produced no implementation; answer_of reads it (never
    # delivered, never scored as shipped).
    candidate: dict[str, Any] | None = None

    # A unit the sweep budget never started is skipped in exactly the sense a
    # not-applicable one is: it produced no evidence, so it must not dilute a
    # pass rate or count towards the applicable total.
    #
    # This used to be decided by SUBSTRING-MATCHING THE ERROR MESSAGE against
    # ("not applicable", "sweep budget exhausted"), which is control flow
    # reading English and is what non-negotiable 3 forbids. It broke the moment
    # the fit rule's message was corrected (B19): a skipped unit whose message
    # no longer said "exhausted" silently started counting as a unit that RAN,
    # which would have inflated the denominator of every pass rate in a sweep
    # that hit its cap. Found 2026-09-22 by an existing test, which is the only
    # reason it did not ship.
    #
    # The flag is now set where the skip is decided. The prose match is kept
    # as a fallback ONLY for ScenarioRun objects built by older code paths and
    # by tests that construct one directly from an error string.
    was_skipped: bool = False

    _SKIP_REASONS = ("not applicable", "sweep budget exhausted")

    @property
    def skipped(self) -> bool:
        if self.was_skipped:
            return True
        return (not self.results and bool(self.error)
                and any(r in self.error for r in self._SKIP_REASONS))

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(r.passed for r in self.results)

    @property
    def failures(self) -> list[AssertionResult]:
        return [r for r in self.results if not r.passed]


@dataclass
class EvalReport:
    runs: list[ScenarioRun]
    workflow: str

    @property
    def passed(self) -> int:
        return sum(1 for r in self.runs if r.passed)

    @property
    def total(self) -> int:
        return len(self.runs)

    @property
    def calls(self) -> int:
        return sum(r.calls for r in self.runs)

    @property
    def cost(self) -> float:
        return sum(r.cost for r in self.runs)

    @property
    def seconds(self) -> float:
        return sum(r.seconds for r in self.runs)

    @property
    def cost_by_tier(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for run in self.runs:
            for tier, amount in run.cost_by_tier.items():
                totals[tier] = totals.get(tier, 0.0) + amount
        return totals

    def render(self) -> str:
        lines = [
            f"workflow: {self.workflow}",
            f"{'scenario':<28}{'result':<8}{'calls':>6}{'secs':>8}   failures",
            "-" * 92,
        ]
        for run in self.runs:
            mark = "skip" if run.skipped else ("pass" if run.passed else "FAIL")
            detail = ", ".join(
                f"{f.name}(wanted {f.wanted}, got {f.got})" for f in run.failures
            ) or (run.error or "")
            lines.append(
                f"{run.scenario.id:<28}{mark:<8}{run.calls:>6}{run.seconds:>8.1f}   "
                f"{detail[:44]}"
            )
        lines.append("-" * 92)
        applicable = self.total - sum(1 for r in self.runs if r.skipped)
        summary = f"{self.passed}/{applicable} applicable scenarios passed"
        if applicable != self.total:
            summary += f" ({self.total - applicable} not applicable)"
        summary += f"  ·  {self.calls} model calls  ·  {self.seconds:.1f}s"
        if self.cost:
            summary += f"  ·  ${self.cost:.4f}"
        lines.append(summary)
        lines.append(_tier_line(self.cost_by_tier))
        refusal = _refusal_line(self.runs)
        if refusal:
            lines.append(refusal)
        provider_line = _provider_line(self.runs)
        if provider_line:
            lines.append(provider_line)
        return "\n".join(lines)


def _phase_seconds(state) -> dict[str, float]:
    """Wall clock per node, summed over every iteration it ran in."""
    totals: dict[str, float] = {}
    for step in getattr(state, "trace", []) or []:
        if getattr(step, "skipped", False):
            continue
        totals[step.node_id] = round(
            totals.get(step.node_id, 0.0) + (getattr(step, "seconds", 0.0) or 0.0), 3)
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def _steps(state) -> list[dict[str, Any]]:
    """Every executed node, in order, with its tier and whether it was cut.

    Skips are excluded, so the list lines up with `path` one for one.
    """
    return [
        {"node": step.node_id, "iteration": step.iteration, "kind": step.kind,
         "tier": getattr(step, "tier", None), "seconds": step.seconds,
         "cancelled": bool(getattr(step, "cancelled", False))}
        for step in (getattr(state, "trace", []) or [])
        if not getattr(step, "skipped", False)
    ]


def _regrounding_block(runner, state) -> dict[str, Any]:
    """The typed re-grounding record for one run (Ruling D37, HONEST RECORD).

    Rounds is 0 or 1; blockers_first_pass names what the first plan could
    not answer; novel/asked/findings describe the one lookup;
    blockers_second_pass names what the second plan still could not answer;
    assumptions lists only blockers named by a plan that went on to proceed,
    each with its basis. When the edge did not fire the block is present
    with zeros — an absent block and a measured zero are different claims
    (convention 28). Read off the runner and the run's own state, never
    parsed from prose (non-negotiable 3).
    """
    outputs = getattr(state, "outputs", None) or {}
    lookup = outputs.get("reground_lookup") or {}
    first = getattr(runner, "regrounding_first_pass_blockers", None) or []
    rounds = int(getattr(runner, "regrounding_rounds", 0) or 0)
    # R7 (ARCH-20261001-101): only a run that re-planned has a second pass.
    # The final plan.blockers also carries feasibility's hard blockers,
    # appended in place (phases.py), so on a rounds-0 run it read as a second
    # pass no plan made: 098 run 1 showed two. Feasibility's own blockers are
    # recorded under feasibility_blockers instead.
    second: list = []
    if rounds == 1:
        second_out = outputs.get("plan") or {}
        if isinstance(second_out, dict):
            second = list(second_out.get("blockers") or [])
        else:
            second = list(getattr(second_out, "blockers", None) or [])
    return {
        "rounds": rounds,
        "blockers_first_pass": list(first),
        "novel": list(getattr(runner, "regrounding_novel", None) or []),
        "asked": int(lookup.get("asked", 0) if isinstance(lookup, dict) else 0),
        "findings": int(lookup.get("found", 0) if isinstance(lookup, dict) else 0),
        "blockers_second_pass": list(second),
        "assumptions": list(getattr(runner, "assumptions_declared", []) or []),
    }


def _partial_state(executor: GraphExecutor, request: str):
    """Whatever the run completed before it broke, rather than a blank slate.

    A run that failed is the one you most want the verdicts from. Replacing its
    state with an empty one threw away every node that had already succeeded —
    and been paid for.
    """
    from autornd.graph.executor import ExecutionState

    return getattr(executor, "state", None) or ExecutionState(request=request)


def _end_on_bound(state, bound: str, detail: str,
                  executor: "GraphExecutor | None" = None) -> None:
    """Give a bound-stopped run the typed terminal it never got (B18).

    Measured 2026-09-21 on the B14 demonstration: the unit record's `status`
    was the EMPTY STRING while `error` read "stopped at 42 model calls
    (ceiling 41)" with a per-tier breakdown. The bound was named, and named
    well. What was missing was a status, so a consumer reading the field saw a
    run that neither finished nor stopped.

    Production never had this gap. `engine/workflow.py` catches the same
    exception and persists `WorkflowStatus.BLOCKED` with the message as
    `error`, so `blocked` is the value the harness ALREADY concludes for a
    bound-stopped run — matching it here is consistency repair, not a new
    ruling about what a ceiling means.

    `state.end` sets once, so a run that reached its own terminal before the
    bound fired keeps it. That ordering matters: the bound is the reason the
    run stopped only when nothing else already ended it.

    Ruling D23: the stop-reason travels separately. `state.end` records the
    workflow terminal in status/reason; `stop_reason` records how the runner
    stopped the run. The two must never be the same field — a workflow that
    concluded blocked and a runner that killed a workflow that never
    concluded are different facts, and the -049 trace proved the record
    could not tell them apart.

    Ruling D51 (7): a bound-stopped run is a terminal that is not
    completed, so the candidate is kept and the approved pointer
    computed here too — the executor, when the bound fired inside
    the workflow's own run, holds the record the pointer reads.
    """
    reached_terminal = state.finished
    if executor is not None and not reached_terminal:
        # The partial-iteration record (the ruling of
        # 2026-10-15) is written first: the candidate's
        # approved pointer reads the iteration history, and
        # the iteration the bound landed in is part of where
        # the run was.
        executor.record_partial_iteration(state)
        executor._close_candidate(state)
    state.end("blocked", f"stopped by the {bound}: {detail}")
    if not reached_terminal:
        state.stop_reason = f"runner stopped the run: {detail}"


# The review of 2026-10-14's acceptance measurement: the
# reading sheet the review was opened on, replayed through
# the free checks the review changed. The sheet is committed
# beside this module's own results, so the replay reads the
# measured record rather than a transcription of it.
READING_SHEET = (
    Path(__file__).resolve().parents[2] / "evals" / "results"
    / "20261005T215237Z-tier3-run.reading-sheet.json"
)


def replay_reading_sheet(
        path: Path | str = READING_SHEET) -> list[dict[str, Any]]:
    """Replay the reading sheet's entries through the free
    checks, and report what each check records.

    The sheet is the measured record the review of 2026-10-14
    was opened on: one entry per sampled unit, each carrying
    the request, the answer the harness produced, and the
    scoring fixture's required items — the fixture's asks.
    Each entry is replayed the way a run's own record reads
    it: the fixture's asks are proposed and anchored
    (`asks_anchored`), coverage judges the answer against the
    anchored asks (`criteria_addressed`, over the fallback
    when nothing anchored), and consistency compares the
    request's stated figures against the answer's
    (`numbers_consistent`). No model is called — the three
    checks are free, and the replay measures exactly what the
    record would have recorded.
    """
    sheet = json.loads(Path(path).read_text())
    replays: list[dict[str, Any]] = []
    for entry in sheet["entries"]:
        request = str(entry["question"])
        answer = str(entry["answer"])
        # The fixture's asks: what each required item says
        # the answer must give, quoted as the asks node
        # quotes a proposal.
        proposals = [
            {"quote": str(item["value"])}
            for item in entry.get("required_items") or []
        ]
        anchored = asks_anchored(asks=proposals, request=request)
        coverage = criteria_addressed(
            criteria=anchored.data["quotes"], text=answer,
            fallback=anchored.data["fallback"])
        consistency = numbers_consistent(
            reference=request, implementation=answer)
        replays.append({
            "entry": entry["entry"],
            "question_id": entry["question_id"],
            "resolved_pass": str(entry.get("resolution", {})
                                 .get("verdict", "")).upper() == "PASS",
            "anchored": anchored.data["anchored"],
            "fallback": anchored.data["fallback"],
            "coverage": {"passed": coverage.passed,
                         "checked": coverage.checked,
                         "detail": coverage.detail},
            "consistency": {"passed": consistency.passed,
                            "checked": consistency.checked,
                            "conflicts": consistency.data.get(
                                "conflicts", [])},
        })
    return replays


async def run_scenario(
    scenario: Scenario,
    spec: WorkflowSpec,
    client_factory: Callable[[], OpenRouterClient],
    settings_lookup: dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_spend: float | None = None,
    budget: SweepBudget | None = None,
) -> ScenarioRun:
    unmet = scenario.unmet_requirements(set(spec.ids))
    if unmet:
        detail = "; ".join(
            f"'{key}' needs a '{node}' node" for key, node in unmet.items()
        )
        return ScenarioRun(
            scenario=scenario, results=[], calls=0, seconds=0.0,
            error=f"not applicable to workflow '{spec.name}': {detail}",
            was_skipped=True,
        )

    # Decided before a client is built, so an exhausted sweep costs nothing at
    # all — not even the first call of a unit that cannot finish.
    if budget is not None and not budget.can_start(max_spend):
        return ScenarioRun(
            scenario=scenario, results=[], calls=0, seconds=0.0,
            error=budget.skip(max_spend),
            was_skipped=True,
        )

    from autornd.knowledge import research as _research
    from autornd.models import verdicts as _verdicts
    _research.reset_refused_lookups()
    _verdicts.reset_normalisations()

    ceiling = scenario.max_calls or DEFAULT_CALL_CEILING
    spend_ceiling = budget.unit_ceiling(max_spend) if budget else max_spend
    # One call of headroom, so exceeding the expectation is reported by the
    # max_calls assertion rather than as an opaque abort.
    runner = BoundedRunner(client_factory(), ceiling + 1, spend_ceiling=spend_ceiling)

    # A scenario's own timeout wins: it knows what it is measuring.
    deadline = scenario.timeout or timeout
    # Ruling D38: the deadline is the run's declared time budget, so the
    # executor's watchdog ends the run by its own terminal, the reserve
    # before the wait_for below would kill it. This is the second clause of
    # D25, which until now existed only as the comment beside that wait_for.
    executor = GraphExecutor(spec, runner, settings_lookup, time_budget=deadline)

    started = time.perf_counter()
    error: str | None = None
    stopped_by_budget = False
    credit_exhausted = False
    try:
        with _isolated_store():
            # The outer backstop. With the watchdog armed this fires only if
            # the watchdog failed, and D38 names that as its falsifier: a
            # budgeted run whose stop_reason says the runner killed it.
            state = await asyncio.wait_for(executor.run(scenario.request), deadline)
    except asyncio.TimeoutError:
        state = _partial_state(executor, scenario.request)
        error = f"timed out after {deadline:.0f}s"
        _end_on_bound(state, "deadline", error, executor)
        # Ruling D23/D25: the deadline is a declared bound, so the run emits
        # the workflow terminal naming it — in the operator's words, exactly
        # as the call ceiling and iteration bounds do. The runner still stops
        # the run; only the record changes.
        state.stop_reason = f"runner stopped the run: {error}"
    except CallCeilingExceeded as exc:
        state = _partial_state(executor, scenario.request)
        error = str(exc)
        # Not a crash. The run was making progress and its partial state is
        # real, so the scenario's own assertions stay answerable — which is
        # what the ceiling's one call of headroom was always meant to allow.
        stopped_by_budget = True
        _end_on_bound(state, "spend ceiling" if error.startswith("stopped at $")
                      else "call ceiling", error, executor)
    except httpx.HTTPStatusError as exc:
        # The provider answered 402: the account's
        # credit is exhausted (the ruling of
        # 2026-10-15). The workflow never concluded,
        # so this is not a workflow verdict about the
        # work; it is a typed terminal naming the
        # provider's own answer, the way the
        # ProviderFailure clause names its failure.
        # The status code is the typed field the
        # provider's error carries, never the
        # message's prose (non-negotiable 3).
        state = _partial_state(executor, scenario.request)
        error = f"{type(exc).__name__}: {exc}"
        credit_event = (
            getattr(getattr(exc, "response", None),
                    "status_code", None) == 402)
        # The partial-iteration record (the ruling
        # of 2026-10-15) is written first, for the
        # same reason _end_on_bound writes it: the
        # pointer reads the history the 402 landed
        # in.
        executor.record_partial_iteration(state)
        executor._close_candidate(state)
        if credit_event:
            state.end(
                "blocked",
                f"provider credit exhausted: {exc}")
        else:
            state.end("blocked", f"{error}")
        state.stop_reason = f"runner stopped the run: {error}"
        credit_exhausted = credit_event
    except ProviderFailure as exc:
        # A provider that consumed its whole budget and emitted nothing ended
        # the run — the -071 shape. ProviderFailure subclasses RuntimeError,
        # NOT BudgetExceeded, so this clause must precede the generic
        # Exception handler and must not be folded into the ceiling branch:
        # a provider failure is not a budget decision. The workflow never
        # concluded, so this is NOT a workflow verdict about the work; it is
        # a typed terminal NAMING the provider failure, the way _end_on_bound
        # names the bound that stopped it. Ruling D23 holds: status/reason
        # carry the terminal, stop_reason carries how the runner stopped —
        # the two fields are written together here and never merged.
        state = _partial_state(executor, scenario.request)
        error = f"{type(exc).__name__}: {exc}"
        # D51 (7): a provider-failure terminal is not
        # completed — the candidate is kept and the
        # approved pointer computed before the run ends.
        # The partial-iteration record (the ruling of
        # 2026-10-15) is written first, for the same
        # reason _end_on_bound writes it: the pointer
        # reads the history the failure landed in.
        executor.record_partial_iteration(state)
        executor._close_candidate(state)
        state.end("blocked",
                  f"provider failure on tier '{exc.function}': {exc}")
        state.stop_reason = f"runner stopped the run: {error}"
        # The ScenarioRun's error is what the unit record carries: it must
        # name the failure the same way the terminal does, not the bare
        # exception string — which is what run.error would otherwise hold
        # and what the -071 record still reads.
        error = f"provider failure on tier '{exc.function}': {error}"
    except Exception as exc:  # a broken run is a result, not a crash
        state = _partial_state(executor, scenario.request)
        error = f"{type(exc).__name__}: {exc}"
        _end_on_bound(state, "unhandled error", error, executor)
    seconds = time.perf_counter() - started

    # Every unit that started is billed to the sweep, including one that failed
    # or was aborted — it spent whatever it spent before it stopped.
    if budget is not None:
        budget.record(runner.total_cost)

    # Verdicts are Pydantic models or plain values; normalise to something
    # JSON can hold without importing the schemas back to read a result file.
    verdicts: dict[str, Any] = {}
    for node_id, value in (state.outputs or {}).items():
        dump = getattr(value, "model_dump", None)
        try:
            verdicts[node_id] = dump(mode="json") if dump else value
        except Exception:      # a verdict that will not serialise is not a
            verdicts[node_id] = repr(value)   # reason to lose the whole run

    outcome = RunOutcome(state=state, calls=runner.calls,
                         cost=runner.total_cost, error=error,
                         stopped_by_budget=stopped_by_budget,
                         context=getattr(runner, "context", "") or "")
    client = runner.client
    return ScenarioRun(
        scenario=scenario,
        results=score(scenario, outcome),
        calls=runner.calls,
        seconds=seconds,
        cost=runner.total_cost,
        error=error,
        path=list(state.path),
        cost_by_tier=dict(runner.client.spend_by_function),
        calls_by_tier=dict(runner.client.calls_by_function),
        providers_by_tier={k: sorted(v) for k, v
                           in runner.client.providers_by_function.items()},
        models_by_tier={k: sorted(v) for k, v
                        in getattr(runner.client, "models_by_function", {}).items()},
        verdicts=verdicts,
        status=str(getattr(state, "status", "") or ""),
        stop_reason=getattr(state, "stop_reason", None),
        credit_exhausted=credit_exhausted,
        iterations=list(getattr(runner, "iterations", []) or []),
        # Ruling D48: the run-wide unchecked list — the union across the
        # iteration records, which each carry their own (111's first answer).
        checks_not_checked=sorted({
            name
            for entry in (getattr(runner, "iterations", []) or [])
            for name in (entry.get("unchecked") or [])
        }),
        refused_lookups=_research.refused_lookups(),
        normalised_verdicts=_verdicts.normalisations(),
        normalised_by_kind=_verdicts.normalisations_by_kind(),
        tokens_by_tier={k: dict(v) for k, v
                        in runner.client.tokens_by_function.items()},
        rejections_by_tier=dict(runner.client.rejections_by_function),
        rejections_by_provider=dict(runner.client.rejections_by_provider),
        provider_failures=list(getattr(client, "provider_failures", []) or []),
        reasoning_tokens_by_tier=dict(getattr(client, "reasoning_tokens_by_function", {}) or {}),
        no_reasoning_by_provider=dict(getattr(client, "no_reasoning_by_provider", {}) or {}),
        lost_to_empty=list(getattr(client, "lost_to_empty", []) or []),
        spend_guard_blind=list(getattr(client, "spend_guard_blind", []) or []),
        unreconciled_liability=float(
            getattr(client, "unreconciled_liability", 0.0) or 0.0),
        failed_after_dispatch=list(
            getattr(client, "failed_after_dispatch", []) or []),
        retries=runner.client.retry_reconciliation(),
        seconds_by_phase=_phase_seconds(state),
        # Ruling D37: the re-grounding block, read off the runner the
        # adapter counted on — never parsed from prose (non-negotiable 3).
        regrounding_rounds=int(getattr(runner, "regrounding_rounds", 0) or 0),
        assumptions_declared=list(getattr(runner, "assumptions_declared", []) or []),
        regrounding=dict(getattr(runner, "regrounding_block", None)
                         or _regrounding_block(runner, state) or {}),
        steps=_steps(state),
        feasibility_blockers=list(
            ((getattr(state, "outputs", None) or {}).get("feasibility") or {})
            .get("feasibility_blockers") or []),
        reason=getattr(state, "reason", None) or None,
        watchdog=(state.watchdog.as_dict()
                  if getattr(state, "watchdog", None) is not None else None),
        # Ruling D51 (7): the unendorsed candidate, read off the
        # state the executor recorded it on — never parsed from
        # the terminal's prose (non-negotiable 3).
        candidate=getattr(state, "candidate", None),
    )


@dataclass
class RepeatedRun:
    """The same scenario, several times.

    Models are stochastic: the same request produced a passing triage on one
    run and a failing one on the next. A single result is an anecdote, so the
    unit of measurement is a pass rate and the flaky assertions are named.

    For a plan-dependent scenario the criteria may differ across runs: the
    plan each run makes sets what is checked, so a rate over such runs is a
    rate over different checks (ruling of 2026-09-22, section 37, HANDOVER
    B16; stated here since the final audit of 2026-12-02).
    """

    scenario: Scenario
    runs: list[ScenarioRun]

    @property
    def skipped(self) -> bool:
        return all(r.skipped for r in self.runs)

    @property
    def passes(self) -> int:
        return sum(1 for r in self.runs if r.passed)

    @property
    def rate(self) -> float:
        applicable = [r for r in self.runs if not r.skipped]
        return self.passes / len(applicable) if applicable else 0.0

    @property
    def passed(self) -> bool:
        """Only a clean sweep counts. A flaky assertion is a finding, not a pass."""
        return not self.skipped and self.passes == len(self.runs)

    @property
    def flaky(self) -> dict[str, int]:
        """How often each assertion failed across the repetitions."""
        counts: dict[str, int] = {}
        for run in self.runs:
            for failure in run.failures:
                counts[failure.name] = counts.get(failure.name, 0) + 1
        return counts

    @property
    def calls(self) -> int:
        return sum(r.calls for r in self.runs)

    @property
    def cost(self) -> float:
        return sum(r.cost for r in self.runs)

    @property
    def seconds(self) -> float:
        return sum(r.seconds for r in self.runs)


@dataclass
class RepeatedReport:
    results: list[RepeatedRun]
    workflow: str
    repeat: int

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def applicable(self) -> int:
        return sum(1 for r in self.results if not r.skipped)

    @property
    def calls(self) -> int:
        return sum(r.calls for r in self.results)

    @property
    def cost(self) -> float:
        return sum(r.cost for r in self.results)

    @property
    def seconds(self) -> float:
        return sum(r.seconds for r in self.results)

    @property
    def cost_by_tier(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for result in self.results:
            for run in result.runs:
                for tier, amount in run.cost_by_tier.items():
                    totals[tier] = totals.get(tier, 0.0) + amount
        return totals

    def render(self) -> str:
        lines = [
            f"workflow: {self.workflow}   repetitions: {self.repeat}",
            f"{'scenario':<24}{'rate':>8}{'calls':>7}{'secs':>8}   flaky assertions",
            "-" * 92,
        ]
        for result in self.results:
            if result.skipped:
                lines.append(f"{result.scenario.id:<24}{'skip':>8}{'':>7}{'':>8}   "
                             f"{(result.runs[0].error or '')[:40]}")
                continue
            # Out of the runs that ran: a repetition skipped for want of budget
            # is not a failure, which is what the typed flag is for, and the
            # table counted it as one (final audit, 2026-12-02).
            ran = sum(1 for r in result.runs if not r.skipped)
            rate = f"{result.passes}/{ran}"
            flaky = ", ".join(
                f"{name} {count}/{ran}"
                for name, count in sorted(result.flaky.items(), key=lambda i: -i[1])
            )
            # The name of a failed assertion is rarely the finding; the detail
            # is. `figures_present` exists to say which figure is missing, and
            # showing only its name sends the reader back to re-run it.
            details = [f.detail for run in result.runs for f in run.failures
                       if f.detail]
            if details:
                flaky = f"{flaky} — {details[0]}"
            ended = _terminals(result.runs)
            lines.append(
                f"{result.scenario.id:<24}{rate:>8}{result.calls:>7}"
                f"{result.seconds:>8.1f}   ended {ended}"
                + (f"; {flaky}" if flaky else "")
            )
        lines.append("-" * 92)
        # R9 (ARCH-20261001-101): 'passed' is the scenario's assertions, and
        # it never stands alone. 098 printed "1/1 scenarios passed every
        # repetition" with all three runs blocked, its only assertion being
        # max_calls. The terminals are printed beside it.
        all_ran = [run for r in self.results if not r.skipped for run in r.runs]
        lines.append(
            f"{self.passed}/{self.applicable} scenarios passed their assertions "
            f"every repetition (runs ended {_terminals(all_ran)})"
            f"  ·  {self.calls} calls  ·  {self.seconds:.1f}s  ·  ${self.cost:.4f}"
        )
        lines.append(_tier_line(self.cost_by_tier))
        all_runs = [run for result in self.results for run in result.runs]
        refusal = _refusal_line(all_runs)
        if refusal:
            lines.append(refusal)
        provider_line = _provider_line(all_runs)
        if provider_line:
            lines.append(provider_line)
        return "\n".join(lines)


def _terminals(runs: list["ScenarioRun"]) -> str:
    """How the runs ended, by workflow status: 'blocked 3', 'completed 2,
    blocked 1'. Read off each run's typed status, never its prose."""
    counts: dict[str, int] = {}
    for run in runs:
        key = run.status or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in
                     sorted(counts.items(), key=lambda i: (-i[1], i[0]))) or "none"


async def run_suite(
    scenarios: list[Scenario],
    spec: WorkflowSpec,
    client_factory: Callable[[], OpenRouterClient],
    settings_lookup: dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_spend: float | None = None,
    budget: SweepBudget | None = None,
    results_log: "ResultsLog | None" = None,
) -> EvalReport:
    runs = []
    for scenario in scenarios:
        logger.info("eval: %s", scenario.id)
        run = await run_scenario(
            scenario, spec, client_factory, settings_lookup, timeout, max_spend,
            budget)
        runs.append(run)
        if results_log is not None:
            results_log.record(run, spec.name, repetition=1)
    return EvalReport(runs=runs, workflow=spec.name)


async def run_repeated(
    scenarios: list[Scenario],
    spec: WorkflowSpec,
    client_factory: Callable[[], OpenRouterClient],
    settings_lookup: dict[str, Any],
    repeat: int = 3,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_spend: float | None = None,
    budget: SweepBudget | None = None,
    results_log: "ResultsLog | None" = None,
) -> RepeatedReport:
    results = []
    for scenario in scenarios:
        runs = []
        for attempt in range(repeat):
            logger.info("eval: %s (%d/%d)", scenario.id, attempt + 1, repeat)
            run = await run_scenario(
                scenario, spec, client_factory, settings_lookup, timeout, max_spend,
                budget)
            runs.append(run)
            # Written before the next unit starts, so an interrupt anywhere
            # after this point keeps everything bought so far.
            if results_log is not None:
                results_log.record(run, spec.name, repetition=attempt + 1)
            if run.skipped:
                # Neither reason changes between repetitions: a workflow that
                # cannot satisfy a scenario still cannot, and a budget that is
                # exhausted stays exhausted.
                break
        results.append(RepeatedRun(scenario=scenario, runs=runs))
    return RepeatedReport(results=results, workflow=spec.name, repeat=repeat)
