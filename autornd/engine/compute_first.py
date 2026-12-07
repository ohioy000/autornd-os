"""Compute first: the answering model writes programs, the harness runs them, and the answer is
written from their real output.

Owner's ruling of 2026-12-07. Run 1 on kaylab (the R1 test pack) showed the gap: the premium model
proved what a proof settles and marked every computed ask unknown, honestly, because it cannot run
code, while the compute check only tests the claims an answer already makes. The mathematics tools
were installed and nothing used them to produce a result. The owner's design: the harness tells the
premium model that computation is available, it writes the programs for the asks that need
computing, the sandbox runs them, and the answer is written from their output, so the model and the
tools work together rather than against each other. The compute check stays in its role, the cheap
check of the finished answer, after it.

The programs run exactly as the compute check's do (engine/compute_check.py, run_isolated): no
network, none of the server's files, the same time and memory caps. A program that did not exit 0
finished nothing, and the answer is told so; its result is never taken from its words (hard rule 2).
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from autornd.config import settings
from autornd.engine.compute_check import available_tools, run_isolated, tools_sentence
from autornd.engine.phases import TOP_EFFORT

logger = logging.getLogger(__name__)

# The most programs one answer may have run. Each runs for up to
# COMPUTE_CHECK_SECONDS (600 s on kaylab, 2026-12-07), one after the other, so
# three bound the wait at half an hour. Chosen, not measured.
MAX_PROGRAMS = 3
# How much of each program's output the answer reads: the end, where results print.
PROGRAM_OUTPUT_CHARS = 4000

COMPUTE_PLAN_PROMPT = """\
You are preparing the computations for a mathematics request before its answer is written. The \
harness can run programs for you, and when you write the answer it will give you their real \
output. Some asks can be settled only by computation: an exact count, an exhaustive search, a \
classification, a certificate that no object exists, a table. Write programs for those. Do not \
write a program for what a short proof settles; that goes in the answer.

Each program is one bash script. It runs with {tools}, with no network, in an empty folder, \
for at most {seconds} seconds and {memory} MB of memory. Build every object from the request's own \
definitions, written out in code. Print each result on its own line starting with its ask's \
number (for example "ask 12: ..."), and print what a reader needs to trust it: the witness, the \
count, the solver's verdict and whether its proof was checked. Keep each program inside the time \
limit: where a size cannot finish, compute the largest size that can and print which. End with \
exit status 0 when the program finished, and any other status when it did not.

Write at most {max_programs} programs. If no ask needs computing, return an empty list.

Reply with JSON only:
{{"reasoning": "<which asks need computing and how>", "programs": [{{"asks": [<ask numbers>], \
"purpose": "<a few words>", "script": "<the bash script>"}}]}}

The asks, quoted from the request:
{asks}

Request:
{request}"""


# Owner's ruling of 2026-12-07 (compute agent): when the compute tier is set,
# the premium model writes a specification for each computation, not the
# program, and a small model on the compute tier writes the program, runs it,
# and on a failure is shown the output and fixes it, three fixes at most (the
# owner's number). Run 5 on kaylab is why: the premium model spent most of
# '$0.63' writing programs at max effort, and one of three died at once on a
# one-line Python error (TypeError at line 122), losing six asks no one fixed.
MAX_FIXES = 3

SPEC_PROMPT = """\
You are planning the computations for a mathematics request before its answer is written. A \
programmer will write and run the programs from your specifications, and when you write the \
answer the harness will give you their real output. Some asks can be settled only by \
computation: an exact count, an exhaustive search, a classification, a certificate that no \
object exists, a table. Specify a computation for those. Do not specify one for what a short \
proof settles; that goes in the answer.

The programmer is a capable coder but not a mathematician, so each specification must be \
complete on its own:
- every definition the computation needs, restated exactly as the request gives it, in a form \
that can be coded directly (fields with their moduli, how elements are encoded, which objects \
are counted and up to what);
- the method and the tool to use, from what is available: {tools};
- sanity checks with their expected values: small cases you have worked out by hand, or values \
the request states, that the program must reproduce before it computes anything new;
- what to print for each ask: one line starting with its number (for example "ask 12: ..."), \
with the witness, the count, or the solver's verdict and whether its proof was checked.
Each program runs with no network, in an empty folder, for at most {seconds} seconds and \
{memory} MB of memory. Where a size cannot finish, say which smaller size to compute instead.

Write at most {max_programs} specifications. If no ask needs computing, return an empty list.

Reply with JSON only:
{{"reasoning": "<which asks need computing and how>", "programs": [{{"asks": [<ask numbers>], \
"purpose": "<a few words>", "spec": "<the specification>"}}]}}

