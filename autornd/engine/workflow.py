"""Workflow sequencer — drives requests through all 5 phases with iteration loop."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from autornd.config import RENAMED_WORKFLOWS, settings, settings_lookup
from autornd.engine import run_memory
from autornd.engine.phases import (
    run_escalation_autopsy, run_implement, run_plan,
    run_plan_feasibility, run_review, run_triage, run_validate,
)
from autornd.engine.review_composition import get_review_team
from autornd.graph.spec import WorkflowSpec
from autornd.knowledge.context import build_phase_context
from autornd.models.verdicts import (
    domain_key,
    Domain, EscalationVerdict, ImplementVerdict, PlanVerdict,
    ReviewVerdict, TriageVerdict, ValidateVerdict,
)
from autornd.models.workflow import CallRecord, PhaseResult, Workflow, WorkflowStatus
from autornd.routing.openrouter import ModelResponse, OpenRouterClient
from autornd.specialists.registry import get_specialists

logger = logging.getLogger(__name__)

# Statuses that end a run. A progress write advances the row's visible status
# as nodes complete; it must never move a row that has already ended.
_TERMINAL = (
    WorkflowStatus.COMPLETED,
    WorkflowStatus.PARTIAL,
    WorkflowStatus.BLOCKED,
    WorkflowStatus.ESCALATED,
)


# The shipped workflow files, found from the package and not from the working
# directory. That is why the Dockerfile installs editable (CLAUDE.md).
WORKFLOWS_DIR = Path(__file__).resolve().parent.parent.parent / "workflows"


class WorkflowNotOffered(ValueError):
    """A request named a workflow it may not name (Ruling D55 (3))."""


def workflow_path() -> str:
    """The configured graph. A name resolves inside workflows/; a path is used as-is."""
    configured = settings.autornd_workflow or "answer-and-recompute"
    candidate = Path(configured)
    if candidate.suffix and candidate.exists():
        return str(candidate)
    return str(WORKFLOWS_DIR / f"{candidate.stem}.yaml")


def offered_workflows() -> dict[str, WorkflowSpec]:
    """The workflows a request may name (Ruling D55 (2)), by file stem.

    Every file in workflows/ that loads and declares `offered: true`. A file
    that does not load is not offered, and the reason is logged.
    """
    from autornd.graph.spec import load as load_spec

    offered: dict[str, WorkflowSpec] = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.yaml")):
        try:
            spec = load_spec(path)
        except ValueError as exc:
            logger.warning("workflow %s does not load, so it is not offered: %s",
                           path.name, exc)
            continue
        if spec.offered:
            offered[path.stem] = spec
    return offered


def requested_workflow(name: str) -> str:
    """The file of the offered workflow a request names.

    A name, never a path (Ruling D55 (3)). `name` is looked up as a key, so
    a path, an instrument, an unknown name and a file that does not load are
    all refused alike: WorkflowNotOffered, with a sentence that lists the
    offered names. An old name is refused with its new one; there is no alias.
    """
    offered = offered_workflows()
    if name in offered:
        return str(WORKFLOWS_DIR / f"{name}.yaml")
    choices = ", ".join(offered)
    renamed = RENAMED_WORKFLOWS.get(name)
    if renamed:
        raise WorkflowNotOffered(
            f"The workflow '{name}' is now named '{renamed}'. A request can "
            f"name one of: {choices}.")
    raise WorkflowNotOffered(
        f"No workflow a request can name is called '{name}'. A request can "
        f"name one of: {choices}.")


def domain_workflow(triage: object, running: str) -> tuple[str, str] | None:
    """The workflow the first domain naming one names, as (domain, file), if another.

    Owner's ruling of 2026-12-05: each domain gets its own wiring, and a
    request that names no workflow runs the one its domain names in the
    profile (`workflow:` on the domain entry). Owner's ruling of 2026-12-06:
    the domain is the first in triage's list that names a workflow, not the
    first in the list. Run 80 (P24) was triaged machine_learning, mathematics;
    machine_learning names none, so the run stayed on the default workflow,
    whose plan call returned no text three times and blocked it. `running` is the stem of the
    workflow already running; a domain that names it, or names none, keeps
    the run where it is. A name that is not an offered workflow raises
    WorkflowNotOffered: a profile that points at a workflow nobody can run
    is a broken profile, said at once, not a run quietly kept on the default.
    """
    from autornd.models.verdicts import domain_key
    from autornd.profiles import get_profile

    profile = get_profile()
    for raw in getattr(triage, "domains", None) or []:
        domain = domain_key(raw)
        name = profile.get_domain_workflow(domain)
        if not name:
            continue
        if name == running:
            return None
        return domain, requested_workflow(name)
    return None


def pinned_roles(spec: WorkflowSpec) -> list[str]:
    """The roles a workflow's AI nodes name outright, not by roster token."""
    from autornd.graph.spec import (FANOUT_ASSIGNED, FANOUT_BUILDERS,
                                    FANOUT_PEERS, FANOUT_REVIEWERS, LEAD)
    tokens = {None, FANOUT_ASSIGNED, FANOUT_BUILDERS, FANOUT_PEERS,
              FANOUT_REVIEWERS, LEAD}
    return [n.specialist for n in spec.nodes
            if n.kind.value == "ai" and n.specialist not in tokens]


