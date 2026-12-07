"""The compute check: a second model tests a mathematics answer by computation.

Owner's ruling, 2026-12-03. Run 11's answer to a hard question carried a misread definition that its
own reasoning and three recompute samples agreed with, and a short program at the next size up showed
at once. So for a mathematics answer a model on the check tier writes a program from the question and
the answer, building every object from the question's own definitions, and the harness runs it.

The program runs with shell privilege and no network: in a new network namespace with only a loopback
(``unshare -rn``), in a fresh temporary folder that is its working and home directory, with a
minimal environment, and under a time, memory, file-size and process cap. Where the namespace cannot
be made the program is not run at all; the check records why. It is off unless the owner sets
COMPUTE_CHECK_ENABLED (G-3), since it runs model-written code on the server.

It sees none of the server's files (audit of 2026-12-06, F2, on the owner's word). The network
namespace hid the network and nothing else: a script could read the server's .env, and its output is
kept in the record and returned by the API. So it also runs in a mount namespace whose root is an
empty tmpfs holding read-only binds of the system's programs and libraries (/usr and its merged
links, a few loader and time files from /etc, four /dev nodes), a /proc of its own process
namespace, and its own folder at /work. The old
root is pivoted away and detached, and the program runs in a second, unmapped user namespace, so it
cannot undo a read-only mount or reach the host's tree. Where that root cannot be built, nothing runs.

The outcome is the program's exit status, never its printed words (hard rule 2): 0 every claim held,
1 a claim failed, 2 nothing could be tested. A failed claim is a caution on the delivery; nothing
blocks or routes on it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from autornd.config import settings

logger = logging.getLogger(__name__)

# The exit statuses the program is told to use. Anything else, a timeout or a
# crash, is "error": the check could not say.
EXIT_HELD, EXIT_FAILED, EXIT_UNTESTABLE = 0, 1, 2
# How much of the program's output the record keeps.
OUTPUT_CHARS = 4000
# The most processes the program may add. Enough for a shell that runs an
# interpreter; not enough for a fork bomb to take the machine. The kernel counts
# the cap against every thread the user already owns (hundreds when this was set,
# 2026-12-03, and a cap of 64 alone stopped the shell from starting python), so
# the cap is what the user owns now plus this many.
MAX_PROCESSES = 64
# The largest file it may write, in megabytes.
MAX_FILE_MB = 64

CHECK_PROMPT = """\
You test a mathematical answer by computation. Below are a question and an answer to it.

Write one bash script that tests the answer's checkable claims: its stated values, formulas and \
constructions, at the sizes the question names and at least one size beyond the smallest. Build \
every object from the QUESTION's own definitions, written out in code, never from the answer's \
restatement of them: an answer can misread a definition, and a test built from its reading would \
agree with it. Then compute what the answer claims and compare.

The script runs with {tools}, with no network, in an empty \
folder, for at most {seconds} seconds. Print what you test and what you find. End with exit status \
0 if every claim you tested held, 1 if any claim failed, 2 if nothing could be tested.

Reply with JSON only:
{{"claims": ["<each claim tested, in a few words>"], "script": "<the bash script>"}}

QUESTION:
{question}

