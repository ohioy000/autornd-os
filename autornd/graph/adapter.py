"""Wires graph nodes to the phases that do the work.

The executor knows sequencing; this knows AutoRnD. It resolves which specialist
runs a node, calls the existing phase function, records cost, and hands the
typed verdict back. Keeping it separate is what lets the executor be tested
without a model and this be tested without a scheduler.

Verdicts are stored as objects rather than dicts, so a condition like
`plan.ready == true` reads the real attribute and a typo fails loudly.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any, Callable

from autornd.config import settings
from autornd.engine import phases
from autornd.graph.checks import (
    Result, _normalize_question, get_check, registry, text_disagreements)
from autornd.graph.executor import ExecutionState, resolve_args
from autornd.graph.spec import (
    FANOUT_ASSIGNED,
    FANOUT_BUILDERS,
    FANOUT_PEERS,
    FANOUT_REVIEWERS,
    LEAD,
    Node,
    NodeKind,
)
from autornd.knowledge.context import (
    build_phase_context,
    criteria_demand_verification,
)
from autornd.models.verdicts import Domain, role_key
from autornd.profiles import get_profile
from autornd.routing.openrouter import ModelResponse, OpenRouterClient
from autornd.routing.switches import (
    NO, YES, Switchboard, release_switchboard, use_switchboard)
from autornd.specialists.base import Specialist
from autornd.specialists.registry import get_specialists

logger = logging.getLogger(__name__)


def _switch_skip(names: list[str], reason: str) -> dict[str, Any]:
    """What a switch node stores when it asked nothing: no record, and
    every route `default`, so anything reading it acts as it did before."""
    return {"skipped": True, "reason": reason, "records": [],
            "route": {name: "default" for name in names},
            "cleared": [], "not_answering": []}

__all__ = ["PhaseRunner", "UnknownPromptError"]


class UnknownPromptError(KeyError):
    """A node names a prompt with no phase behind it."""


def _unnumbered_entries(verdict: Any) -> int:
    """How many answered or blocked_on entries name no ask by number.

    Owner's ruling of 2026-12-06: under strict ask numbers an entry names its
    ask by number in its own typed field. A quote is still read by the gate,
    but this counts only what the prompt asked for, a number.
    """
    count = 0
    for field in ("answered", "blocked_on"):
        entries = (verdict.get(field) if isinstance(verdict, dict)
                   else getattr(verdict, field, None)) or []
        for entry in entries:
            ask = (entry.get("ask") if isinstance(entry, dict)
                   else getattr(entry, "ask", None))
            if not (isinstance(ask, int) and not isinstance(ask, bool)):
                count += 1
    return count


def _request_item(runner: Any, state: ExecutionState) -> list[tuple[str, Any]]:
    return [("request", {"request": state.request})]


def _disagreement_items(runner: Any, state: ExecutionState
                        ) -> list[tuple[str, Any]]:
    recompute = state.outputs.get("recompute")
    samples = (recompute.get("samples") if isinstance(recompute, dict)
               else getattr(recompute, "samples", None)) or []
    return [(f"ask {d['ask']}",
             {"request": state.request, "answer_value": d["answer"],
              "sample_value": d["majority"]})
            for d in text_disagreements(state.outputs.get("recompute_vote"),
                                        samples)]


def _quote_items(runner: Any, state: ExecutionState) -> list[tuple[str, Any]]:
    return [(str(quote.get("url", "")),
             {"question": quote.get("question_text")
              or finding.get("question", ""),
              "passage": quote.get("text", "")})
            for record in runner._sources_seen
            for finding in record.get("findings") or []
            for quote in finding.get("quotes") or []
            if quote.get("status") == "found"]


# What a switch node's switch is asked about, by its declared `each`. A new
# kind of evidence is a new entry here, not a new branch.
_SWITCH_ITEMS: dict[str, Callable[..., list[tuple[str, Any]]]] = {
    "request": _request_item, "quotes": _quote_items,
    "disagreements": _disagreement_items,
}


class PhaseRunner:
    """Runs graph nodes against the real engine.

    `on_phase` is called with (node_id, verdict, responses, iteration) after
    each ai node, which is where persistence and cost accounting hang.
    """

    def __init__(
        self,
        client: OpenRouterClient,
        on_phase: Callable[..., Any] | None = None,
        executor: Any | None = None,
        earlier_attempts: str = "",
    ) -> None:
        self.client = client
        # Owner's ruling, 2026-12-04: the earlier attempts at this exact request,
        # as JSON, when the caller asked to build on them (engine/run_memory.py).
        self.earlier_attempts = earlier_attempts
        # The run's decision switches: asked through this client, their
        # records kept here until a phase record takes them.
        self.switchboard = Switchboard(client)
        # Set by the executor so conditional tier routing can be evaluated.
        self.executor = executor
        self.on_phase = on_phase
        self.context: str = ""
        # Every failed attempt, for the escalation autopsy to read.
        self.failure_log: list[dict[str, Any]] = []
        self.resolution_directive: str | None = None
        # Every build-loop iteration, failed or not, for the results log to
        # keep. `failure_log` records only reds and is cleared at escalation,
        # and `state.outputs` is last-write-wins — so a three-iteration run left
        # exactly one implement verdict behind and the question "did the
        # implementation actually change between attempts?" was unanswerable
        # from a finished run. This is the history, retained.
        self.iterations: list[dict[str, Any]] = []
        # The ids of the nodes whose prompt is "implement", seen as they
        # run — the partial-iteration record (the ruling of 2026-10-15)
        # finds an iteration's implement verdict by them when the run ends
        # inside the loop body, before its judges ran.
        self._implement_nodes: set[str] = set()
        self._spend_at_last_iteration = 0.0
        # The mathematics loop's rounds (answer and the problems its review
        # named), for the progress check to compare (owner's ruling, 2026-12-07).
        self._review_rounds: list[dict[str, Any]] = []
        # Blocking gaps the risk gate declined to look up, kept so the
        # verifiability override can look them up if the plan demands it
        # (Blueprint 016 B1). A declined lookup is deferred, not discarded.
        self.deferred_gaps: list[str] = []
        self.verification_lookup_done = False
        # Ruling D37 (owner-supplied, recorded by the advisor, 2026-09-30,
        # superseding the D34 text this file carried at 2a45d61): the asked
        # history is what round one looked up (expansion queries, recorded
        # by the context builder). The novelty check compares round two
        # against it; the paid node appends the novel blockers it sends.
        # regrounding_rounds is 0 or 1 — once is ruled, not configured.
        self.grounding_questions: list[str] = []
        # Every lookup's source records, as written to the phase channel,
        # kept so the decision notes can read the quotes that were found.
        self._sources_seen: list[dict[str, Any]] = []
        self.regrounding_rounds: int = 0
        # Ruling D37, HONEST RECORD: what the first plan pass could not
        # answer, what of it was novel, and what a proceeding plan assumed
        # with its basis. The unit record reads these back; zeros when the
        # edge did not fire.
        self.regrounding_first_pass_blockers: list[str] = []
        self.regrounding_novel: list[str] = []
        self.assumptions_declared: list[dict[str, str]] = []

    @property
    def total_cost(self) -> float:
        """What this run has spent, read from the client rather than tallied here.

        It used to accumulate in `_record`, which only sees nodes that go
        through `run_ai` — so research lookups, context expansion and reranking
        never counted. Reading the client's own total means a call cannot be
        made without being priced.
        """
        return self.client.spend

    @property
    def total_calls(self) -> int:
        return self.client.calls

    # ── casts off the shared state ────────────────────────────────────────

    def _triage(self, state: ExecutionState):
        verdict = state.outputs.get("triage")
        if verdict is None:
            raise UnknownPromptError(
                "triage has not run; nodes that need domains or specialists "
                "must depend on it"
            )
        return verdict

    def _specialists(self, state: ExecutionState) -> list[Specialist]:
        return get_specialists(self._triage(state).specialists)

    def _primary_domain(self, state: ExecutionState) -> Domain | None:
        domains = self._triage(state).domains
        return domains[0] if domains else None

    def _builders(self, state: ExecutionState) -> list[Specialist]:
        """Who produces the implementation.

        The role that checks the work does not build it or review the build —
        that would be marking its own homework. If triage assigned nobody else,
        it builds after all rather than leaving the roster empty.
        """
        assigned = self._triage(state).specialists
        checker = get_profile().role_that_checks_work()
        builders = [s for s in assigned if role_key(s) != checker]
        if not (builders or assigned):
            # Triage assigned nobody: the domain's lead builds, as it reviews
            # when nobody is assigned (review_composition). An empty roster
            # raised IndexError at the implement node after triage, the asks
            # and the lookup were paid (final audit, 2026-12-02).
            return get_specialists([phases.lead_for_domain(self._primary_domain(state))])
        return get_specialists(builders or assigned)

    def _resolve_who(self, node: Node, state: ExecutionState) -> list[Specialist]:
        """Which specialists run this node."""
        who = node.specialist

        if who in (None, FANOUT_ASSIGNED):
            return self._specialists(state)
        if who == FANOUT_BUILDERS:
            return self._builders(state)
        if who == LEAD:
            lead, _ = phases.select_lead(self._builders(state), self._primary_domain(state))
            return [lead]
        if who == FANOUT_PEERS:
            _, peers = phases.select_lead(self._builders(state), self._primary_domain(state))
            return peers
        if who == FANOUT_REVIEWERS:
            from autornd.engine.review_composition import get_review_team

            triage = self._triage(state)
            return get_specialists(get_review_team(
                triage.risk, triage.domains, triage.specialists))
        # A workflow may name any role, including one a profile declares —
        # SpecialistRole(who) raised for everything outside the shipped enum.
        return get_specialists([who])

    def makes_call(self, node: Node, state: ExecutionState) -> bool:
        """Whether running this AI node will make a model call.

        Read by the watchdog's pre-start rule (A1, ARCH-20260930-100), which
        judges only nodes that call. domain_review is the one phase that can
        make none: run_domain_review returns at once when its roster is empty,
        which a two-specialist triage produces (098 run 1). Every other phase
        calls at least once.
        """
        if node.prompt == "domain_review":
            return bool(self._resolve_who(node, state))
        return True

    def _max_tokens(self, node: Node) -> int | None:
        """A node's output ceiling. An int is literal; a string names a setting."""
        raw = node.max_tokens
        if raw is None or isinstance(raw, int):
            return raw
        return getattr(settings, str(raw), None)

    def _record(
        self, node: Node, verdict: Any, responses: list[ModelResponse], state: ExecutionState
    ) -> None:
        # Cost is accounted by the client as each request is made; nothing to
        # tally here.
        if self.on_phase:
            self.on_phase(node.id, verdict, responses, state.iteration)

    def _log_failure(self, entry: dict[str, Any]) -> None:
        """One failure-log entry per iteration (Ruling D46 (4)).

        A blocking review, a blocked criterion and a red fold are one failed
        attempt, not three: a later write in the same iteration folds its
        cause into the entry the iteration already has, so the next attempt
        reads one account of why it is going round again.
        """
        if (self.failure_log
                and self.failure_log[-1].get("iteration")
                == entry.get("iteration")):
            current = self.failure_log[-1]
            causes = [c for c in (current.get("red_cause"),
                                  entry.get("red_cause")) if c]
            current["red_cause"] = "; ".join(causes)
            for key in ("evidence", "blocked_on", "review_findings",
                        "notes", "review_notes"):
                extra = entry.get(key) or []
                if extra:
                    current[key] = list(current.get(key) or []) + list(extra)
            return
        self.failure_log.append(entry)

    # ── node kinds ────────────────────────────────────────────────────────

    async def run_ai(self, node: Node, state: ExecutionState) -> Any:
        handler = getattr(self, f"_phase_{node.prompt}", None)
        if handler is None:
            raise UnknownPromptError(
                f"node '{node.id}' names prompt '{node.prompt}', which has no "
                f"phase behind it. Known: "
                f"{sorted(n[7:] for n in dir(self) if n.startswith('_phase_'))}"
            )
        if node.prompt == "implement":
            self._implement_nodes.add(node.id)
        # The serving plan of 2026-12-08: every call this node makes is put
        # against it in the call record (routing/openrouter.py, call_phase).
        from autornd.routing.openrouter import call_phase
        phase = call_phase.set(node.id)
        try:
            verdict, responses = await handler(node, state)
        finally:
            call_phase.reset(phase)
        self._record(node, verdict, responses, state)
        return verdict

    async def run_check(self, node: Node, state: ExecutionState) -> Result:
        # As run_ai: the context node's research, search, ranker and reader calls,
        # and every other check's, are put against the node in the call record.
        from autornd.routing.openrouter import call_phase
        phase = call_phase.set(node.id)
        try:
            return await self._run_check(node, state)
        finally:
            call_phase.reset(phase)

    async def _run_check(self, node: Node, state: ExecutionState) -> Result:
        if node.check == "build_context":
            return await self._build_context(state, node)
        if node.check == "verify_grounding":
            return await self._verify_grounding(state)
        if node.check == "reground_context_lookup":
            return await self._reground_lookup(state)
        if node.check == "blocked_on_unmet":
            return self._blocked_on_unmet(node, state)
        if node.check == "recompute_vote":
            return await self._recompute_vote_check(node, state)
        if node.check == "answer_claims_hold":
            return self._answer_claims_hold(state)
        if node.check not in registry:
            raise KeyError(
                f"node '{node.id}' names unknown check '{node.check}'; "
                f"registered: {sorted(registry)}"
            )
        return get_check(node.check)(**resolve_args(node, state))

    async def _build_context(self, state: ExecutionState, node: Node) -> Result:
        """Assemble grounding once, for every phase that follows.

        Grounding is the cheapest quality lever there is — deterministic docs
        cost nothing — so it gets its own node rather than being a side effect
        of whichever phase happened to need it first.
        """
        triage = self._triage(state)
        # Risk reaches the grounding decision. It is settled by triage before
        # this runs, and it was not being passed — so a low-risk copy change
        # bought the same paid lookups as a reactor monitoring spec.
        deferred: list[str] = []
        asked: list[str] = []
        lookup: dict = {}
        # Owner's ruling of 2026-11-21 (option C): a context node that opts in with args:
        # {none_stated: true} gives the lookup the run's anchored asks, so the lookup searches the pages
        # it read in full for the words each ask would be answered with and the grounding carries a
        # proof of absence for each page that has none. A node that does not opt in gives it none: no
        # extra call, no proof line, a grounding that reads as it always did. full-team's file is
        # pinned as the graph arm E ran (D55 (2)), so it has no such arg and is unchanged.
        asks = self._anchored_asks(state) if node.args.get("none_stated") else None
        # Owner's ruling of 2026-12-07: a context node with escape_formulas: true
        # tells its page readers to escape the backslashes of the formulas they
        # copy (knowledge/research.py, READER_ESCAPE_RULE); reset after, so no
        # other node's lookup is told.
        from autornd.knowledge.research import escape_formulas, readers_on
        escaping = escape_formulas.set(bool(node.args.get("escape_formulas")))
        # Owner's ruling of 2026-12-08 (the serving plan): a context node with
        # readers: false makes no page-reader call in its lookup
        # (knowledge/research.py, readers_on); set back after, as above.
        reading = readers_on.set(bool(node.args.get("readers", True)))
        # The owner, 2026-12-10: a context node with ranker: false makes no
        # ranking call in its lookup (knowledge/context.py, ranker_on); set back
        # after, as above.
        from autornd.knowledge.context import ranker_on
        ranking = ranker_on.set(bool(node.args.get("ranker", True)))
        try:
            async with self._switching("grounding", state):
                self.context = await build_phase_context(
                    state.request, triage.domains, triage.specialists,
                    client=self.client, risk=triage.risk,
                    deferred_gaps=deferred, asked_questions=asked,
                    grounding_lookup=lookup,
                    asks=asks,
                )
        finally:
            ranker_on.reset(ranking)
            readers_on.reset(reading)
            escape_formulas.reset(escaping)
        self.deferred_gaps = deferred
        self._record_sources("grounding", lookup.get("sources") or [], state)
        # HISTORY IS WHAT WAS ASKED (Ruling D37): the novelty check compares
        # round two against the questions round one looked up — the expansion
        # queries above — not against deferred_gaps, which were declined and
        # never asked. The loop resolves asked/rounds off the context node's
        # own output, and the lookup below mutates that output in place, so
        # pass two reads the history pass one plus the lookup left behind.
        self.grounding_questions = list(asked)
        return Result(
            True,
            f"{len(self.context)} characters of context assembled",
            chars=len(self.context),
            grounded=bool(self.context),
            asked=list(asked),
            rounds=0,
            # R6 (ARCH-20261001-101): the paid lookup's own questions and
            # what came back. `asked` above is the retrieval queries, which
            # 098's record could be mistaken for. None when no lookup ran.
            lookup=lookup or None,
            # The numbers of the asks the grounding holds a proof of absence for; the implement
            # prompt names them and the blocked-on check reads them. Always present, empty when none.
            proven=sorted({int(p["ask"]) for p in (lookup.get("proofs") or [])}),
        )

    def _proven_asks(self, state: ExecutionState) -> list[int]:
        """The asks the grounding holds a proof of absence for (option C), as the context node
        recorded them; none when no lookup ran or none was proven."""
        context = state.outputs.get("context")
        proven = context.get("proven") if isinstance(context, dict) else None
        return [n for n in (proven or []) if isinstance(n, int) and not isinstance(n, bool)]

    async def _verify_grounding(self, state: ExecutionState) -> Result:
        """One bundled lookup when an ask demands a citation.

        B13's override (Blueprint 016 B1). The risk gate zeroes lookups at low
        risk, and the measured failure is what happened next: the plan wrote a
        criterion demanding a citable source, and the implementer — denied any
        means of verifying anything — fabricated sources for six iterations
        rather than refusing. The demand is detected for free, deterministically,
        over the criteria text; the lookup itself is the standard bundled one at
        the medium-risk budget, under MAX_LOOKUPS=1, whatever the triage risk.
        REJECTED alternatives, recorded per the blueprint: a blanket low-risk
        lookup budget (spends where nobody asked) and forbidding verifiability
        criteria at low risk (hides the need; the claims get written either
        way — §6.3's exact danger).

        Runs once, after the plan exists — the asks that trigger it do not
        exist when the context phase assembles grounding, which is why this is
        its own node rather than a branch of build_context.
        """
        # Ruling D51 (4), (5): the demand is read off the
        # anchored asks — the run's only yardstick — not off
        # the plan's criteria, which the plan no longer
        # writes. A workflow with no asks node still has the
        # request as its one ask, the same fallback the
        # anchoring check applies when nothing anchors.
        anchored = state.outputs.get("asks_anchored")
        if isinstance(anchored, dict):
            criteria = list(anchored.get("quotes") or [])
        else:
            criteria = [state.request]
        demanded = criteria_demand_verification(criteria)
        looked_up = 0
        if demanded and self.deferred_gaps and not self.verification_lookup_done:
            from autornd.knowledge.research import (
                render_findings, research_gaps, source_records)

            async with self._switching("verification", state):
                findings = await research_gaps(
                    self.client, state.request, list(self.deferred_gaps),
                    max_tokens=settings.search_max_tokens,
                )
            looked_up = len(findings)
            self._record_sources("verification",
                                 source_records(findings), state)
            if findings:
                self.context = (self.context + "\n\n"
                                + render_findings(findings)).strip()
        self.verification_lookup_done = True
        if not demanded:
            return Result(True, "no citation demand detected — no lookup",
                          demanded=False, looked_up=0)
        # The detail names all three facts separately, because two of them used
        # to collapse. "criteria demand verifiability" was written on every path,
        # including the one where there was nothing to look up and nothing was
        # looked up — which reads at a glance as though something had been
        # verified. It misled the executor's own reading of its own traces
        # (ARCH-20260920-004): four zero-lookup runs were reported as an override
        # that fired and found nothing, when the override had correctly declined
        # to spend. Detection, gaps and lookup are now three separate clauses,
        # and "verif-" never appears on a path that looked nothing up.
        gaps = len(self.deferred_gaps)
        if looked_up or gaps:
            spent = f"lookup performed: {looked_up} finding(s)"
        else:
            spent = "nothing to look up, no lookup performed"
        return Result(
            True,
            f"citation demand detected; {gaps} deferred gap(s) — {spent}",
            demanded=True, looked_up=looked_up,
            deferred_gaps=gaps,
        )

    def _blocked_on_unmet(self, node: Node, state: ExecutionState) -> Result:
        """The honest-refusal gate's check, plus its failure-log write.

        B3's invariant is that escalation's verdict carries blocked_on in the
        failure log it reads — but the block fires right after implement,
        BEFORE validate, and validate was the only phase that wrote failure-log
        entries. Routed cold, the autopsy would read a log with nothing in it
        about the block and would diagnose from silence. So the adapter writes
        the entry here, on the real path only; the check itself stays a pure
        registry function the executor and the tests drive directly.
        """
        args = resolve_args(node, state)
        # Owner's ruling of 2026-11-21 (option C): the answer's "none stated" claims and the asks the
        # grounding proves absent. Read here, not declared in the workflow, so a workflow whose
        # context node never opts in (and so never has a proof) is checked exactly as before.
        implement = state.outputs.get("implement")
        claims = (implement.get("not_stated") if isinstance(implement, dict)
                  else getattr(implement, "not_stated", None))
        args["not_stated"] = list(claims or [])
        args["proven"] = self._proven_asks(state)
        # Owner's ruling of 2026-12-05 (three outcomes): the answer's answered and proved, read
        # here as not_stated is. Only an implement node with outcomes: true is asked for them, so
        # every other workflow's verdict carries both empty and is checked exactly as before.
        for field in ("answered", "proved"):
            value = (implement.get(field) if isinstance(implement, dict)
                     else getattr(implement, field, None))
            args[field] = list(value or [])
        result = get_check("blocked_on_unmet")(**args)
        if not result.passed:
            summary = getattr(implement, "summary", None)
            if summary is None and isinstance(implement, dict):
                summary = implement.get("summary", "")
            self._log_failure({
                "iteration": state.iteration,
                "implement_summary": str(summary or ""),
                "red_cause": (
                    # Ruling D51 (5): the block names an ask,
                    # not a plan criterion — the plan is
                    # reasoning, not a yardstick.
                    "implementation blocked on an ask it cannot satisfy"),
                "evidence": [f"blocked: {b}" for b in result.data["blocked"]],
                "blocked_on": list(result.data["blocked"]),
            })
        return result

    def _answer_claims_hold(self, state: ExecutionState) -> Result:
        """Owner's ruling of 2026-12-05: does the recompute vote disagree on an ask the answer claims?

        Read here rather than through declared args because the switch node that may clear a flag
        as wording only is advisory and may have left no output; its absence clears nothing.
        """
        switches = state.outputs.get("answer_switches")
        cleared = (switches.get("cleared") if isinstance(switches, dict)
                   else getattr(switches, "cleared", None)) or []
        blocked = state.outputs.get("blocked_check")
        open_asks = ((blocked.data.get("open") if isinstance(blocked, Result)
                      else (blocked or {}).get("open")) or [])
        return get_check("answer_claims_hold")(
            vote=state.outputs.get("recompute_vote"), open=list(open_asks),
            cleared=list(cleared))

    @contextlib.asynccontextmanager
    async def _switching(self, where: str, state: ExecutionState):
        """Make this run's switchboard the one the knowledge layer asks,
        and write what it was asked through the phase channel afterwards.

        Written as the sources are: one record, `switches`, naming where in
        the run the questions were put. Nothing is written when none was.
        """
        token = use_switchboard(self.switchboard)
        try:
            yield
        finally:
            release_switchboard(token)
            records = self.switchboard.drain()
            responses = self.switchboard.drain_responses()
            if records and self.on_phase:
                # One record, so one response: a row is written per
                # response, and three requests once wrote the same records
                # three times (live pilot, 2026-11-13). The response carries
                # the requests' summed tokens and cost.
                self.on_phase(
                    "switches", {"where": where, "records": records},
                    [ModelResponse(
                        content="",
                        model=next((r.model for r in responses), ""),
                        prompt_tokens=sum(r.prompt_tokens for r in responses),
                        completion_tokens=sum(
                            r.completion_tokens for r in responses),
                        cost=sum(r.cost for r in responses))],
                    state.iteration)

    def _record_sources(self, lookup: str, records: list[dict],
                        state: ExecutionState) -> None:
        """What a lookup read, written through the phase channel.

        A check's output is not otherwise persisted, so the pages a lookup
        quoted, and what the quote check found in each, never reached the
        delivery (audit of 2026-11-11). Written as the recompute vote is: a
        record on a zero-cost response, which nothing routes on. Nothing is
        written when no lookup returned a finding.
        """
        if records:
            self._sources_seen.append({"lookup": lookup, "findings": records})
        if not records or not self.on_phase:
            return
        self.on_phase(
            "sources", {"lookup": lookup, "findings": records},
            [ModelResponse(content="", model="",
                           prompt_tokens=0, completion_tokens=0,
                           cost=0.0)],
            state.iteration)

    async def _recompute_vote_check(
            self, node: Node, state: ExecutionState) -> Result:
        """The recompute vote (Ruling D53), persisted for the delivery.

        The vote is a registered check like any other — free,
        deterministic, reading typed fields — with one addition. The
        API's delivery returns the run's persisted phases, and a
        check's output is not otherwise persisted (only AI nodes
        write phase rows), so the vote's own output is written
        through the phase channel here, on a zero-cost response, so
        the flag the vote found is what the delivery carries. Nothing
        routes on it (D53 §2 (5)): the write is a record, not a gate.
        """
        result = get_check(node.check)(**resolve_args(node, state))
        if self.on_phase:
            self.on_phase(
                node.id, dict(result.data),
                [ModelResponse(content="", model="",
                               prompt_tokens=0, completion_tokens=0,
                               cost=0.0)],
                state.iteration)
        return result

    # ── phases ────────────────────────────────────────────────────────────

    async def _phase_triage(self, node: Node, state: ExecutionState):
        verdict, response = await phases.run_triage(self.client, state.request)
        self._ask_for_a_premium_limit(verdict)
        return verdict, [response]

    def _ask_for_a_premium_limit(self, verdict) -> None:
        """Stop here when triage assigned a premium role and the caller set no limit.

        Owner's ruling, 2026-12-03: the caller is asked for a premium limit right
        after triage, before the lookup and the answer are paid for; the client
        refuses a premium call with no limit as well, so no path spends past it.
        """
        self.ask_for_premium_limit(list(verdict.specialists or []))

    def ask_for_premium_limit(self, roles: list[object]) -> None:
        """The premium-limit rule above, for any roles a run will staff.

        Owner's ruling of 2026-12-05: a domain's workflow can name its lead
        outright (workflows/exhaustive_deep.yaml names applied_mathematician), so
        the hand-over after triage asks the same question of the roles the
        new workflow pins, or a premium lead triage did not name would run
        without the limit's wide reading.
        """
        from autornd.routing.openrouter import PremiumLimitNeeded
        from autornd.specialists.registry import get_specialist

        if not any(get_specialist(role).router_function == "premium"
                   for role in roles):
            return
        needs = getattr(self.client, "needs_premium_limit", None)
        if callable(needs) and needs():
            model = self.client.get_model("premium")
            raise PremiumLimitNeeded(model, self.client._estimate_cost(model, 0, 1))
        if getattr(self.client, "premium_limit", None) is not None:
            # A premium run with a limit reads wide, paid from the limit's context
            # share (owner's rulings, 2026-12-03), for this run's own task only
            # (knowledge/research.py).
            from autornd.knowledge.research import reading_chars
            chars = getattr(self.client, "premium_reading_chars", None)
            if callable(chars):
                reading_chars.set(chars(self.client.get_model("premium")))

    async def _phase_asks(self, node: Node, state: ExecutionState):
        """The asks node (Ruling D51 (1)): what the request
        asks, quoted verbatim, each with its kind. A model on
        the triage tier proposes; the free check
        `asks_anchored` — the node downstream — keeps only
        what occurs in the request."""
        verdict, response = await phases.run_asks(
            self.client, state.request,
            max_tokens=self._max_tokens(node),
            menu_kinds=bool(node.args.get("menu_kinds", False)))
        return verdict, [response]

    def _anchored_asks(self, state: ExecutionState) -> list[Any] | None:
        """The anchored asks every judge judges against (Ruling
        D51 (1), (2)) — the check's dicts, numbered, exactly
        as the prompts render them.

        Absent before the asks node has run, and absent in a
        variant workflow with no asks node, which leaves the
        phases on their default: no asks rendered. The check's
        own fallback (the whole request as the one ask) is
        what makes a run whose proposals anchored nothing still
        have a yardstick; a workflow with no node has made its
        own shape, and nothing here supplies one it did not
        declare.
        """
        anchored = state.outputs.get("asks_anchored")
        if isinstance(anchored, dict):
            return list(anchored.get("anchored") or [])
        return None

    def _tier(self, node: Node, state: ExecutionState) -> str | None:
        if self.executor is not None:
            return self.executor.resolve_tier(node, state)
        return node.tier

    async def _phase_plan(self, node: Node, state: ExecutionState):
        verdict, response = await phases.run_plan(
            self.client, state.request, self._triage(state), self._specialists(state),
            tier=self._tier(node, state), context=self.context,
            max_tokens=self._max_tokens(node),
            # Ruling D51 (4): the plan is reasoning against the
            # asks, which it reads but no longer writes.
            asks=self._anchored_asks(state),
        )
        blockers = [str(b) for b in (getattr(verdict, "blockers", None) or [])]
        # The first plan pass names what it cannot answer; the record keeps
        # it even after the second pass overwrites `plan` in state.
        if state.iteration <= 1 and not self.regrounding_first_pass_blockers:
            self.regrounding_first_pass_blockers = list(blockers)
        # Ruling D37 (f): a plan that proceeds (ready) while still naming
        # blockers proceeds on assumptions, each recorded with its basis —
        # whether it was asked, and what the lookup returned. Only blockers
        # named by a proceeding plan; a not-ready plan's blockers are
        # answered by the loop or by plan_ready, never by assumption.
        if getattr(verdict, "ready", False) and blockers:
            asked_set = {_normalize_question(q) for q in self.grounding_questions if q}
            lookup = state.outputs.get("reground_lookup") or {}
            found = lookup.get("found", 0) if isinstance(lookup, dict) else 0
            for b in blockers:
                self.assumptions_declared.append({
                    "blocker": b,
                    "basis": (f"asked: {str(_normalize_question(b) in asked_set).lower()}; "
                              f"lookup returned {found} finding(s) this round"),
                })
        return verdict, [response]

    async def _phase_plan_second_pass(self, node: Node, state: ExecutionState):
        # Dead under the D37 loop (the loop re-runs plan on its own id; no
        # second node id exists). Kept so the phase map has no hole if a
        # variant workflow still names the prompt — it is not referenced by
        # the shipped file.
        verdict, response = await self._phase_plan(node, state)
        state.outputs["plan"] = verdict
        return verdict, [response]

    async def _phase_feasibility_second_pass(self, node: Node, state: ExecutionState):
        # Same: dead under the loop, kept for variant workflows only.
        responses, considerations = await phases.run_plan_feasibility(
            self.client, state.request, self._triage(state),
            state.outputs.get("plan_second_pass"),
            self._specialists(state), self.context,
        )
        plan2 = state.outputs.get("plan_second_pass")
        return {"reviewed": len(responses),
                "feasibility_blockers": list(considerations),
                "blockers": list(getattr(plan2, "blockers", None) or [])}, responses

    async def _reground_lookup(self, state: ExecutionState) -> Result:
        """The paid node: look up the novel blockers, fold in findings.

        Ruling D37 (owner-supplied, recorded by the advisor, 2026-09-30):
        fires once, after the novelty check passed — so every blocker in
        `fresh` is novel by construction. Sends only those, in one bundled
        request at the standard budget, under the existing risk policy (at
        low risk no search call is made — assert that, don't work around
        it). Findings append to the context the second plan pass reads;
        asked questions append to `grounding_questions` for the record.
        Rounds run count up to exactly 1; there is no path that calls this
        twice.
        """
        from autornd.knowledge.research import (
            render_findings, research_gaps, source_records)
        from autornd.knowledge.context import worth_a_lookup

        fresh = state.outputs.get("reground_context") or {}
        novel = [b for b in list(fresh.get("fresh") or []) if b and str(b).strip()]
        triage = state.outputs.get("triage")
        risk = getattr(triage, "risk", None) if triage is not None else None
        findings = []
        if novel and worth_a_lookup(risk):
            async with self._switching("regrounding", state):
                findings = await research_gaps(
                    self.client, state.request, novel,
                    max_tokens=settings.search_max_tokens,
                )
            self._record_sources("regrounding", source_records(findings), state)
            if findings:
                self.context = (self.context + "\n\n"
                                + render_findings(findings)).strip()
        self.grounding_questions = list(self.grounding_questions) + list(novel)
        self.regrounding_rounds = 1
        self.regrounding_novel = list(novel)
        # The check's `rounds` arg resolves off the context node's output,
        # so the lookup mutates it in place: pass two's check sees the round
        # this pass ran and returns False — once is ruled. Same for `asked`.
        # KNOWN LIMITATION (093 note 2 item 5, fix belongs to 097): the
        # persisted context record therefore shows the lookup's questions
        # and rounds=1 — a later write visibly rewrites an earlier phase's
        # record. Same pre-existing shape as domain_review flipping
        # implement.green in place.
        ctx = state.outputs.get("context")
        if isinstance(ctx, dict):
            ctx["asked"] = list(ctx.get("asked") or []) + list(novel)
            ctx["rounds"] = 1
        return Result(
            True,
            f"re-grounding round 1: {len(findings)} finding(s) "
            f"for {len(novel)} novel blocker(s)",
            rounds=1, asked=len(novel), found=len(findings),
        )

    async def _phase_feasibility(self, node: Node, state: ExecutionState):
        plan = state.outputs["plan"]
        responses, considerations = await phases.run_plan_feasibility(
            self.client, state.request, self._triage(state), plan,
            self._specialists(state), self.context,
        )
        # Ruling D46 (2): feasibility runs after the plan gate and cannot stop
        # a run, so its concerns are its OWN output now — never plan blockers,
        # where they were misrecorded as the architect's and handed to the
        # implementer as requirements. The key keeps R7's record shape
        # (the run record reads feasibility_blockers); the channel's meaning
        # is the prompt heading, which calls them considerations.
        return {"reviewed": len(responses),
                "feasibility_blockers": list(considerations),
                "blockers": list(plan.blockers)}, responses

    async def _phase_implement(self, node: Node, state: ExecutionState):
        lead = self._resolve_who(node, state)
        last = self.failure_log[-1] if self.failure_log else {}
        # Ruling D57 (1): a revision receives the anchored dissents and
        # nothing else, as D51 (3) rules. Two channels used to carry notes
        # in as demands. D21's read of `coverage.missed` sent coverage's
        # misses under "satisfy each one" on every iteration after the
        # first, though coverage has been a note since R1 (2026-10-15).
        # D24's rework_extra sent every review finding, notes included, a
        # second time and as an object's repr. Both are gone. What failed
        # arrives through the failure log, whose writers keep the notes
        # under their own keys (`notes`, `review_notes`) for the autopsy
        # and the record, and the escalation's directive addresses only
        # the dissents it upheld (D51 (6)).
        # Ruling D33: hand implement its own prior artifact so it revises rather
        # than regenerates. state.outputs["implement"] holds the previous
        # iteration's verdict until this phase overwrites it (executor writes the
        # node's output only after the phase returns), so it is present on every
        # iteration after the first and absent on the first — which is exactly
        # the produce-then-revise gate the ruling requires.
        # Ruling D46 (2): the domain specialists' concerns reach implement as
        # considerations a reviewer raised — feasibility's own output, never
        # plan blockers and never requirements.
        feasibility = state.outputs.get("feasibility") or {}
        considerations: list[str] = []
        if isinstance(feasibility, dict):
            raw = (feasibility.get("feasibility_blockers")
                   or feasibility.get("considerations") or [])
            considerations = [str(c) for c in raw]
        prior = state.outputs.get("implement")
        prior_summary = getattr(prior, "summary", None)
        if prior_summary is None and isinstance(prior, dict):
            prior_summary = prior.get("summary")
        # Ruling D51 (8): verify-first has no plan node, so no plan
        # exists — the argument is optional and the prompt omits its
        # 'Plan:' section, naming the request as the task instead.
        # A workflow WITH a plan still reads it off the state.
        plan = state.outputs.get("plan")

        async def write_answer():
            return await phases.run_implement(
                self.client, state.request, plan, lead,
                iteration=state.iteration or 1,
                prior_summary=prior_summary,
                red_cause=last.get("red_cause"),
                # Every criterion validate judged, and whatever review blocked
                # on — both recorded in the failure log already, neither
                # previously read back. §15.1 measured the loop rediscovering
                # one criterion at a time while the rest sat in the log unread.
                evidence=last.get("evidence"),
                review_findings=last.get("review_findings"),
                resolution_directive=self.resolution_directive,
                context=self.context,
                primary_domain=None,      # the lead is already resolved
                considerations=considerations,
                max_tokens=self._max_tokens(node),
                # Ruling D51 (2): the answer is judged against the
                # asks, and the implementer reads them too.
                asks=self._anchored_asks(state),
                # Ruling D53: only the answer-and-recompute workflow's
                # implement node asks for typed results (its args carry
                # results: true). Every other workflow's implement prompt
                # is byte-identical to what it was — the instruction is
                # gated on this arg, not on the workflow's name.
                results=bool(node.args.get("results", False)),
                # Owner's ruling of 2026-11-21 (option C): the asks the grounding holds a proof of
                # absence for, which exist only where the context node opted in. The prompt offers
                # "none stated" for these asks and for no other.
                proven=self._proven_asks(state),
                earlier_attempts=self.earlier_attempts,
                # Owner's ruling of 2026-12-05: only an implement node whose args carry
                # outcomes: true asks for answered and proved.
                outcomes=bool(node.args.get("outcomes", False)),
                # Owner's ruling of 2026-12-06: only a node with strict_asks: true is told
                # to put every ask's number in its ask field.
                strict_asks=bool(node.args.get("strict_asks", False)),
            )

        verdict, latest = await write_answer()
        responses = list(latest)
        # Owner's ruling of 2026-11-21: a cut-off answer is written again, at
        # least three times, "to have slack for the routers" — until then it
        # ended the run blocked on the first. The two answers the hold-out
        # blocked were one the model ended mid-sentence inside valid JSON
        # (X3, 1,713 characters; the reply was not kept, so its finish reason
        # is unknown) and one the check misread (X24, a `jq` string in a code
        # block); the first is what this retries. The node opts in with
        # args: {cut_retries: N}, so no other workflow's implement changes.
        # The free check that judges it is the one the gate after the node
        # runs, so a text still cut after the last attempt ends the run
        # blocked exactly as before, and each attempt is billed as made.
        retries = max(0, int(node.args.get("cut_retries", 0) or 0))
        for retry in range(1, retries + 1):
            if get_check("answer_ends_whole")(verdict.summary).passed:
                break
            logger.warning(
                "Answer cut off (%d characters, finish_reason=%s, model %s): "
                "writing it again, retry %d of %d",
                len(verdict.summary or ""),
                getattr(latest[0], "finish_reason", None),
                getattr(latest[0], "model", None), retry, retries)
            verdict, latest = await write_answer()
            responses.extend(latest)
        # Owner's ruling of 2026-12-06 (strict ask numbers): an answered or
        # blocked_on entry with no ask number is a malformed reply, and the answer
        # is written again, args: {ask_retries: N} times at most. Runs 48, 53 and
        # 56 put the number inside why; run 56 then ended completed with every ask
        # open. A reply still unnumbered goes on to the strict check, which does
        # not count it as answered. Each attempt is billed as made.
        ask_retries = max(0, int(node.args.get("ask_retries", 0) or 0))
        for retry in range(1, ask_retries + 1):
            unnumbered = _unnumbered_entries(verdict)
            if not unnumbered:
                break
            logger.warning(
                "Answer names %d ask entr%s with no ask number: writing it again, "
                "retry %d of %d", unnumbered, "y" if unnumbered == 1 else "ies",
                retry, ask_retries)
            verdict, latest = await write_answer()
            responses.extend(latest)
        return verdict, responses

    def record_partial_iteration(
            self, state: ExecutionState) -> None:
        """Append the iteration the run ended inside, when its
        judges never ran.

        The ruling of 2026-10-15 (the records item of the
        fix plan): an iteration that ends before its judges
        still appears in `iterations`, with its implement
        summary. A bound that stops the run mid-loop (the
        call ceiling, the deadline, the watchdog's cut) used
        to leave the in-flight iteration unrecorded — the
        history stopped one iteration short of where the run
        actually was, and the question "what did the last
        attempt say?" had no answer. The entry is marked
        `partial` and `judges_run: false`, so a reader can
        tell an iteration whose judges ran (the entries
        `_phase_judges` appends) from one that did not.
        Nothing is appended outside a loop body, or for an
        iteration the judges already recorded.
        """
        attempt = state.iteration
        if attempt <= 0:
            return            # outside a loop body
        if any(entry.get("iteration") == attempt
               for entry in self.iterations):
            return            # the judges recorded this one
        summary = ""
        for step in reversed(state.trace):
            if step.node_id in self._implement_nodes:
                verdict = state.outputs.get(step.node_id)
                summary = (
                    verdict.get("summary", "")
                    if isinstance(verdict, dict)
                    else getattr(verdict, "summary", "") or "")
                break
        self.iterations.append({
            "iteration": attempt,
            "partial": True,
            "judges_run": False,
            "dissenting": [],
            "implement_summary": summary,
            "agreed": False,
            "answer_chars": len(summary),
            "note": ("the run ended inside this iteration, "
                     "before its judges ran"),
        })

    async def _phase_domain_review(self, node: Node, state: ExecutionState):
        implement = state.outputs["implement"]
        reviewers = self._resolve_who(node, state)
        concerns, critical, responses = await phases.run_domain_review(
            self.client, state.request,
            implement.summary, reviewers, self.context,
            function=self._tier(node, state),
            # Ruling D51 (3): a concern is critical only when
            # anchored — the reviewers read the asks to anchor
            # against.
            asks=self._anchored_asks(state),
        )
        # A critical concern flips the implementation red, exactly as it did
        # when the two steps lived in one function.
        implement.domain_concerns = concerns
        if critical:
            implement.green = False
            # The reviewer's own words rather than a fixed sentence — see
            # phases.render_domain_concerns. 006-D1(b) measured this channel
            # carrying one generic string, so the next attempt could not know
            # which choice was objected to.
            implement.red_cause = phases.render_domain_concerns(concerns)
        return {"concerns": concerns, "critical": critical,
                "reviewers": len(reviewers)}, responses

    async def _phase_validate(self, node: Node, state: ExecutionState):
        triage = self._triage(state)
        implement = state.outputs["implement"]
        verdict, response = await phases.run_validate(
            self.client, state.request, implement,
            context=self.context, domains=triage.domains,
            max_tokens=self._max_tokens(node),
            function=self._tier(node, state),
            # Ruling D51 (2): validate judges against the asks
            # and nothing else.
            asks=self._anchored_asks(state),
        )
        # Ruling D46 (4): whenever the judges fold refuses convergence, the
        # next attempt is told why — naming EVERY judge that refused, with its
        # conflicts or misses, whether or not validate and implement are red.
        # Before this the entry fired only on a red validate or a red
        # implement, so a consistency-only or coverage-only failure looped
        # with no failure-log entry at all (review B finding 9). Validate
        # closes an iteration, so this is where one is complete enough to
        # record; cost is a delta on the client's running total, which counts
        # every path including research and rerank.
        spend = self.client.spend
        # Which judge blocked the exit. Two things were wrong with the first
        # attempt at this, and both made it record nothing for 64 iterations:
        # a check's output is a plain dict in `state.outputs`, not an object,
        # so `getattr(coverage, "passed", None)` was None every time; and the
        # fold cannot be read here at all, because `judges` is the node *after*
        # validate in the loop body, so the only fold in `outputs` belongs to
        # the previous iteration. The dissent is therefore derived from the four
        # judges themselves, all of which have run by now — which is what the
        # fold does anyway, and cannot go stale.
        coverage = state.outputs.get("coverage") or {}
        consistency = state.outputs.get("consistency") or {}
        coverage_passed = coverage.get("passed")
        consistency_passed = consistency.get("passed")
        coverage_abstained = coverage.get("abstained", [])

        def _judge_line(name: str, out: dict) -> str:
            detail = str(out.get("detail") or "").strip()
            return f"{name}: {detail}" if detail else name

        refusals: list[str] = []
        if not implement.green:
            refusals.append(
                f"implement: {implement.red_cause or 'red'}")
        if not verdict.green:
            refusals.append(
                f"validate: {verdict.red_cause or 'red'}")
        # Ruling D57 (1): coverage and consistency are notes (R1; the
        # review of 2026-10-14). They stay in the log under their own key,
        # for the autopsy and the record; the cause a revision reads names
        # only the fold's own judges.
        notes: list[str] = []
        if coverage_passed is False:
            notes.append(_judge_line("coverage", coverage))
        if consistency_passed is False:
            notes.append(_judge_line("consistency", consistency))
        if refusals or notes:
            self._log_failure({
                "iteration": state.iteration,
                "implement_summary": implement.summary,
                "red_cause": "; ".join(refusals),
                "notes": notes,
                # Validate's lines are a dissent's evidence only when
                # validate dissents.
                "evidence": (list(verdict.evidence or [])
                             if not verdict.green else []),
                # B3's invariant: the autopsy reads the failure log, so an
                # honest refusal travels with it — escalation must be able to
                # see what the implementer said it could not satisfy.
                "blocked_on": list(getattr(implement, "blocked_on", None) or []),
            })

        judged = {
            "implement": implement.green,
            "validate": verdict.green,
            "coverage": coverage_passed,
            "consistency": consistency_passed,
        }
        self.iterations.append({
            "iteration": state.iteration,
            "dissenting": sorted(name for name, green in judged.items()
                                 if green is False),
            # Ruling D46 (3): every check that compared nothing, run-wide —
            # the terminal iteration's record lists them.
            "unchecked": sorted(
                name for name, out in state.outputs.items()
                if isinstance(out, dict) and out.get("checked") is False),
            "coverage_passed": coverage_passed,
            "coverage_abstained_count": len(coverage_abstained),
            "consistency_passed": consistency_passed,
            "implement_green": implement.green,
            "implement_red_cause": implement.red_cause,
            "implement_summary": implement.summary,
            # Ruling D57 (4): whether the build fold agreed on this answer
            # (every workflow's build fold is implement and validate,
            # guarded in tests/test_convergence.py), and the answer's
            # length, so the record shows a revision growing.
            "agreed": bool(implement.green and verdict.green),
            "answer_chars": len(implement.summary or ""),
            "domain_concerns": list(implement.domain_concerns or []),
            "validate_green": verdict.green,
            "validate_red_cause": verdict.red_cause,
            "validate_evidence": list(verdict.evidence or []),
            "cost": round(spend - self._spend_at_last_iteration, 6),
        })
        self._spend_at_last_iteration = spend
        return verdict, [response]

    async def _phase_escalation(self, node: Node, state: ExecutionState):
        verdict, response = await phases.run_escalation_autopsy(
            self.client, state.request, state.outputs["plan"],
            self._triage(state), self.failure_log, self.context,
            # Ruling D51 (6): the autopsy rules on each open
            # dissent against its anchor — the asks the
            # dissents name.
            asks=self._anchored_asks(state),
        )
        # A fresh directive, and a clean slate: the recovery attempts should not
        # inherit the failures that prompted the autopsy.
        self.resolution_directive = verdict.resolution_directive
        self.failure_log = []
        return verdict, [response]

    async def _phase_review(self, node: Node, state: ExecutionState):
        verdict, responses = await phases.run_review(
            self.client, state.request, self._triage(state),
            state.outputs["implement"], self._resolve_who(node, state), self.context,
            max_tokens=self._max_tokens(node),
            function=self._tier(node, state),
            # Ruling D51 (4): the reviewers read request, asks
            # and answer — not the plan.
            asks=self._anchored_asks(state),
        )
        # A blocking review is a failed attempt like any other, and the rework
        # loop downstream reads the failure log. Without this it would rework
        # against the last validate failure while the thing that actually
        # blocked the run sat unread — the same defect as §15.1's evidence, one
        # phase later.
        if not verdict.ship:
            # Ruling D57 (1): run_review demotes every unanchored critical
            # or high finding to medium before it decides, so the findings
            # still at critical or high are exactly the ones that blocked.
            # Only those reach the revision; the rest are notes, kept for
            # the autopsy and the record. The cause is stated from typed
            # fields, not from the reviewers' prose verdicts.
            blocking = [f.model_dump() for f in verdict.findings
                        if f.severity in ("critical", "high")]
            self._log_failure({
                "iteration": state.iteration,
                "implement_summary": state.outputs["implement"].summary,
                "red_cause": (
                    f"Review blocked on {len(blocking)} anchored finding(s)"
                    if blocking else
                    f"Review did not complete: {verdict.reviewers_completed}"
                    f" of {verdict.reviewers_assigned} reviewers"),
                "evidence": [],
                "review_findings": blocking,
                "review_notes": [f.model_dump() for f in verdict.findings
                                 if f.severity not in ("critical", "high")],
            })
        return verdict, responses

    async def _phase_doublecheck(self, node: Node, state: ExecutionState):
        """One independent pass, on a model that has seen no prior review.

        Reached only when triage marks the work unrecallable. A signed rollout
        or a mass migration harms nobody and cannot be taken back, so it stays
        `high` rather than inflating `critical`, and buys one more reviewer
        instead of a larger team.

        The tier resolves to premium when configured and the architecture tier
        otherwise — a different family from the engineering tier that produced
        the work. It resolves to nothing when that would land on the engineering
        model itself, and then this records a skip: a review by the model under
        review is not a second opinion, and claiming one would be worse than
        admitting there is none. A node that raised here would make a correctly
        classified request fail for want of configuration.
        """
        if self.client.independent_model() is None:
            # Ruling D48 (3): a check that did not run carries no
            # approval-shaped value — there is no `ship` here at all. The gate
            # reads the typed veto, false on a skip and true only when the
            # check ran and said do not ship; `skipped` and `reason` say
            # plainly that no check happened. (111's skip wrote ship: true —
            # an approval recorded by a check that did not run.) The command
            # 111 evidence assumed the skip lived in the node's `when:`; it
            # lives here.
            return {
                "skipped": True,
                "vetoed": False,
                "reason": ("no model available for an independent pass that is "
                           "not the engineering model itself"),
            }, []
        verdict, response = await phases.run_doublecheck(
            self.client, state.request,
            state.outputs["implement"], self.context,
            # Ruling D51 (4): the independent pass reads the
            # asks too — it is the one reviewer that must not
            # inherit the others' criteria, not the only one
            # without a yardstick.
            asks=self._anchored_asks(state),
        )
        return verdict, [response]

    def skip_output(self, node: Node, reason: str) -> dict[str, Any]:
        """What an advisory node stores when its work did not finish
        (ARCH-20261021-124): the node's own skip shape, so whatever reads it
        reads a skip, never a pass. The recompute's is the shape it skips
        with when its tier is unset, with the reason naming what happened.
        """
        if node.prompt == "recompute":
            return {"skipped": True, "flagged": False, "reason": reason,
                    "samples": []}
        if node.prompt == "switches":
            return _switch_skip(
                [str(n) for n in (node.args.get("ask") or [])], reason)
        if node.kind is NodeKind.CHECK:
            return {"skipped": True, "passed": False, "detail": reason,
                    "reason": reason}
        # The compute nodes' own shapes, so a loop that reads one reads every
        # field. Run 1 on kaylab (2026-12-07): the check model returned no text,
        # the bare skip had no outcome, and solve_loop's until condition
        # raised, ending a run blocked that should have gone on.
        if node.prompt == "compute_check":
            from autornd.models.verdicts import ComputeCheckVerdict
            return ComputeCheckVerdict(skipped=True, reason=reason).model_dump()
        # A judge that failed does not end the loop: the premium limit bounds
        # it, and a wrong stop is the costly mistake (2026-12-07).
        if node.prompt == "progress":
            from autornd.models.verdicts import ProgressVerdict
            return ProgressVerdict(skipped=True, reason=reason).model_dump()
        return {"skipped": True, "reason": reason}

    def _switch_items(self, switch: Any, state: ExecutionState
                      ) -> list[tuple[str, str, Any]]:
        """What one switch is asked about in this run, by what it is
        declared to read: one item for `request`, one per anchored ask for
        `asks`, one per quote found on its page for `quotes`, one per text
        ask the recompute vote flagged for `disagreements`."""
        collect = _SWITCH_ITEMS.get(switch.each)
        if collect is None:
            return []
        return [(switch.name, label, evidence)
                for label, evidence in collect(self, state)]

    async def _phase_switches(self, node: Node, state: ExecutionState):
        """A switch node: the switches its args name, asked in one request.

        Its output is the records and, for each switch asked about the
        request as a whole, its `route`, which a gate or a tier_when may
        read. A switch in shadow routes `default`, so a condition written
        against yes or no is false until the switch is made live. With no
        decision tier the node skips and every route is `default`.
        """
        names = [str(n) for n in (node.args.get("ask") or [])]
        if not self.switchboard.on():
            return _switch_skip(names, (
                "no model configured for the decision tier — "
                "no switch was asked")), []
        items = [item for name in names
                 if name in self.switchboard.switches
                 for item in self._switch_items(
                     self.switchboard.switches[name], state)]
        before = len(self.switchboard.records)
        records = await self.switchboard.ask(items)
        del self.switchboard.records[before:]   # this node records its own
        route = {name: "default" for name in names}
        # What the live switches settled, as typed fields for the delivery
        # (the owner, 2026-11-14, "yes to first 2", on
        # docs/reviews/2026-11-13-lookup-quotes.md). A confident yes from
        # same_meaning clears that ask's flag as worded differently; a
        # confident no from quote_answers labels that quote as found but
        # not answering. Labels only: the vote's own record and the quotes
        # are stored as they were, and nothing blocks or revises on these.
        # A switch in shadow routes `default`, so both stay empty. Records
        # are in the order asked, so they pair with the items by position.
        cleared: list[str] = []
        not_answering: list[dict[str, str]] = []
        for (_, label, evidence), record in zip(items, records):
            each = self.switchboard.switches[record["switch"]].each
            if each == "request":
                route[record["switch"]] = record["route"]
            elif each == "disagreements" and record["route"] == YES:
                cleared.append(label)
            elif each == "quotes" and record["route"] == NO:
                not_answering.append({"url": label, "passage": str(
                    (evidence or {}).get("passage", ""))})
        return ({"skipped": False, "reason": "", "records": records,
                 "route": route, "cleared": cleared,
                 "not_answering": not_answering},
                self.switchboard.drain_responses())

    def _recompute_wanted(self, node: Node, state: ExecutionState) -> bool:
        """Does the switch this node names say its samples should run?

        A node that names no switch always runs. One that does runs only on
        a route of yes, read as a typed field off the switch node's output.
        """
        gate = node.args.get("when_switch")
        if not gate:
            return True
        asked = state.outputs.get("request_switches")
        route = (asked.get("route") or {}).get(str(gate)) if isinstance(
            asked, dict) else None
        return route == YES

    async def _phase_progress(self, node: Node, state: ExecutionState):
        """The progress check (owner's ruling, 2026-12-07, solve to completion).

        Ends the loop when the answer is truly green: the review held and the
        answer says it is done and green. Ends it when no review ran, since
        there is nothing to revise against. From the second round on, asks an
        outside model on the progress tier, or the recompute tier when that is
        unset (the owner, 2026-12-08), whether the answer is improving,
        and ends the loop when it says no and names nothing fixed. Otherwise
        the loop goes on, and the premium limit bounds it."""
        from autornd.engine.progress import judge_progress, not_finished_cause
        from autornd.models.verdicts import ComputeCheckVerdict, ProgressVerdict

        check = ComputeCheckVerdict.model_validate(state.outputs.get("compute_check") or {
            "skipped": True, "reason": "no review ran"})
        implement = state.outputs.get("implement")
        if check.skipped:
            return ProgressVerdict(skipped=True, reason=f"no review ran: {check.reason}",
                                   end_loop=True), []
        validated = (check.outcome == "held" and bool(getattr(implement, "done", False))
                     and bool(getattr(implement, "green", False)))
        if validated:
            return ProgressVerdict(validated=True, end_loop=True,
                                   reason="the review held and the answer is done and green"), []
        if check.outcome == "held":
            # Nothing the review named to revise against: the answer's own open
            # point is the next round's red cause.
            self._log_failure({"iteration": state.iteration,
                               "red_cause": not_finished_cause(implement)})
        rounds = self._review_rounds
        rounds.append({"iteration": state.iteration,
                       "summary": getattr(implement, "summary", "") or "",
                       "problems": list(check.claims or [])})
        if len(rounds) < 2:
            return ProgressVerdict(reason="the first round; nothing to compare yet"), []
        if self.client.progress_model() is None and self.client.recompute_model() is None:
            return ProgressVerdict(
                reason="no model on the progress or recompute tier to judge progress"), []
        judged, responses = await judge_progress(
            self.client, state.request, rounds[-2], rounds[-1])
        stop = not judged["progress"] and not judged["fixed"]
        return ProgressVerdict(called=True, end_loop=stop, **judged,
                               reason=("no progress and nothing fixed" if stop
                                       else "the answer is improving")), responses

    async def _phase_compute_check(self, node: Node, state: ExecutionState):
        """The compute check (owner's ruling, 2026-12-03): a model on the check
        tier writes a program that tests a mathematics answer's claims, from the
        question and the full answer, and it runs with no network
        (engine/compute_check.py). Skipped, with the reason recorded, unless the
        owner turned it on, a check model is set, and triage named mathematics.
        A failed claim is a caution on the delivery. In a node with feedback:
        true it is also the next round's red cause (check rounds, 2026-12-06).
        """
        from autornd.engine.compute_check import (render_check_failure, render_review_failure,
                                                  run_compute_check, run_compute_review)
        from autornd.models.verdicts import ComputeCheckVerdict, domain_key

        def skip(reason: str):
            return ComputeCheckVerdict(skipped=True, reason=reason).model_dump(), []

        if not settings.compute_check_enabled:
            return skip("the compute check is off (COMPUTE_CHECK_ENABLED)")
        args = getattr(node, "args", None) or {}
        # linear3 (owner's ruling, 2026-12-07): the first reviewer is the
        # recompute tier, and the check tier then reviews the answer and it.
        function = "recompute" if args.get("reviewer") == "recompute" else "check"
        model = (self.client.recompute_model() if function == "recompute"
                 else self.client.check_model())
        if model is None:
            return skip(f"no model configured for the {function} tier")
        if "mathematics" not in {domain_key(d) for d in self._triage(state).domains or []}:
            return skip("triage named no mathematics domain")
        implement = state.outputs.get("implement")
        answer = getattr(implement, "summary", "") or ""
        if not answer.strip():
            return skip("the answer has no text to test")
        review = bool((getattr(node, "args", None) or {}).get("review"))
        if review:
            # Owner's ruling of 2026-12-07 (check review): the check model reads
            # the completion critically and writes no program. The answer's typed
            # claims go with its text.
            claims = {k: getattr(implement, k, None) for k in ("answered", "proved", "results")}
            text = answer + "\n\nTHE ANSWER'S TYPED CLAIMS:\n" + json.dumps(
                claims, default=lambda o: o.model_dump() if hasattr(o, "model_dump") else str(o),
                ensure_ascii=False)
            earlier = args.get("after")
            if earlier:
                # Each step checks the last: the earlier reviewer's findings go
                # with the answer, to confirm or reject, never to copy.
                found = state.outputs.get(earlier) or {}
                named = (found.get("claims") if isinstance(found, dict) else None) or []
                text += ("\n\nA FIRST REVIEWER'S FINDINGS (it can be wrong; list one as a "
                         "problem only if you confirm it yourself, and add any it missed):\n"
                         + ("\n".join(f"- {c}" for c in named) or "- (it found none)"))
            verdict, responses = await run_compute_review(
                self.client, state.request, text, function=function)
        else:
            verdict, responses = await run_compute_check(self.client, state.request, answer)
        checked = ComputeCheckVerdict.model_validate(verdict)
        # Owner's ruling of 2026-12-06 (check rounds): a node with feedback: true
        # sits in a loop with the answer, and a failed claim is the next round's
        # red cause, so the revision reads what failed. Only exit 1 counts; the
        # outcome is the program's exit status, never its words (hard rule 2).
        if (getattr(node, "args", None) or {}).get("feedback") and checked.outcome == "failed":
            self._log_failure({
                "iteration": state.iteration,
                "red_cause": (render_review_failure(checked) if review
                              else render_check_failure(checked)),
            })
        return checked.model_dump(), responses

    async def _phase_recompute(self, node: Node, state: ExecutionState):
        """The recompute node (Ruling D53): blind recomputation.

        `samples` separate calls on the recompute tier — three,
        as the workflow declares — each one recomputing the
        anchored asks of kind value and verdict from the request
        and the grounding alone. The tier is optional, like the
        premium tier: when no model is configured for it, the
        node skips and records the skip. The skip carries an
        empty samples list, so `recompute.samples` resolves
        whatever happened, and the vote downstream reads the
        skip as skipped, never as passed.
        """
        if self.client.recompute_model() is None:
            return {
                "skipped": True,
                "flagged": False,
                "reason": ("no model configured for the recompute "
                           "tier — the recompute samples did not run"),
                "samples": [],
            }, []
        # Owner's ruling of 2026-11-16: the step is off by default and kept
        # for calculations. A node that names a switch (args: {when_switch:
        # <name>}) runs its samples only when that switch routed yes. Any
        # other route skips: a confident no, a switch in shadow, or no
        # decision tier to ask. Measured that day on 215 answers to
        # questions a document answers: the vote flagged none of the 4 not
        # right and 15 that were, for about a fifth of a run's cost.
        if not self._recompute_wanted(node, state):
            return {
                "skipped": True,
                "flagged": False,
                "reason": ("the request was not judged to need a "
                           "calculation — the recompute samples did "
                           "not run"),
                "samples": [],
            }, []
        asks = self._anchored_asks(state)
        verdict, responses = await phases.run_recompute(
            self.client, state.request, self.context,
            asks,
            max_tokens=self._max_tokens(node),
            samples=int(node.args.get("samples", 3)),
        )
        return verdict, responses