class WorkflowEngine:
    def __init__(self, client: OpenRouterClient, session: AsyncSession):
        self.client = client
        self.session = session
        # Ruling D48: progress writes lost at the database, named in the run's
        # record rather than left silent. Per-run, never shared.
        self._lost_progress: list[str] = []

    # Which node maps to which visible status while a run is in flight. The
    # dashboard and the API poll this, so it has to keep moving.
    _NODE_STATUS = {
        "triage": WorkflowStatus.TRIAGE,
        "plan": WorkflowStatus.PLAN,
        "feasibility": WorkflowStatus.PLAN,
        "implement": WorkflowStatus.IMPLEMENT,
        "domain_review": WorkflowStatus.IMPLEMENT,
        "validate": WorkflowStatus.VALIDATE,
        "review": WorkflowStatus.REVIEW,
    }

    async def execute(
        self,
        request: str,
        workflow: Workflow | None = None,
        user_id: int | None = None,
        workflow_file: str | None = None,
        build_on_previous: bool = False,
    ) -> Workflow:
        """Run the configured workflow graph, or the one a request named.

        The sequence used to live in a hardcoded method here. It now lives in a
        YAML file, which is what makes the shape of a workflow something you can
        change and measure rather than something only the code knows. That file
        is proven to reproduce the old behaviour call-for-call — see
        tests/test_graph_equivalence.py — and the old sequencer is kept beside
        it as the reference those tests compare against.

        One row per submission: the API paths create the caller's row and pass
        it in, so the id the caller polls is the id the run writes. Passing no
        row keeps working — the row is created here, with `user_id` when one is
        known (ARCH-20261002-109).

        `workflow_file` is the file of an offered workflow the request named,
        which the API has already checked (Ruling D55). None runs the
        configured default.
        """
        import asyncio

        from autornd.graph.adapter import PhaseRunner
        from autornd.graph.executor import GraphExecutor
        from autornd.graph.spec import load as load_spec

        if workflow is None:
            workflow = Workflow(
                request=request, status=WorkflowStatus.PENDING, user_id=user_id
            )
            self.session.add(workflow)
        # Committed before the run starts: a poll sees the submission at once,
        # and a crash mid-run keeps every node completed before it.
        await self.session.commit()
        logger.info("Workflow %d running: %s", workflow.id, request[:80])

        # Each completed node is written in a transaction of its own, from a
        # chain of tasks the synchronous on_phase callback schedules. The
        # executor is not async-aware about our session and should not be; the
        # chain keeps one writer at a time, in node order, so a poll sees
        # progress and a crash keeps what was paid for. The `written` flag is
        # what stops the end-of-run flush writing any phase twice.
        pending_saves: list[dict] = []
        chain: list = [None]

        def on_phase(node_id, verdict, responses, iteration):
            item = {
                "node_id": node_id,
                "verdict": verdict,
                "responses": responses,
                "iteration": iteration,
                "written": False,
            }
            pending_saves.append(item)
            previous = chain[0]

            async def _write_in_order():
                if previous is not None:
                    await previous
                await self._write_progress(workflow, item)

            chain[0] = asyncio.create_task(_write_in_order())

        # Owner's ruling, 2026-12-04: a rerun that asks is shown the answers
        # earlier runs of this exact request reached (run_memory.py).
        earlier = run_memory.note_if_asked(request, build_on_previous, workflow.user_id)
        if earlier:
            logger.info("Workflow %d builds on earlier attempts at this request", workflow.id)
        runner = PhaseRunner(self.client, on_phase=on_phase, earlier_attempts=earlier)
        path = workflow_file or workflow_path()
        try:
            spec = load_spec(path)
        except Exception as exc:
            # The row is already committed as pending. Left alone, a workflow
            # file that is missing or does not load kept it pending for ever
            # on the background path (API audit of 2026-11-16).
            logger.exception("Workflow %d could not load %s", workflow.id, path)
            workflow.status = WorkflowStatus.BLOCKED
            workflow.error = (f"The workflow could not be loaded: "
                              f"{type(exc).__name__}: {exc}")[:500]
            await self.session.commit()
            return workflow
        # Ruling D55 (5): which workflow ran, recorded before anything else,
        # through the phase channel on a zero-cost response, as the recompute
        # vote's record is. No DB schema change.
        on_phase("workflow",
                 {"name": spec.name,
                  "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()},
                 [ModelResponse(content="", model="", prompt_tokens=0,
                                completion_tokens=0, cost=0.0)],
                 0)
        # Ruling D38: the API path gets the watchdog through the same executor
        # the eval runner uses. Unset (the default) means no budget, and the
        # run behaves as it did before. A watchdog end is the workflow's own
        # terminal: it lands below as status blocked with the reason in
        # `error`, the existing fields. No DB schema change (hard rule 11).
        # Ruling D39: loop bounds come from the one shared map. This path kept
        # its own copy, which lacked the rework bound, so any blocking review
        # here crashed with a ConditionError instead of reaching rework.
        # Owner's rulings of 2026-12-05 (a workflow per domain): a request
        # that named its own workflow runs it as named; one that named none
        # is handed, after triage, to the workflow its first domain names in
        # the profile. The hand-over is recorded as a second workflow record
        # carrying the domain, and the new workflow's pinned roles meet the
        # premium-limit rule triage's roles met.
        hand_over = None
        if workflow_file is None:
            running = Path(path).stem

            def hand_over(state):
                chosen = domain_workflow(state.outputs.get("triage"), running)
                if chosen is None:
                    return None
                domain, target_path = chosen
                target = load_spec(target_path)
                runner.ask_for_premium_limit(pinned_roles(target))
                logger.info("Workflow %d: domain %s hands over to %s",
                            workflow.id, domain, target.name)
                on_phase("workflow",
                         {"name": target.name,
                          "sha256": hashlib.sha256(
                              Path(target_path).read_bytes()).hexdigest(),
                          "domain": domain,
                          "handed_over_from": spec.name},
                         [ModelResponse(content="", model="", prompt_tokens=0,
                                        completion_tokens=0, cost=0.0)],
                         0)
                return target

        executor = GraphExecutor(spec, runner, settings_lookup=settings_lookup(),
                                 time_budget=settings.run_time_budget_seconds,
                                 hand_over=hand_over)

        try:
            state = await executor.run(request)
            # Ruling D57 (3): the unendorsed candidate reaches the caller.
            # The executor keeps it at every terminal that is not completed
            # once an implementation exists (D51 (7)); this path dropped
            # it, so an API caller saw the status and never the answer.
            # It goes through the phase channel on a zero-cost response,
            # as the workflow record does, with D38's pointer to the last
            # answer the build judges agreed on, and that answer when it
            # is not the last one. No DB schema change.
            self._record_candidate(state, runner, on_phase)
            # Drain the progress writers first: the node writes are what
            # advance the row's status while the run is in flight, and none of
            # them may land after the terminal below.
            await self._flush_phases(workflow, pending_saves, chain)
            triage = state.outputs.get("triage")
            if triage is not None:
                workflow.risk_level = triage.risk.value
            loop = state.outputs.get("build_loop") or {}
            workflow.iteration = loop.get("iterations", 0)
            # Inside the guarded region: a terminal string that is not a
            # member raises here, and lands as the row's BLOCKED with the raw
            # terminal in `error`, committed — the result is kept
            # (ARCH-20261002-109).
            workflow.status = WorkflowStatus(state.status)
            # The lost-progress note rides on the error even when the run
            # completed: a record that silently misses what it lost is the
            # defect D48 names (convention 28).
            _base = state.reason if state.status != "completed" else None
            workflow.error = "; ".join(
                p for p in (_base, self._lost_note()) if p) or None
        except asyncio.CancelledError:
            # Audit of 2026-12-06 (F3). A cancelled run (a synchronous caller
            # disconnecting, or the server stopping) is not an Exception, so it
            # skipped the terminal below and the row stayed `pending` with no
            # error and none of the spend recorded, until a restart's sweep
            # ended it. The terminal is written under shield, so a second
            # cancel cannot cut it short, and the cancel then goes on.
            await asyncio.shield(self._end_cancelled(
                workflow, pending_saves, chain, executor, request))
            raise
        except Exception as exc:
            logger.exception("Workflow %d failed", workflow.id)
            # A run that fails on an unexpected error keeps its answer, as
            # every other unfinished run does (D51 (7), D57 (3)). The
            # executor's state survives the exception; this path used to
            # ignore it, so one failed reply after the judges had agreed
            # left the caller an error and no draft (audit of 2026-11-11).
            # Recording the candidate must never hide the error it follows.
            try:
                failed = getattr(executor, "state", None)
                if failed is not None:
                    executor.record_partial_iteration(failed)
                    executor._close_candidate(failed)
                    self._record_candidate(failed, runner, on_phase)
            except Exception:
                logger.exception(
                    "Workflow %d: the candidate could not be recorded "
                    "after the failure", workflow.id)
            # Owner's ruling, 2026-12-03: a run stopped for want of a premium
            # limit says so as a typed record the caller can read, beside the
            # sentence in `error`. Zero cost, through the phase channel, as the
            # candidate is. No DB schema change.
            from autornd.routing.openrouter import (PREMIUM_EXAMPLE_TOKENS,
                                                    PremiumLimitNeeded)
            if isinstance(exc, PremiumLimitNeeded):
                on_phase("premium_limit",
                         {"model": exc.model, "rate_per_output_token": exc.rate,
                          "example_reply_tokens": PREMIUM_EXAMPLE_TOKENS,
                          "example_reply_cost": round(exc.rate * PREMIUM_EXAMPLE_TOKENS, 4)},
                         [ModelResponse(content="", model="", prompt_tokens=0,
                                        completion_tokens=0, cost=0.0)],
                         0)
            await self._flush_phases(workflow, pending_saves, chain)
            # The failed terminal reconciles the same figures. A
            # call can be accounted and its phase write never
            # happen — a handler that raised after its request
            # was made, a retry sequence that exhausted — and
            # without this the row committed BLOCKED with the
            # spend already made erased from it.
            workflow.total_cost = self.client.spend
            workflow.unreconciled_liability = (
                self.client.unreconciled_liability)
            workflow.status = WorkflowStatus.BLOCKED
            workflow.error = "; ".join(
                p for p in (f"{type(exc).__name__}: {exc}",
                            self._lost_note()) if p)[:2000]
            workflow.updated_at = datetime.now(timezone.utc)
            self._add_call_records(workflow.id)
            await self.session.commit()
            self._remember(request, workflow, getattr(executor, "state", None))
            return workflow

        await self._flush_phases(workflow, pending_saves, chain)
        # The terminal reconciles the client's own accounting
        # into the record, deliberately: a phase write sets
        # total_cost as a side effect, but only for calls whose
        # phase got written, and the figures at the terminal are
        # the run's final ones. Booked spend and the outstanding
        # liability of failed-after-dispatch calls are recorded
        # apart — one is what the run was charged, the other is
        # what it may still owe.
        workflow.total_cost = self.client.spend
        workflow.unreconciled_liability = self.client.unreconciled_liability
        workflow.updated_at = datetime.now(timezone.utc)
        self._add_call_records(workflow.id)
        await self.session.commit()

        self._remember(request, workflow, state)

        # Episodic memory was taken out on the owner's word of 2026-11-16.
        # The episode was added after this commit and never committed, so
        # none was ever saved (docs/reviews/2026-11-16-user-path-audit.md),
        # and no phase read one. The run's own row and phases are the record.
        return workflow

    CANCELLED = ("The run was cancelled before it finished (the caller "
                 "disconnected, the server was stopping, or it was stopped "
                 "on request); what it had spent "
                 "and recorded is kept. Submit it again.")

    async def _end_cancelled(self, workflow: Workflow, saves: list[dict],
                             chain: list, executor, request: str) -> None:
        """End a cancelled run's row as blocked, with its spend, and say why.

        Never raises: the cancel it answers must reach the caller."""
        workflow_id = workflow.id
        try:
            await self._flush_phases(workflow, saves, chain)
            workflow.total_cost = self.client.spend
            workflow.unreconciled_liability = self.client.unreconciled_liability
            workflow.status = WorkflowStatus.BLOCKED
            workflow.error = "; ".join(
                p for p in (self.CANCELLED, self._lost_note()) if p)[:2000]
            workflow.updated_at = datetime.now(timezone.utc)
            self._add_call_records(workflow.id)
            await self.session.commit()
            self._remember(request, workflow, getattr(executor, "state", None))
        except Exception:
            logger.exception(
                "Workflow %s: the cancelled run's row could not be ended", workflow_id)
            try:
                await self.session.rollback()
            except Exception:
                pass

    @staticmethod
    def _remember(request: str, workflow: Workflow, state) -> None:
        """Keep the run's answer, finished or not, for a rerun (run_memory.py).

        After the row is committed and never able to fail the run: save() logs and
        drops its own errors, and a run that reached no answer writes nothing.
        """
        if state is None:
            return
        status = getattr(workflow.status, "value", workflow.status)
        run_memory.save(request, workflow.id, str(status), workflow.error,
                        float(workflow.total_cost or 0.0), run_memory.answer_of(state),
                        getattr(workflow, "user_id", None))

    @staticmethod
    def _record_candidate(state, runner, on_phase) -> None:
        """Write the unendorsed candidate through the phase channel.

        One writer for both ways a run ends without a delivered answer: a
        terminal the executor reached, and an exception.
        """
        if state.candidate is None:
            return
        approved = (state.watchdog.approved
                    if state.watchdog is not None else None)
        record = {**state.candidate, "approved": approved}
        if approved and approved.get("latest_differs"):
            record["approved_answer"] = (
                runner.iterations[approved["index"]]
                ["implement_summary"])
        on_phase("candidate", record,
                 [ModelResponse(content="", model="", prompt_tokens=0,
                                completion_tokens=0, cost=0.0)],
                 0)

    async def _flush_phases(
        self, workflow: Workflow, saves: list[dict], chain: list | None = None
    ) -> None:
        """Wait for the progress writers, then write whatever they did not.

        The `written` flag is what keeps a phase from being recorded twice:
        a node's record is written once, by the writer that got there first.
        """
        if chain and chain[0] is not None:
            await chain[0]
        for item in saves:
            await self._write_progress(workflow, item)

    async def _write_progress(self, workflow: Workflow, item: dict) -> None:
        if item["written"]:
            return
        # Read while the instance is live: after a rollback it is expired, and
        # the handler below must read nothing from it (Ruling D48).
        workflow_id = workflow.id
        try:
            data = (
                item["verdict"].model_dump()
                if hasattr(item["verdict"], "model_dump")
                else dict(item["verdict"])
            )
            for response in item["responses"]:
                await self._save_phase(
                    workflow, item["node_id"], data, response,
                    max(item["iteration"], 1),
                )
            # The row's visible status moves with the node that just finished —
            # but never over a terminal: a retried write landing after the run
            # ended must not repaint `completed` with `review`.
            status = self._NODE_STATUS.get(item["node_id"])
            if status is not None and workflow.status not in _TERMINAL:
                workflow.status = status
            self._add_call_records(workflow_id)
            # One transaction of its own: a poll sees this node before the
            # next one starts, and a crash keeps it.
            await self.session.commit()
            item["written"] = True
        except Exception:
            # Ruling D48: one failed progress write loses that node's record
            # and nothing else. The session is rolled back — a failed commit
            # leaves it unusable and the terminal at the end of the run would
            # fail with it — the row is re-read so the run keeps everything it
            # still needs, and the loss is NAMED in the run's record rather
            # than left silent (convention 28). The item is consumed: the
            # drain never retries a write that failed at the database and
            # never re-raises it.
            logger.exception(
                "Progress write failed for node %s on workflow %s — the "
                "node's record is lost, the run continues",
                item["node_id"], workflow_id,
            )
            self._lost_progress.append(str(item["node_id"]))
            item["written"] = True
            try:
                await self.session.rollback()
                await self.session.refresh(workflow)
            except Exception:
                logger.exception(
                    "Rollback after a failed progress write also failed "
                    "for workflow %s", workflow_id)

    def _add_call_records(self, workflow_id: int) -> None:
        """Add the call record's rows made since the last write (the serving plan of
        2026-12-08, migration 3): every attempt of every call, the research, ranker,
        search and reader calls and every failed attempt included. Written with each
        node and at the end of the run, in the transaction that writes the rest, so
        a failed write loses its rows with the node it carried (Ruling D48)."""
        take = getattr(self.client, "take_call_records", None)
        if take is None:
            return
        for row in take():
            self.session.add(CallRecord(workflow_id=workflow_id, **row))

    def _lost_note(self) -> str:
        if not self._lost_progress:
            return ""
        return ("progress write lost for: "
                + ", ".join(self._lost_progress)
                + " (that node's phase record was not saved)")

    async def _run_plan(
        self, workflow: Workflow, triage: TriageVerdict, context: str = ""
    ) -> PlanVerdict:
        workflow.status = WorkflowStatus.PLAN
        await self.session.flush()

        specialists = get_specialists(triage.specialists)
        verdict, response = await run_plan(
            self.client, workflow.request, triage, specialists, context=context
        )
        await self._save_phase(workflow, "plan", verdict.model_dump(), response)

        if verdict.ready:
            feasibility_responses = await run_plan_feasibility(
                self.client, workflow.request, triage, verdict, specialists,
                context=context,
            )
            for resp in feasibility_responses:
                await self._save_phase(workflow, "plan_feasibility", verdict.model_dump(), resp)

        return verdict
    async def _save_phase(
        self,
        workflow: Workflow,
        phase: str,
        verdict_data: dict,
        response: ModelResponse,
        iteration: int = 1,
    ):
        phase_result = PhaseResult(
            workflow_id=workflow.id,
            phase=phase,
            iteration=iteration,
            verdict_json=json.dumps(verdict_data),
            model_used=response.model,
            cost=response.cost,
        )
        self.session.add(phase_result)
        # Read the client's own total rather than summing phase responses: the
        # engine shares its client with the phase runner and with context
        # building, so research lookups and reranking are in that figure and
        # were missing from this one. Assigning is idempotent — it converges on
        # the true total however many phases are recorded.
        workflow.total_cost = self.client.spend
        workflow.updated_at = datetime.now(timezone.utc)
        await self.session.flush()