ANSWER:
{answer}"""


# Owner's ruling of 2026-12-06: deterministic mathematics software does the
# computing and the check model only translates claims into a program. The
# programs and Python packages the check is told about are the ones installed
# where the shut-in program can see them (under /usr, read-only), found once per
# server process. With none installed the prompt says what it always said.
MATH_PROGRAMS: tuple[tuple[str, str], ...] = (
    ("gap", "GAP (groups, finite fields, orbits)"),
    ("sage", "SageMath (sage)"),
    ("gp", "PARI/GP (gp)"),
    ("geng", "nauty (geng, shortg, labelg)"),
    ("bliss", "bliss (graph automorphisms and canonical forms)"),
    ("cadical", "the SAT solver cadical"),
    ("kissat", "the SAT solver kissat"),
    ("cryptominisat5", "the SAT solver cryptominisat5"),
    ("drat-trim", "drat-trim (checks a SAT solver's UNSAT proof)"),
    ("minisat", "the SAT solver minisat"),
    ("cbc", "the MILP solver cbc"),
    ("glpsol", "the LP/MILP solver glpsol"),
    ("lean", "Lean 4 (lean, lake)"),
)
MATH_MODULES: tuple[tuple[str, str], ...] = (
    ("numpy", "numpy"),
    ("sympy", "sympy"),
    ("networkx", "networkx"),
    ("pysat", "python-sat (import pysat)"),
    ("pulp", "pulp"),
    ("galois", "galois"),
)
_tools: list[str] | None = None


def available_tools() -> list[str]:
    """The mathematics tools a check program can use here, found once."""
    global _tools
    if _tools is None:
        path = _environment()["PATH"]
        found = [label for name, label in MATH_PROGRAMS if shutil.which(name, path=path)]
        python = shutil.which("python3", path=path)
        if python:
            probe = ("import importlib.util as u\n"
                     + "".join(f"print({m!r}) if u.find_spec({m!r}) else None\n"
                               for m, _ in MATH_MODULES))
            try:
                done = subprocess.run([python, "-I", "-c", probe], capture_output=True,
                                      text=True, timeout=30, env=_environment())
                have = set(done.stdout.split())
            except (OSError, subprocess.SubprocessError):
                have = set()
            found += [f"the Python package {label}" for m, label in MATH_MODULES if m in have]
        _tools = found
    return list(_tools)


def tools_sentence(tools: list[str]) -> str:
    """What the prompt says the script runs with."""
    if not tools:
        return "bash, python3 and the standard library only"
    return ("bash, python3 and its standard library, and these installed mathematics "
            "tools, which do the computing exactly and should be preferred to hand-written "
            "search: " + "; ".join(tools))


def _top_effort() -> str:
    """The top reasoning effort (engine/phases.py, TOP_EFFORT), imported late:
    phases imports this module's neighbours, and this module stays light."""
    from autornd.engine.phases import TOP_EFFORT
    return TOP_EFFORT


class CheckProgram(BaseModel):
    """What the check model returns: the claims it tests and the script that tests them."""

    claims: list[str] = Field(default_factory=list)
    script: str


@dataclass
class Ran:
    """What running the program came to."""

    outcome: str            # "held", "failed", "untestable", "error"
    exit_code: int | None
    output: str
    note: str = ""


_isolation: bool | None = None

# Built inside the new user, network, mount and process namespaces, as their root:
# an empty root of its own, read-only binds of what a bash and python3 program needs,
# the program's folder at /work, a /proc that shows only the program's own processes
# (umount cannot detach the old root without one), a /tmp and a /dev/shm of its own
# (64 MB each, the size of the largest file it may write, so a script that writes a
# helper to /tmp or uses multiprocessing runs as it did with the host's), then
# pivot_root and detach the old root, so the host's tree is not in the namespace at all. The program itself runs in a nested user
# namespace with no mapping, which holds no capability over this mount namespace and
# so cannot remount a read-only bind writable (audit of 2026-12-06, F2).
_SHUT_IN = r"""
set -eu
R="$1"; W="$2"; P="$PATH"; shift 2
PATH="/usr/local/sbin:/usr/sbin:/sbin:$PATH"
mount -t tmpfs -o size=8m,mode=755 tmpfs "$R"
for d in usr bin sbin lib lib32 lib64 libx32; do
  if [ -L "/$d" ]; then ln -s "$(readlink "/$d")" "$R/$d"
  elif [ -d "/$d" ]; then
    mkdir "$R/$d"; mount --rbind "/$d" "$R/$d"; mount -o remount,bind,ro "$R/$d"
  fi
done
mkdir -p "$R/etc" "$R/dev/shm" "$R/work" "$R/tmp" "$R/proc"
mount -t proc proc "$R/proc"
mount -t tmpfs -o size=64m,mode=1777 tmpfs "$R/tmp"
mount -t tmpfs -o size=64m,mode=1777 tmpfs "$R/dev/shm"
for f in ld.so.cache ld.so.conf localtime; do
  if [ -f "/etc/$f" ]; then
    touch "$R/etc/$f"; mount --bind "/etc/$f" "$R/etc/$f"; mount -o remount,bind,ro "$R/etc/$f"
  fi
done
for d in ld.so.conf.d alternatives; do
  if [ -d "/etc/$d" ]; then
    mkdir "$R/etc/$d"; mount --rbind "/etc/$d" "$R/etc/$d"; mount -o remount,bind,ro "$R/etc/$d"
  fi
done
for n in null zero random urandom; do
  touch "$R/dev/$n"; mount --bind "/dev/$n" "$R/dev/$n"
done
mount --bind "$W" "$R/work"
for t in "$@"; do
  mkdir -p "$R$t"; mount --rbind "$t" "$R$t"; mount -o remount,bind,ro "$R$t"
done
cd "$R"
mkdir .old
pivot_root . .old
cd /
umount -l /.old
rmdir /.old
export PATH="$P"
exec unshare -U /bin/bash -c 'cd /work && exec /bin/bash /work/check.sh'
"""


