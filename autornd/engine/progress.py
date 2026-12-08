"""The progress check in the mathematics loop (owner's ruling of 2026-12-07).

The owner's design, "solve to completion": the premium model answers, the check
model reviews it critically, and a revision follows, round after round, until
the answer is truly green (the review holds and the answer says it is done and
green) or the premium limit is spent. From the second round on, an outside model
on the recompute tier, neither the answering nor the reviewing model, compares
the last two rounds and says whether the answer is improving. When it says no
and names no earlier problem as fixed, the loop stops: money is spent only while
the answer gets better. The decision is read off typed fields, never prose
(hard rule 2), and a wrong "no" is the costly mistake, so a fix it names keeps
the loop going.

The four hours of runs before it are why: the program steps cost time and money
for little, and the review loop fixed real problems on both runs that reached it
(R1 and P31 on kaylab, 2026-12-07).
"""

from __future__ import annotations

import logging

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# The judge's reasoning effort (owner's ruling of 2026-12-08, the serving plan):
# max, the one seat above xhigh. The step-5 judge it replaces asked for xhigh and
# was served by a provider that reported 0 reasoning tokens on all 11 of its
# December calls; at max the judge may reason through about 62,000 of the
# 65,536 tokens below.
JUDGE_EFFORT = "max"

# The judge's output ceiling, reasoning included. Chosen, not measured: the
# check model at the same effort needed 65,536 on R1 (run 5 on kaylab).
PROGRESS_MAX_TOKENS = 65536

PROGRESS_PROMPT = """\
You judge whether a mathematical answer is improving from one round of revision to the next. In \
each round an answer was written to the request below and a reviewer named its problems.

Progress means the later answer fixed at least one earlier problem without breaking what was \
right, or made a real step toward the open asks: a new proof, a corrected definition, a closed \
case. Rewording the same argument, moving a problem elsewhere, or disputing the reviewer without \
changing the mathematics is not progress.

In fixed, list each earlier problem the later answer fixed. In unchanged, list each earlier \
problem still present, however reworded. Then set progress.

Reply with JSON only:
{{"progress": <true or false>, "fixed": ["..."], "unchanged": ["..."]}}

REQUEST:
{request}

ROUND {before} ANSWER:
{answer_before}

ROUND {before} PROBLEMS THE REVIEWER NAMED:
{problems_before}

ROUND {after} ANSWER:
{answer_after}

ROUND {after} PROBLEMS THE REVIEWER NAMED:
{problems_after}"""


class ProgressJudgement(BaseModel):
    """What the judge returns. `progress` is typed, never read from prose."""

    progress: bool
    fixed: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)


def _problems(items: list[str]) -> str:
    return "\n".join(f"- {p}" for p in items) or "- (none named)"


async def judge_progress(client, request: str, before: dict, after: dict) -> tuple[dict, list]:
    """Ask the progress tier, or the recompute tier when that is unset, whether the
    later round improved on the earlier one (the owner, 2026-12-08: the judge's own
    model is a fix for this workflow, and the general recompute samples keep theirs)."""
    data, response = await client.chat_json(
        function=client.progress_function(),
        system_prompt="You judge whether a mathematical answer is improving. Reply with JSON only.",
        user_message=PROGRESS_PROMPT.format(
            request=request, before=before["iteration"], after=after["iteration"],
            answer_before=before["summary"], problems_before=_problems(before["problems"]),
            answer_after=after["summary"], problems_after=_problems(after["problems"])),
        schema=ProgressJudgement,
        temperature=0.0,
        max_tokens=PROGRESS_MAX_TOKENS,
        reasoning={"effort": JUDGE_EFFORT},
    )
    judged = ProgressJudgement.model_validate(data)
    logger.info("Progress check, round %s against %s: progress=%s, %d fixed, %d unchanged",
                after["iteration"], before["iteration"], judged.progress,
                len(judged.fixed), len(judged.unchanged))
    return judged.model_dump(), [response]


def not_finished_cause(implement) -> str:
    """The red cause when the review held but the answer says it is not finished."""
    cause = getattr(implement, "red_cause", None) or "no cause given"
    return ("The critical review found no problem, but your answer says it is not finished "
            f"(done or green is false: {cause}). Finish the open asks, or show why one "
            "cannot be finished.")