The asks, quoted from the request:
{asks}

Request:
{request}"""

AGENT_PROMPT = """\
Write one bash script that carries out the specification below exactly. It runs with {tools}, \
with no network, in an empty folder, for at most {seconds} seconds and {memory} MB of memory.

Code every definition as the specification states it. Run every sanity check first, print each \
with its expected and computed value, and stop with exit status 1 if any differs. Then compute \
and print each result on its own line starting with its ask's number. End with exit status 0 \
only when every sanity check passed and the computation finished; any other status otherwise. \
Never change an expected value in the specification to make a check pass.

Reply with JSON only:
{{"script": "<the bash script>"}}

SPECIFICATION (asks {asks}):
{spec}{previous}"""

FIX_PROMPT = """

YOUR PREVIOUS SCRIPT FAILED (exit status {exit_code}{note}). It is reproduced below with the end \
of its output. Find the cause and write the corrected script in full. If a sanity check failed, \
the error is in your code, not in the expected value.

PREVIOUS SCRIPT:
{script}

ITS OUTPUT (the last {chars} characters at most):
{output}"""


class AgentProgram(BaseModel):
    """What the compute tier returns: the script."""

    script: str


class SpecifiedProgram(BaseModel):
    """One computation the premium model specifies for the compute tier."""

    asks: list[int] = Field(default_factory=list)
    purpose: str = ""
    spec: str


class ProgramSpecs(BaseModel):
    """What the premium model returns when the compute tier writes the programs."""

    reasoning: str = ""
    programs: list[SpecifiedProgram] = Field(default_factory=list)


async def _agent_program(client, spec: SpecifiedProgram) -> tuple[dict, list]:
    """The compute tier writes the program, the harness runs it, and on a failure
    the model is shown the output and fixes it, MAX_FIXES times at most."""
    limits = {"tools": tools_sentence(available_tools()),
              "seconds": settings.compute_check_seconds,
              "memory": settings.compute_check_memory_mb}
    asks = ", ".join(str(a) for a in spec.asks) or "none named"
    responses, previous, attempts = [], "", 0
    script, ran = "", None
    for attempts in range(1, MAX_FIXES + 2):
        data, response = await client.chat_json(
            function="compute",
            system_prompt="You write correct, self-checking programs. Reply with JSON only.",
            user_message=AGENT_PROMPT.format(spec=spec.spec, asks=asks, previous=previous,
                                             **limits),
            schema=AgentProgram, temperature=0.0, max_tokens=settings.plan_max_tokens)
        responses.append(response)
        script = AgentProgram.model_validate(data).script
        ran = await run_isolated(script)
        logger.info("Compute agent: asks %s, attempt %d, exit %s", spec.asks, attempts,
                    ran.exit_code)
        # Finished is the exit status, never the output's words (hard rule 2).
        if ran.exit_code == 0:
            break
        previous = FIX_PROMPT.format(
            exit_code=ran.exit_code, note=f": {ran.note}" if ran.note else "",
            script=script, chars=PROGRAM_OUTPUT_CHARS,
            output=(ran.output or "").strip()[-PROGRAM_OUTPUT_CHARS:] or "(no output)")
    return {"asks": spec.asks, "purpose": spec.purpose, "spec": spec.spec,
            "script": script, "attempts": attempts,
            "finished": ran.exit_code == 0, "exit_code": ran.exit_code,
            "output": ran.output, "note": ran.note}, responses


class PlannedProgram(BaseModel):
    """One program the answering model asks the harness to run."""

    asks: list[int] = Field(default_factory=list)
    purpose: str = ""
    script: str


class ProgramPlan(BaseModel):
    """What the answering model returns: its reasoning and the programs."""

    reasoning: str = ""
    programs: list[PlannedProgram] = Field(default_factory=list)


async def run_compute_plan(client, lead, request: str, asks_text: str,
                           max_tokens: int | None = None,
                           agent: bool = False) -> tuple[dict, list]:
    """Ask the answering model for programs, run each, and return the record and the
    responses. With agent (the compute tier set), it specifies them and the compute
    tier writes, runs and fixes each (compute agent, 2026-12-07)."""
    if agent:
        return await _run_specified(client, lead, request, asks_text, max_tokens)
    prompt = COMPUTE_PLAN_PROMPT.format(
        tools=tools_sentence(available_tools()), seconds=settings.compute_check_seconds,
        memory=settings.compute_check_memory_mb, max_programs=MAX_PROGRAMS,
        asks=asks_text, request=request)
    data, response = await lead.run(
        client, prompt, schema=ProgramPlan,
        max_tokens=max_tokens or settings.plan_max_tokens,
        # The same effort the answer is written with (phases.run_implement, run 21).
        reasoning={"effort": TOP_EFFORT} if lead.router_function == "premium" else None,
    )
    plan = ProgramPlan.model_validate(data)
    programs: list[dict[str, Any]] = []
    for planned in plan.programs[:MAX_PROGRAMS]:
        ran = await run_isolated(planned.script)
        logger.info("Compute first: program for asks %s exited %s", planned.asks, ran.exit_code)
        programs.append({
            "asks": planned.asks, "purpose": planned.purpose, "script": planned.script,
            # Finished is the exit status, never the output's words (hard rule 2).
            "finished": ran.exit_code == 0, "exit_code": ran.exit_code,
            "output": ran.output, "note": ran.note,
        })
    return {"skipped": False, "reason": "", "reasoning": plan.reasoning,
            "programs": programs, "dropped": max(0, len(plan.programs) - MAX_PROGRAMS)}, [response]


async def _run_specified(client, lead, request: str, asks_text: str,
                         max_tokens: int | None) -> tuple[dict, list]:
    prompt = SPEC_PROMPT.format(
        tools=tools_sentence(available_tools()), seconds=settings.compute_check_seconds,
        memory=settings.compute_check_memory_mb, max_programs=MAX_PROGRAMS,
        asks=asks_text, request=request)
    data, response = await lead.run(
        client, prompt, schema=ProgramSpecs,
        max_tokens=max_tokens or settings.plan_max_tokens,
        reasoning={"effort": TOP_EFFORT} if lead.router_function == "premium" else None,
    )
    specs = ProgramSpecs.model_validate(data)
    programs, responses = [], [response]
    for spec in specs.programs[:MAX_PROGRAMS]:
        program, made = await _agent_program(client, spec)
        programs.append(program)
        responses.extend(made)
    return {"skipped": False, "reason": "", "reasoning": specs.reasoning,
            "programs": programs, "dropped": max(0, len(specs.programs) - MAX_PROGRAMS)}, responses


def render_computed(verdict) -> str:
    """The block the answer reads: each program, its exit status and its output.

    Empty when nothing ran, so the answer's prompt is byte-identical to what it was."""
    from autornd.models.verdicts import ComputePlanVerdict
    if isinstance(verdict, dict):
        verdict = ComputePlanVerdict.model_validate(verdict)
    programs = list(getattr(verdict, "programs", None) or [])
    if not programs:
        return ""
    parts = [
        "\n\nCOMPUTED RESULTS: before this answer the harness ran the programs you wrote, with no "
        "network, in an empty folder, and their output is reproduced below exactly. Use them as "
        "the computation behind your answer and cite the program; an ask settled by a finished "
        "program's output is answered by a reproducible computation, so include its script in "
        "the summary. A program that did not finish (exit status other than 0) settles nothing "
        "beyond what its output shows: never state a result it did not print."]
    for number, program in enumerate(programs, 1):
        asks = ", ".join(str(a) for a in program.asks) or "none named"
        status = ("finished (exit status 0)" if program.finished else
                  f"did not finish (exit status {program.exit_code}"
                  + (f": {program.note}" if program.note else "") + ")")
        if program.attempts > 1:
            status += f", after {program.attempts} attempts"
        output = (program.output or "").strip()[-PROGRAM_OUTPUT_CHARS:] or "(no output)"
        parts.append(
            f"\nProgram {number} (asks {asks}; {program.purpose or 'no purpose given'}): "
            f"{status}.\nScript:\n{program.script}\nOutput (its last {PROGRAM_OUTPUT_CHARS} "
            f"characters at most):\n{output}")
    return "\n".join(parts)


def render_programs_for_review(verdict) -> str:
    """The programs and their output, for the critical review (check review, 2026-12-07).
    Empty when none ran."""
    from autornd.models.verdicts import ComputePlanVerdict
    if isinstance(verdict, dict):
        verdict = ComputePlanVerdict.model_validate(verdict)
    programs = list(getattr(verdict, "programs", None) or [])
    parts = []
    for number, program in enumerate(programs, 1):
        asks = ", ".join(str(a) for a in program.asks) or "none named"
        status = ("finished (exit status 0)" if program.finished
                  else f"did not finish (exit status {program.exit_code})")
        if program.attempts > 1:
            status += f", after {program.attempts} attempts"
        output = (program.output or "").strip()[-PROGRAM_OUTPUT_CHARS:] or "(no output)"
        parts.append(f"Program {number} (asks {asks}): {status}.\nScript:\n{program.script}\n"
                     f"Output:\n{output}")
    return "\n\n".join(parts)