def tool_dirs() -> list[str]:
    """The owner's tool folders (COMPUTE_CHECK_TOOL_DIRS) that may be bound in.

    Only an absolute folder that exists, and none that holds the server's own
    working folder (its .env, the database) or is the root or a home: binding
    one of those would hand the program what the shut-in root exists to hide.
    A folder refused is logged and left out; the rest are kept in order."""
    kept: list[str] = []
    here = Path.cwd().resolve()
    homes = {Path.home().resolve(), Path("/home").resolve(), Path("/").resolve()}
    for raw in (settings.compute_check_tool_dirs or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        folder = Path(raw)
        if not folder.is_absolute() or not folder.is_dir():
            logger.warning("Compute check: tool folder %r is not an absolute folder; left out", raw)
            continue
        folder = folder.resolve()
        if folder in homes or folder == here or folder in here.parents:
            logger.warning("Compute check: tool folder %s would expose the server's files; "
                           "left out", folder)
            continue
        if str(folder) not in kept:
            kept.append(str(folder))
    return kept


def _environment() -> dict[str, str]:
    """All the environment a program gets: nothing of the server's. The tool
    folders' bins come first on PATH, in the order the owner listed them."""
    dirs = tool_dirs()
    bins = [f"{d}/bin" for d in dirs]
    env = {"PATH": ":".join(bins + ["/usr/local/bin", "/usr/bin", "/bin"]),
           "HOME": "/work", "TMPDIR": "/work", "LANG": "C.UTF-8"}
    for d in dirs:
        if Path(d).name == ".elan":
            env["ELAN_HOME"] = d       # HOME is /work, so elan is told where it lives
    return env


def _shut_in_command(root: str, work: str) -> list[str]:
    """The command that runs /work/check.sh shut in: no network, none of the host's
    files but the owner's tool folders, read-only."""
    return ["unshare", "-rnmpf", "--propagation", "private",
            "bash", "-c", _SHUT_IN, "shut-in", root, work, *tool_dirs()]


def isolation_available() -> bool:
    """Can a program be run with no network and none of the host's files here?
    Only then is one run.

    Tried once and remembered: the command can be present and the namespaces still
    refused, as where unprivileged user namespaces are switched off."""
    global _isolation
    if _isolation is None:
        _isolation = False
        if shutil.which("unshare") and shutil.which("bash"):
            try:
                with tempfile.TemporaryDirectory(prefix="autornd-probe-") as folder:
                    root, work = Path(folder) / "root", Path(folder) / "work"
                    root.mkdir()
                    work.mkdir()
                    (work / "check.sh").write_text("exit 0\n", encoding="utf-8")
                    # The same environment a program gets, so the probe cannot
                    # pass on a PATH the run will not have.
                    _isolation = subprocess.run(
                        _shut_in_command(str(root), str(work)), env=_environment(),
                        capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.SubprocessError):
                _isolation = False
    return _isolation


def _processes_owned() -> int:
    """How many tasks this user owns now, read from /proc.

    Threads, not processes: the kernel counts every thread against the cap, and
    a count of processes alone left python unable to start (2026-12-03)."""
    uid, count = os.getuid(), 0
    for entry in os.scandir("/proc"):
        if entry.name.isdigit():
            try:
                if entry.stat().st_uid == uid:
                    count += len(os.listdir(f"/proc/{entry.name}/task"))
            except OSError:
                pass
    return count


def _limits(seconds: int, memory_mb: int):
    """The caps, applied in the child before it runs the program."""
    processes = _processes_owned() + MAX_PROCESSES

    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
        memory = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        size = MAX_FILE_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
        resource.setrlimit(resource.RLIMIT_NPROC, (processes, processes))
        os.setsid()
    return apply


async def run_isolated(script: str, seconds: int | None = None,
                       memory_mb: int | None = None) -> Ran:
    """Run a bash script with no network, in a fresh folder, under the caps."""
    seconds = seconds or settings.compute_check_seconds
    memory_mb = memory_mb or settings.compute_check_memory_mb
    if not isolation_available():
        return Ran("error", None, "",
                   "no network and file isolation can be made here, so nothing was run")
    with tempfile.TemporaryDirectory(prefix="autornd-check-") as folder:
        root, work = Path(folder) / "root", Path(folder) / "work"
        root.mkdir()
        work.mkdir()
        (work / "check.sh").write_text(script, encoding="utf-8")
        env = _environment()
        proc = await asyncio.create_subprocess_exec(
            *_shut_in_command(str(root), str(work)),
            cwd=folder, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            preexec_fn=_limits(seconds, memory_mb))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=seconds + 10)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            await proc.wait()
            return Ran("error", None, "", f"stopped after {seconds} seconds")
    output = out.decode("utf-8", errors="replace")[-OUTPUT_CHARS:]
    code = proc.returncode
    outcome = {EXIT_HELD: "held", EXIT_FAILED: "failed",
               EXIT_UNTESTABLE: "untestable"}.get(code, "error")
    return Ran(outcome, code, output,
               "" if outcome != "error" else f"the program ended with status {code}")


async def run_compute_check(client, question: str, answer: str) -> tuple[dict, list]:
    """Ask the check model for a program, run it, and return the verdict and the response."""
    data, response = await client.chat_json(
        function="check",
        system_prompt="You write programs that test mathematical claims. Reply with JSON only.",
        user_message=CHECK_PROMPT.format(question=question, answer=answer,
                                         seconds=settings.compute_check_seconds,
                                         tools=tools_sentence(available_tools())),
        schema=CheckProgram,
        temperature=0.0,
        # Run 1 on kaylab (2026-12-07): the check model, a reasoning model, spent
        # the default 16,384 tokens thinking about a long answer and returned no
        # text. The plan-sized ceiling is billed only when used.
        max_tokens=settings.compute_check_max_tokens,
        # The owner, 2026-12-07: the check model reasons at its top effort.
        reasoning={"effort": _top_effort()},
    )
    program = CheckProgram.model_validate(data)
    ran = await run_isolated(program.script)
    logger.info("Compute check: %s (exit %s)", ran.outcome, ran.exit_code)
    return {
        "skipped": False, "reason": ran.note,
        "outcome": ran.outcome, "exit_code": ran.exit_code,
        "claims": program.claims, "script": program.script, "output": ran.output,
    }, [response]


# How much of a failed check's output a revision reads. The record keeps
# OUTPUT_CHARS; the revision needs the end, where a failing comparison prints.
FEEDBACK_OUTPUT_CHARS = 3000


def render_check_failure(verdict) -> str:
    """The red cause a failed compute check hands the next round's revision
    (owner's ruling of 2026-12-06, check rounds). It names what was tested and
    shows the program's output, and asks for a correction or a reasoned
    rebuttal: the check model can be wrong too, so the answer may stand by a
    claim, but only with the reason, never by repeating it unproved."""
    claims = "\n".join(f"- {c}" for c in (verdict.claims or [])) or "- (none listed)"
    output = (verdict.output or "").strip()[-FEEDBACK_OUTPUT_CHARS:] or "(no output)"
    return (
        "The compute check failed: a second model built the question's objects from "
        "the question's own definitions, tested these claims of your answer by a "
        "program, and at least one did not hold.\n"
        f"Claims tested:\n{claims}\n"
        f"The program's output (its last {FEEDBACK_OUTPUT_CHARS} characters at most):\n"
        f"{output}\n"
        "Re-examine each claim the output shows failing. Correct the answer where it is "
        "wrong. Where you find the check itself is wrong, say so and show why; do not "
        "repeat a failed claim without that reason.")


# Owner's ruling of 2026-12-07 (check review): where the answer was computed
# first, the check model no longer writes its own program. Run 1 on kaylab
# showed it spending its whole budget re-deriving a long answer, and the
# programs that matter now run before the answer. It reads the completion
# critically instead: the request, the programs' real output, and the answer.
REVIEW_PROMPT = """\
You review a mathematical answer critically before it is delivered. Below are a request, the \
programs the harness ran before the answer was written with their real output, and the answer.

Check four things:
1. Every result the answer states agrees with what a program printed, or with a proof the answer \
gives. A result no finished program printed and no proof supports is a problem.
2. Every ask the answer lists as answered is backed by a finished program's output or a complete \
proof.
3. The answer reads the request's definitions as the request states them: the objects, the \
conditions, what is counted and up to what.
4. Each proof has no gap: no unjustified step, no case left out, no claim assumed that it proves.

List only problems that make a stated result, an answered ask or a proof wrong or unsupported. \
Do not list style, wording or missing extras. Set flawed to true only when you list at least one \
such problem.

Reply with JSON only:
{{"flawed": <true or false>, "problems": [{{"where": "<the ask, result or proof>", \
"problem": "<what is wrong and why>"}}]}}

REQUEST:
{question}

PROGRAMS RUN BEFORE THE ANSWER:
{programs}

ANSWER:
{answer}"""


class ReviewProblem(BaseModel):
    """One problem the review names."""

    where: str = ""
    problem: str


class CheckReview(BaseModel):
    """What the review returns. `flawed` is a typed field, never read from prose."""

    flawed: bool
    problems: list[ReviewProblem] = Field(default_factory=list)


async def run_compute_review(client, question: str, answer: str,
                             programs: str) -> tuple[dict, list]:
    """Ask the check model to review the answer and return the verdict and the response."""
    data, response = await client.chat_json(
        function="check",
        system_prompt="You review mathematical answers critically. Reply with JSON only.",
        user_message=REVIEW_PROMPT.format(question=question, answer=answer,
                                          programs=programs or "(none ran)"),
        schema=CheckReview,
        temperature=0.0,
        max_tokens=settings.compute_check_max_tokens,
        # The owner, 2026-12-07: the check model reasons at its top effort.
        reasoning={"effort": _top_effort()},
    )
    review = CheckReview.model_validate(data)
    # Failed only when it is flawed and names what: a flaw with nothing named
    # gives a revision nothing to correct.
    failed = review.flawed and bool(review.problems)
    logger.info("Compute review: %s (%d problems)", "failed" if failed else "held",
                len(review.problems))
    named = [f"{p.where}: {p.problem}" if p.where else p.problem for p in review.problems]
    return {
        "skipped": False, "reason": "", "mode": "review",
        "outcome": "failed" if failed else "held", "exit_code": None,
        "claims": named, "script": "", "output": "\n".join(f"- {n}" for n in named),
    }, [response]


def render_review_failure(verdict) -> str:
    """The red cause a failed review hands the next round (check rounds, 2026-12-06).
    The reviewer can be wrong too, so the answer may stand by a point with its reason."""
    problems = "\n".join(f"- {c}" for c in (verdict.claims or [])) or "- (none listed)"
    return (
        "The critical review failed: a second model read your answer against the request "
        "and the programs' output and found these problems:\n"
        f"{problems}\n"
        "Correct the answer where a problem is real. Where the reviewer is wrong, say so "
        "and show why; do not repeat a point it disputes without that reason.")
