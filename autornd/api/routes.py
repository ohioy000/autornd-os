"""REST API endpoints for AutoRnD."""

from __future__ import annotations

import asyncio
import difflib
import json
import math
import re
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from autornd.api.auth import _is_local_caller
from autornd.config import settings
from autornd.database import get_session
from autornd.engine.workflow import (
    WorkflowEngine, WorkflowNotOffered, offered_workflows, requested_workflow,
    workflow_path,
)
from autornd.graph import checks
from autornd.models.workflow import CallRecord, PhaseResult, Workflow, WorkflowStatus
from autornd.routing.openrouter import BudgetExceeded, OpenRouterClient
from autornd.routing.pins import tier_model

router = APIRouter(prefix="/api")


def _get_user_id(request: Request) -> int | None:
    return getattr(request.state, "user_id", None)


def _caller_key(request: Request) -> tuple:
    """Who is asking: their account when they have one, else their address."""
    user_id = _get_user_id(request)
    if user_id is not None:
        return ("user", user_id)
    return ("host", (request.client.host if request.client else "") or "")


class _RunGate:
    """Ruling D45 (6): a per-run ceiling bounds one run, not a caller who
    submits many. At most `settings.max_concurrent_runs` API runs in flight at
    once, and never twice the same request text through the same workflow
    from the same caller. Ruling D55 (6) added the workflow: the same request
    run through two workflows, to compare them, is two runs.

    Admission is refused BEFORE a Workflow row exists — a refused submission
    must leave nothing behind — and released when the run it admitted ends,
    whatever way it ends."""

    def __init__(self) -> None:
        self._in_flight: dict[tuple, set[tuple[str, str]]] = {}

    def count(self) -> int:
        return sum(len(runs) for runs in self._in_flight.values())

    def admit(self, caller: tuple, request_text: str,
              workflow: str) -> str | None:
        """None when admitted (and registered); else 'duplicate' or 'cap'."""
        mine = self._in_flight.setdefault(caller, set())
        if (request_text, workflow) in mine:
            return "duplicate"
        if self.count() >= settings.max_concurrent_runs:
            return "cap"
        mine.add((request_text, workflow))
        return None

    def release(self, caller: tuple, request_text: str,
                workflow: str) -> None:
        mine = self._in_flight.get(caller)
        if mine:
            mine.discard((request_text, workflow))
            if not mine:
                self._in_flight.pop(caller, None)


_run_gate = _RunGate()

# Background runs in flight on this server, by workflow id, for the cancel
# endpoint. A run is added when it starts and removed when it ends however.
_running: dict[int, asyncio.Task] = {}


def _admit_run(request: Request, request_text: str, workflow: str) -> tuple:
    """Register an API run with the gate or refuse it with a sentence."""
    caller = _caller_key(request)
    verdict = _run_gate.admit(caller, request_text, workflow)
    if verdict == "duplicate":
        raise HTTPException(
            409,
            "This request is already running through this workflow for this "
            "caller; wait for it to finish or submit different work.")
    if verdict == "cap":
        raise HTTPException(
            429,
            f"At most {settings.max_concurrent_runs} runs are in flight at "
            f"once; wait for one to finish and submit again.")
    return caller


def _bound_client(premium_limit: float | None = None) -> OpenRouterClient:
    """A client for an API run, carrying the run's spend ceiling.

    Every client the API creates — both submit paths and doublecheck — is
    bounded (Ruling D45 (2)), so no call on this endpoint spends past the
    run's ceiling. A caller's premium limit (owner's ruling, 2026-12-03) is
    added to that ceiling: it is money the caller set aside for the premium
    model, on top of what the rest of the run may spend."""
    client = OpenRouterClient()
    client.spend_ceiling = settings.run_spend_ceiling_usd
    client.refuse_unpriced = settings.refuse_unpriced_calls
    if premium_limit is not None:
        client.premium_limit = premium_limit
        client.spend_ceiling = (client.spend_ceiling or 0.0) + premium_limit
    return client


# Ruling D45 (3): runtime settings can only tighten. A ceiling raised at
# runtime raises it for every run in flight, and any caller the middleware
# admits could do it — which is review A's F8. These are the values the
# process started with: a numeric ceiling may be lowered below them and never
# raised above them while the server runs. Non-numeric fields (profiles,
# workflow names, log level) steer nothing spend-shaped and are unchanged.
_STARTUP_VALUES = {
    name: getattr(settings, name) for name in settings.RUNTIME_MUTABLE
}


def _only_tightens(name: str, value) -> bool:
    startup = _STARTUP_VALUES.get(name)
    if isinstance(startup, bool) or not isinstance(startup, (int, float)):
        return True
    return value <= startup


# ── Auth endpoints ──

class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    email: EmailStr
    # NIST SP 800-63B floor. Raise it in your own deployment if you want a
    # stricter policy — the harness shouldn't impose one on downstream users.
    password: str = Field(min_length=8, max_length=256)


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/auth/register", status_code=201)
async def register(body: RegisterRequest, session: AsyncSession = Depends(get_session)):
    from autornd.api.auth import create_token, hash_password
    from autornd.config import settings
    from autornd.models.user import User

    if not settings.registration_enabled:
        raise HTTPException(403, "Registration is disabled")

    existing = await session.execute(
        select(User).where((User.username == body.username) | (User.email == body.email))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, "Username or email already taken")

    user = User(
        username=body.username,
        email=body.email,
        password_hash=await asyncio.to_thread(hash_password, body.password),
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        # Audit of 2026-12-06 (F9): the check above and this insert are two
        # steps, so two registrations of one name at once both passed the check
        # and the second answered 500 from the unique constraint.
        await session.rollback()
        raise HTTPException(409, "Username or email already taken") from None
    await session.refresh(user)

    token = create_token(user.id, user.username)
    return {"data": {"id": user.id, "username": user.username, "token": token}}


_login_throttle = None


def _throttle():
    global _login_throttle
    if _login_throttle is None:
        from autornd.api.auth import LoginThrottle
        _login_throttle = LoginThrottle()
    return _login_throttle


@router.post("/auth/login")
async def login(body: LoginRequest, request: Request,
                session: AsyncSession = Depends(get_session)):
    import time

    from autornd.api.auth import (_NO_ACCOUNT_HASH, create_token, hash_password,
                                  needs_rehash, verify_password)
    from autornd.models.user import User

    key = ((request.client.host if request.client else "") or "", body.username.lower())
    now = time.monotonic()
    wait = _throttle().retry_after(key, now)
    if wait is not None:
        raise HTTPException(
            429, f"Too many failed logins for this account from this address; "
                 f"try again in {wait} seconds.")

    result = await session.execute(select(User).where(User.username == body.username))
    user = result.scalar_one_or_none()
    # An unknown name is checked against a hash no password matches, so it takes
    # as long as a real one (audit of 2026-12-06, F9).
    stored = user.password_hash if user else _NO_ACCOUNT_HASH
    good = await asyncio.to_thread(verify_password, body.password, stored)
    if not user or not good:
        _throttle().failed(key, now)
        raise HTTPException(401, "Invalid username or password")
    _throttle().succeeded(key)
    if needs_rehash(user.password_hash):
        user.password_hash = await asyncio.to_thread(hash_password, body.password)
        await session.commit()

    token = create_token(user.id, user.username)
    return {"data": {"id": user.id, "username": user.username, "token": token}}


@router.get("/auth/me")
async def get_me(request: Request):
    user_id = _get_user_id(request)
    username = getattr(request.state, "username", None)
    if not user_id:
        return {"data": {"id": None, "username": None, "anonymous": True}}
    return {"data": {"id": user_id, "username": username, "anonymous": False}}


# ── Workflow endpoints ──

class WorkflowRequest(BaseModel):
    request: str
    # Owner's ruling, 2026-12-03: the most the caller will spend on the
    # premium model in this run, in USD. Unset, a run that triage sends to a
    # premium role stops after triage and asks for it.
    premium_limit_usd: float | None = Field(default=None, gt=0, le=100)
    # Ruling D55 (1): the name of an offered workflow, as GET
    # /api/workflows/offered lists them. Unset runs the configured default.
    workflow: str | None = None
    # Owner's ruling, 2026-12-04: show this run the answers earlier runs of this
    # exact request reached (docs/run-memory, autornd/engine/run_memory.py).
    build_on_previous: bool = False


def _requested_workflow(body: WorkflowRequest) -> tuple[str, str | None]:
    """The workflow a submission runs: its name for the gate, and its file.

    Called before the gate, so a refused name holds no slot and leaves no row
    (Ruling D45 (6), D55 (3)). A request that names none runs the configured
    default, under that default's name, so naming the default is the same
    run as naming nothing.
    """
    if body.workflow is None:
        return Path(workflow_path()).stem, None
    try:
        path = requested_workflow(body.workflow)
    except WorkflowNotOffered as exc:
        raise HTTPException(422, str(exc)) from None
    return body.workflow, path


class WorkflowSummary(BaseModel):
    id: int
    request: str
    status: str
    error: str | None = None
    risk_level: str | None
    iteration: int
    total_cost: float
    # ARCH-20261002-116 (property 9): the worst case of
    # calls that failed after dispatch, kept apart from
    # booked spend. Additive to the response — a consumer
    # that does not read it is unchanged.
    unreconciled_liability: float = 0.0
    created_at: str
    updated_at: str


class PhaseDetail(BaseModel):
    phase: str
    iteration: int
    verdict: dict
    model_used: str | None
    cost: float
    created_at: str


class WorkflowDetail(WorkflowSummary):
    phases: list[PhaseDetail]
    # Ruling D57 (3): a run that ended without a delivered answer keeps its
    # last one, unendorsed, with its open dissents. None when the run
    # completed or ended before any answer existed.
    candidate: dict | None = None
    # The answer itself, so a caller need not dig it out of the phases: the
    # last implement summary, and only when the run completed. A run that
    # ended any other way has no delivered answer; its draft is `candidate`.
    answer: str | None = None
    # Owner's ruling of 2026-12-05 (three outcomes): beside a delivered answer, the asks it
    # answered, the asks left open, and the lemmas it proved. None when the answer carries none.
    outcome: dict | None = None
    # The recompute vote's last record (Ruling D53), a note beside the
    # answer: flagged, unchecked or agreed. None when no vote ran.
    recompute_vote: dict | None = None
    # Every decision switch the run asked, in order: the switch, what it
    # was asked about, the probability, the model's choice, the switch's
    # mode and the route it gave. A route of `default` means nothing acted
    # on it. Empty when no decision tier is configured.
    decisions: list[dict] = Field(default_factory=list)
    # What each lookup read (Ruling D56): per question, the pages quoted,
    # whether each was fetched and whether its quote was found there.
    sources: list[dict] = Field(default_factory=list)
    # What a reader should know before relying on the answer, in plain
    # sentences: a vote that flagged or compared nothing, a lookup that did
    # not run or read nothing, a figure that is on no page read, two pages
    # that give different figures for one thing, and what the answer itself
    # leaves open: an ask with no result, a part it says it could not answer,
    # an ask it reports as not stated, a text too short to state its results.
    # For people; nothing routes on it.
    cautions: list[str] = Field(default_factory=list)
    # What was checked against a source, in plain sentences (owner's ruling,
    # 2026-11-15): the asks whose figures stand in a passage found on its
    # page. For people; nothing routes on it.
    confirmations: list[str] = Field(default_factory=list)
    # Owner's ruling, 2026-12-03: set when the run stopped to ask for a premium
    # limit — the premium model, its price per output token, and what a long
    # reply costs at it. Submit again with premium_limit_usd. Null otherwise.
    premium_limit_needed: dict | None = None
    # The call record (the serving plan of 2026-12-08, migration 3): every attempt
    # of every model call the run made, oldest first, with the node it was made for,
    # the provider that answered, its tokens and reasoning tokens, its finish reason,
    # its cost and what it came to. Empty for a run made before the record existed.
    calls: list[dict] = Field(default_factory=list)


# A number as an answer states it, its sign, and the word that follows it,
# if any. The sign is read since the final audit of 2026-12-02: -40 degrees
# was confirmed by a page that said 40 degrees. A minus after a letter or a
# digit is a hyphen or a range ("5-10"), not a sign.
_FIGURE = re.compile(r"(?<![\w.])([-\u2212])?(\d+(?:\.\d+)?)(?:[\s-]*([A-Za-z]{3,}))?")
# A comma between digits is a thousands separator only before exactly three
# digits; "1,5 kW" is a decimal comma and is kept, or 15 kW would be read on a
# page that says 1,5 kW (final audit, 2026-12-02).
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")


def _figures(result: dict) -> list[tuple[str, str]]:
    """The numbers one answer result states, each with the start of the word
    after it ("1 year" gives ("1", "year")), from its value and its unit."""
    value = result.get("value")
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, (int, float)):
        # .15g, not g: g keeps six figures, and 1234567 was printed 1.23457e+06
        # and never confirmed (final audit, 2026-12-02).
        value = f"{value:.15g}"
    text = _THOUSANDS.sub("", f"{value} {result.get('unit') or ''}")
    return list(dict.fromkeys(
        (("-" if sign else "") + number, word.casefold())
        for sign, number, word in _FIGURE.findall(text)))


# The word after a number on the page, when it is one.
_NEXT_WORD = re.compile(r"[\s-]*([a-z]{3,})")


def _unit(word: str) -> str | None:
    """The one spelling of a unit `checks` knows, or None for any other word."""
    word = word.casefold()
    return checks._UNIT_ALIASES.get(word) or checks._UNIT_ALIASES.get(word.rstrip("s"))


def _stands(number: str, word: str, found: str) -> bool:
    """Is this number in the found passages, as a whole number?

    A number of two digits or more is taken on its own. A single digit is on
    every page ("5", "(1)"), so it counts only with its word beside it: "1"
    with "year", "5" with "rems".
    """
    if number.startswith("-"):
        # A negative figure stands only beside its own sign on the page.
        whole = rf"(?<![\d.])(?:-|\u2212|minus\s*){re.escape(number[1:])}(?!\d|\.\d)"
    else:
        # A positive one does not stand on a page's negative: a minus not
        # after a digit is a sign there.
        whole = rf"(?<![\d.])(?<!(?<!\d)-)(?<!\u2212){re.escape(number)}(?!\d|\.\d)"
    if len(number) >= 2:
        # A unit on both sides must be the same unit: 25 minutes was confirmed
        # by a page's 25 hours (owner's ruling, 2026-12-02, final audit S5-1).
        # A page that names no unit, or a word that is not a unit, stands as
        # before.
        mine = _unit(word)
        for match in re.finditer(whole, found):
            after = _NEXT_WORD.match(found, match.end())
            theirs = _unit(after.group(1)) if after else None
            if mine is None or theirs is None or theirs == mine:
                return True
        return False
    return bool(word) and re.search(
        whole + rf"[\s-]{{0,3}}{re.escape(word[:4])}", found) is not None


def _handed_on(sources: list[dict], beside_the_point: bool = False,
               ) -> list[tuple[str, str]]:
    """The text a lookup handed on that stands on its page: an address and
    the passage, for every quote found there. A passage quote_answers judged
    beside the point is left out unless asked for. `whole` is the passage
    past the record's first 600 characters, kept since 2026-11-15 because
    the excerpts of the lookup that reads the documents run to twice that."""
    return [(str(quote.get("url") or ""),
             str(quote.get("whole") or quote.get("text") or ""))
            for source in sources for finding in source.get("findings") or []
            for quote in finding.get("quotes") or []
            if isinstance(quote, dict) and quote.get("status") == "found"
            and (beside_the_point or quote.get("answers_question") is not False)]


def _checked_figures(results: object, sources: list[dict],
                     differing: list[dict]) -> tuple[list[int], list[dict]]:
    """The asks whose figures stand in the text handed on, and the figures
    that do not.

    Owner's ruling of 2026-11-15, after the professional baseline: 45 of 45
    answers were right, 38 carried a caution, and the one disagreement the
    vote raised was two samples from memory against the regulator's own
    sentence. An ask is backed when its answer states a number and every
    number it states stands in the found passages (`_stands`). Free and
    deterministic; it reads typed results and quoted text, never the
    answer's prose.

    The owner's plan of 2026-11-15 added the other side. A figure of the
    answer's value that is nowhere in the found passages is named, and an
    ask is not backed when the passages themselves give different figures
    for the thing it states (`_differing`). On the harder professional run
    a wrong 9 hours stood beside a found passage that said 10, and the
    delivery spoke only of quotes in general.

    Between the two a figure is neither confirmed nor named: a single digit
    that is on the page without its word beside it ("8 cumulative hours"
    for an answer of 8 hours, right 3 times of 3 on that run). Being absent
    is read loosely on purpose, by the number's value and with a number
    written as a word counted, so the caution is true of the page. It is
    said only of a value that is one number (`_single_figure`).
    """
    if not isinstance(results, list):
        return [], []
    every = [text for _, text in _handed_on(sources, beside_the_point=True)]
    if not every:
        return [], []  # nothing was read, and the cautions say that once
    found = " ".join(_THOUSANDS.sub("", text) for _, text in
                     _handed_on(sources)).casefold()
    # A passage quote_answers judged beside the point backs nothing, and its
    # numbers are still on a page that was read.
    on_the_pages = {float(token) for text in every
                    for _, numbers, _ in _sentences(text, 0)
                    for token in numbers}
    disputed = {float(number) for d in differing for number in d["figures"]}
    backed: list[int] = []
    # An ask with two results is backed only when both stand: one figure on
    # a page confirmed the ask while the other was on none (final audit,
    # 2026-12-02).
    failed: set[int] = set()
    unconfirmed: dict[int, list[str]] = {}
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("ask"), int):
            continue
        figures = _figures(result)
        if figures and all(_stands(n, w, found) for n, w in figures):
            if not disputed.intersection(float(n) for n, _ in figures):
                backed.append(result["ask"])
            else:
                failed.add(result["ask"])
            continue
        if figures:
            failed.add(result["ask"])
        number = _single_figure(result.get("value"))
        if number is not None and number not in on_the_pages:
            unit = str(result.get("unit") or "").strip()
            unconfirmed.setdefault(result["ask"], []).append(
                f"{number:.15g} {unit if len(unit) <= SHORT_UNIT_CHARS else ''}".strip())
    backed = sorted(set(backed) - failed)
    return backed, [{"ask": ask, "figures": list(dict.fromkeys(figures))}
                    for ask, figures in sorted(unconfirmed.items())
                    if ask not in backed]


# The longest unit a caution prints beside its figure. Longer ones are
# descriptions ("grams of alcohol per 210 L of breath").
SHORT_UNIT_CHARS = 16


def _single_figure(value: object) -> float | None:
    """The one number an answer's value is, or None.

    A value that is a sentence or a list is not read for the caution that a
    figure is on no page. Read off the recorded runs of 2026-11-15: such
    values are mostly citations ("14 CFR 65.91(c)(1)-(5)"), whose numbers a
    page prints after a section sign or not at all, and every caution drawn
    from one stood beside a right answer. Nought is the answer "none",
    which a page states in words.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except ValueError:
        return None
    return number if number and math.isfinite(number) else None


# How the passages are read for figures that differ. A paragraph's own label
# ("(b)(1)", "(2)") and a section's number ("§ 50.19") are not figures of
# the rule; a number written as a word is ("nine consecutive hours", on the
# regulator's own page).
_LABEL = re.compile(r"\((?:[a-z]{1,4}|\d{1,3})\)|§+\s*\d+(?:\.\d+)?")
_SENTENCE = re.compile(r"(?<=[.;:?!])\s+|\n+")
# A line break inside a sentence is the page's layout, not its end: a PDF
# wraps every line. It is read as a space unless the line before ends a
# sentence or the line after opens a paragraph ("(b)", "§ 91.153", "2.").
# Seen on the API walk of 2026-11-16: a right answer of 20 minutes carried
# two cautions, because a PDF's last wrapped line, "to fly after that for
# at least 20 minutes.", read as a sentence of its own and matched the
# airplane's "(1) During the day, to fly after that for at least 30 minutes".
_WRAPPED = re.compile(
    r"(?<![.;:?!])[ \t]*\n\s*(?!\s|\([a-z0-9]{1,4}\)|§|\d{1,3}[.)]\s)", re.I)
# A number joined to a letter is a mark, not a figure: the "F1" of an
# amendment note, the 3 of "O3".
_TOKEN = re.compile(r"(?<![a-z])\d+(?:\.\d+)?(?![a-z])|[a-z]+")
_NUMBER_WORD = {word: str(n) for n, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven "
    "twelve".split())}
# Two sentences state the same thing when this share of their words agree,
# in order. Set on the 283 recorded answers of 2026-11-15 (both professional
# sets, both lookups, and the inspection-authorization request). At 0.8 the
# 2012 and the current edition of one paragraph, which differ by a nine-word
# clause and one figure, are one thing; at 0.9 they are not, and that pair
# is the case this was built for. At 0.7 seven more pairs come in, none of
# them one thing.
SAME_SENTENCE_RATIO = 0.8
SAME_SENTENCE_MIN_WORDS = 8
# And the words right beside the figure that differs must be the same ones.
# On the same answers the ratio alone raised 9 cautions; this leaves 5 and
# drops the 4 that were not one thing: "transmitter power exceeding 1.5 kW
# PEP" beside "transmitter power output exceeding 200 W PEP", two paragraphs
# of one rule, three times, and two test methods' numbers once.
# Repaired 2026-11-16, after the API walk and the three-arm run showed two
# more false kinds (a PDF's wrapped lines, and one section under two
# addresses): on the same 283 answers 3 cautions are left. Two are the case
# this was built for, the flight attendant's 10 hours beside 9. The third
# is false and the rule cannot tell it: "More than 10 hours following 8
# consecutive hours off duty" beside "More than 15 hours following 8
# consecutive hours off-duty", two limits a rule prints in the same words.
SAME_WORDS_BEFORE = 3
SAME_WORDS_AFTER = 2
# The most of a sentence a caution prints.
DIFFERING_SENTENCE_CHARS = 240


def _page(url: str) -> str:
    """One name for a page however its address was written."""
    return re.sub(r"^https?://(?:www\.)?", "", url.strip().casefold()).rstrip("/")


def _sentences(text: str, min_words: int = SAME_SENTENCE_MIN_WORDS,
               ) -> list[tuple[tuple[str, ...], tuple[str, ...], str]]:
    """Each sentence of a passage that states a number: its words with every
    number put aside, the numbers in order, and the sentence as printed."""
    out = []
    for sentence in _SENTENCE.split(_WRAPPED.sub(" ", text)):
        tokens = [_NUMBER_WORD.get(t, t) for t in _TOKEN.findall(
            _LABEL.sub(" ", sentence.casefold().replace(",", "")))]
        numbers = tuple(t for t in tokens if t[0].isdigit())
        words = tuple("#" if t[0].isdigit() else t for t in tokens)
        if numbers and len(words) - len(numbers) >= min_words:
            out.append((words, numbers, " ".join(sentence.split())))
    return out


def _differing(sources: list[dict]) -> list[dict]:
    """Where two pages handed on give different figures for the same thing.

    Measured 2026-11-15 on the harder professional run: the current rule
    said 10 hours, its 2012 edition said 9 in the same sentence, both were
    found on their pages word for word, and the answer took the 9. A passage
    found on its page can be out of date. Two sentences from different pages
    are the same thing when their words agree (SAME_SENTENCE_RATIO), they
    state as many numbers, and exactly one number differs. Free and
    deterministic; it says the pages differ, not which is right.
    """
    pages: dict[str, list] = {}
    for url, text in _handed_on(sources, beside_the_point=True):
        pages.setdefault(_page(url), []).extend(_sentences(text))
    out: list[dict] = []
    seen: set = set()
    names = list(pages)
    # What each page states, word for word and figure for figure. Two pages
    # differ on a sentence only when neither also prints the other's: one
    # section reached under two addresses, or a part that holds both an old
    # section and its successor, prints both, and then the pair is two
    # things on each page and not one thing told two ways. Seen on the
    # three-arm run of 2026-11-15, on one eCFR section under two addresses.
    states = {name: {(words, numbers) for words, numbers, _ in sentences}
              for name, sentences in pages.items()}
    for i, first in enumerate(names):
        for second in names[i + 1:]:
            for words_a, numbers_a, printed in pages[first]:
                for words_b, numbers_b, _ in pages[second]:
                    if ((words_a, numbers_a) in states[second]
                            or (words_b, numbers_b) in states[first]):
                        continue
                    apart = [n for n, (a, b) in enumerate(zip(numbers_a, numbers_b))
                             if float(a) != float(b)]
                    if len(numbers_a) != len(numbers_b) or len(apart) != 1:
                        continue
                    pair = (numbers_a[apart[0]], numbers_b[apart[0]])
                    if frozenset(map(float, pair)) in seen:
                        continue
                    at_a = [k for k, w in enumerate(words_a) if w == "#"][apart[0]]
                    at_b = [k for k, w in enumerate(words_b) if w == "#"][apart[0]]
                    if (words_a[max(0, at_a - SAME_WORDS_BEFORE):at_a]
                            != words_b[max(0, at_b - SAME_WORDS_BEFORE):at_b]
                            or words_a[at_a + 1:at_a + 1 + SAME_WORDS_AFTER]
                            != words_b[at_b + 1:at_b + 1 + SAME_WORDS_AFTER]):
                        continue
                    match = difflib.SequenceMatcher(None, words_a, words_b,
                                                    autojunk=False)
                    if (match.quick_ratio() >= SAME_SENTENCE_RATIO
                            and match.ratio() >= SAME_SENTENCE_RATIO):
                        seen.add(frozenset(map(float, pair)))
                        out.append({"figures": list(pair),
                                    "pages": [first, second],
                                    "sentence": printed})
    return out


def _confirmations(backed: list[int], has_answer: bool) -> list[str]:
    if not has_answer or not backed:
        return []
    asks = ", ".join(map(str, backed))
    return [f"The figures this answer gives for ask {asks} stand in a passage "
            f"found on its page."]


def _settled(verdicts: list[tuple[str, Any]], vote: dict | None,
             sources: list[dict]) -> dict | None:
    """Apply what the live switches settled to the delivery, as labels.

    The owner's ruling of 2026-11-14 on
    docs/reviews/2026-11-13-lookup-quotes.md, where same_meaning said yes
    on 6 of 6 flags the vote raised on right answers for their wording, and
    all 21 confident no's of quote_answers over three runs were right. An
    ask same_meaning cleared is listed in the vote's `cleared`, and the
    vote is `flagged` only if a disagreement is left; what the vote itself
    found stays in `flagged_by_vote` and `disagreements`. A quote that
    quote_answers judged not to answer its question carries
    `answers_question: false`. The stored phase rows are not changed.
    """
    last = next((v for _, v in reversed(verdicts) if isinstance(v, dict)
                 and isinstance(v.get("cleared"), list)
                 and isinstance(v.get("not_answering"), list)), None)
    if last is None:
        return vote
    marks = [(m.get("url"), m.get("passage")) for m in last["not_answering"]
             if isinstance(m, dict)]
    for source in sources:
        for finding in source.get("findings") or []:
            for quote in finding.get("quotes") or []:
                if (isinstance(quote, dict) and quote.get("status") == "found"
                        and (quote.get("url"), quote.get("text")) in marks):
                    quote["answers_question"] = False
    if vote is None or not last["cleared"]:
        return vote
    disagreements = vote.get("disagreements") or []
    cleared = [d.get("ask") for d in disagreements
               if f"ask {d.get('ask')}" in last["cleared"]]
    return dict(vote, cleared=cleared,
                flagged_by_vote=bool(vote.get("flagged")),
                flagged=bool(vote.get("flagged"))
                and len(cleared) < len(disagreements))


def _outcome(verdicts: list[tuple[str, Any]]) -> dict | None:
    """Which asks the answer answered, which it left open, and what it proved.

    Owner's ruling of 2026-12-05: "The output lists which asks were answered and which remain
    open." Read off the last implement verdict's typed fields; None when it asked for neither.
    """
    implement = next((v for name, v in reversed(verdicts)
                      if name == "implement" and isinstance(v, dict)), None)
    if implement is None or ("answered" not in implement and "proved" not in implement):
        return None
    return {
        "answered": [a for a in implement.get("answered") or [] if isinstance(a, dict)],
        "open": [b for b in implement.get("blocked_on") or [] if isinstance(b, dict)],
        "proved": [str(p) for p in implement.get("proved") or []],
    }


def _judged_a_calculation(verdicts: list) -> bool:
    """Did the needs_calculation switch route this request yes? Read as a
    typed field off the switch node's record; any other route, a skipped
    node or no decision tier is no."""
    return any(isinstance(v, dict) and isinstance(v.get("route"), dict)
               and v["route"].get("needs_calculation") == "yes"
               for _, v in verdicts)


def _cautions(vote: dict | None, sources: list[dict],
              has_answer: bool, asks: int = 0,
              unconfirmed: list[dict] | None = None,
              differing: list[dict] | None = None,
              calculation: bool = False) -> list[str]:
    """The cautions beside an answer, read off the typed records.

    Measured live 2026-11-12: a completed run delivered a wrong figure with
    a vote that had compared nothing and no lookup behind it, and nothing in
    the delivery said so short of reading the phase records.

    Rebuilt 2026-11-15 on the owner's plan, around the text handed on: with
    the harness reading the documents, not one of 62 harder-set answers came
    without a caution, 61 of them right, because the cautions counted a
    model's quotes. They now say which figure could not be confirmed, where
    the pages differ, and when nothing was read; they no longer count
    quotes, nor repeat quote_answers' judgement of a passage.
    """
    if not has_answer:
        return []
    out: list[str] = []
    if vote is not None:
        # A vote that could not compare an ask says nothing a found passage
        # has not already settled (owner's ruling, 2026-11-15). A vote that
        # disagrees is said whatever the passages hold: the rule that took a
        # found passage over it never fired on 184 recorded answers, and in
        # its one near case would have silenced a true alarm.
        backed = vote.get("backed_by_source") or []
        cleared = [a for a in vote.get("cleared") or [] if a not in backed]
        if cleared:
            out.append("The recompute vote worded ask "
                       + ", ".join(map(str, cleared))
                       + " differently from this answer; a decision model "
                         "judged the two to say the same thing.")
        if vote.get("flagged"):
            flagged = ", ".join(str(d.get("ask")) for d in
                                vote.get("disagreements") or []
                                if d.get("ask") not in (vote.get("cleared") or []))
            out.append("The recompute vote disagrees with this answer"
                       + (f" on ask {flagged}." if flagged else "."))
        elif vote.get("skipped"):
            # The same rule as for a vote that compared nothing, below. Since
            # the owner's ruling of 2026-11-16 the step is off unless a
            # request needs a calculation, so this would stand beside every
            # answer read from a page.
            if unconfirmed or not _handed_on(sources, beside_the_point=True):
                out.append("The recompute vote did not run, so no figure in "
                           "this answer was recomputed.")
        elif vote.get("unchecked") or not vote.get("checked"):
            # Said only when nothing else checked the answer either: no
            # passage was found on any page, or a figure of the answer is on
            # no page read (owner's ruling, 2026-11-15). Replayed on 283
            # recorded answers it stood beside 71, nearly all right, and was
            # the largest caution left; an answer read from a page that was
            # found does not rest on the vote.
            if unconfirmed or not _handed_on(sources, beside_the_point=True):
                out.append("The recompute vote compared nothing, so no figure "
                           "in this answer was recomputed independently.")
        else:
            open_asks = [a for a in vote.get("no_consensus") or []
                         if a not in backed]
            if open_asks:
                listed = ", ".join(map(str, open_asks))
                out.append(f"The recompute vote reached no majority on ask "
                           f"{listed}; that part of the answer was not compared.")
            open_asks = [a for a in vote.get("not_comparable") or []
                         if a not in backed]
            if open_asks:
                listed = ", ".join(map(str, open_asks))
                out.append(f"The recompute vote could not compare ask {listed}: "
                           f"the answer did not state it as a single value.")
    findings = [f for s in sources for f in s.get("findings") or []]
    if not findings:
        # Not said beside a calculation (owner's ruling, 2026-11-16: "drop
        # the warning completely, since we have changed the objective to
        # just calculate"). Measured that day on tier 2: all 15 calculation
        # answers were right, nothing in them needed looking up, and all 15
        # carried this line (docs/reviews/2026-11-16-needs-calculation.md).
        # It stays beside any other answer no lookup stood behind: that is
        # the case of 2026-11-12, a wrong figure from memory with nothing
        # to say so.
        if not calculation:
            out.append("No lookup ran: figures and citations in this answer "
                       "come from the model's memory and were not checked "
                       "against a source.")
        return out
    quotes = [q for f in findings for q in f.get("quotes") or []]
    if not any(q.get("status") == "found" for q in quotes):
        # Nothing was read. Which of three things happened is said, because
        # each sends the reader somewhere else. Seen twice on the harder
        # professional run: a lookup that quoted nothing was reported as
        # "no page it quoted could be read".
        if not quotes:
            why = "it quoted no passage"
        elif all(q.get("status") == "unfetched" for q in quotes):
            why = "no page it named could be read"
        elif all(q.get("status") == "other_part" for q in quotes):
            # The words were on the page; the page was about another part
            # (final audit, 2026-12-02: this said "not found on its page").
            why = "every passage it found is on a page about another part than the request names"
        else:
            why = "none of its passages was found on its page"
        out.append(f"A lookup ran, but {why}, so nothing in this answer was "
                   f"checked against a source.")
    for d in differing or []:
        out.append(f"Two pages handed on give different figures for the same "
                   f"thing: {d['figures'][0]} on {d['pages'][0]} and "
                   f"{d['figures'][1]} on {d['pages'][1]}. The first reads: "
                   f"\"{d['sentence'][:DIFFERING_SENTENCE_CHARS]}\"")
    for u in unconfirmed or []:
        figures = ", ".join(u["figures"])
        out.append(f"The answer gives {figures} for ask {u['ask']}, and "
                   f"that figure is in none of the passages found on their "
                   f"pages.")
    return out


# The asks that want a typed result: the implement prompt asks for one entry per ask of kind value or
# verdict. A step, a constraint or a format is something to do, not something to state.
RESULT_KINDS = ("value", "verdict")
# The fewest words an answer's text can have, beside typed results, and still be a report. Set on the
# 681 labelled answers of the four runs of 2026-11-17 to 2026-11-23 (docs/reviews/2026-11-23-caution-flaw.md):
# the shortest of the 658 right ones has 70 words; the one answer that was the single word PLACEHOLDER
# had 1, beside two typed results that were right, and shipped with no caution at all.
MIN_ANSWER_WORDS = 30
# The most of an ask's quote, and of the answer's own reason for leaving a part open, a caution prints.
ASK_QUOTE_CHARS = 120
BLOCKED_REASON_CHARS = 240


def _largest_page_searched(verdicts: list[tuple[str, Any]]) -> dict[int, int]:
    """For each ask, the character count of the largest page its proof of absence searched.

    Read off the lookup's stored proofs (typed `ask` and `chars`), never from prose. A proof made on a
    page of a few thousand characters stood beside two wrong "not stated" answers (72 and 1,770
    characters; docs/reviews/2026-11-23-caution-v2-test.md), while the right ones were searched on
    pages of 195 thousand characters and more, so the size is what a reader needs to weigh the claim;
    it is shown, not judged: no cut is made on it here.
    """
    sizes: dict[int, int] = {}
    for name, verdict in verdicts:
        if name != "sources" or not isinstance(verdict, dict):
            continue
        for finding in verdict.get("findings") or []:
            for proof in (finding.get("proofs") or []) if isinstance(finding, dict) else []:
                try:
                    ask, chars = int(proof["ask"]), int(proof["chars"])
                except (KeyError, TypeError, ValueError):
                    continue
                sizes[ask] = max(sizes.get(ask, 0), chars)
    return sizes


def _gaps(verdicts: list[tuple[str, Any]], request: str) -> list[str]:
    """What the answer itself leaves open, read off its typed fields.

    The cautions above read the vote and the pages. These read the answer's own record, which the
    delivery never read: an ask with no typed result and no claim that the document states none, a
    part the answer says it could not answer (a `blocked_on` entry that names no ask is a note the
    run completes on, and nothing showed it), an ask the answer reports as not stated, and a text
    too short to state the results typed beside it. Free and deterministic; no prose is read for any
    of them. An answer that typed no results is not told it left an ask without one: only an answer
    asked for results (answer-and-recompute) has typed any, and an empty list cannot tell the two
    apart.
    """
    implement = next((v for name, v in reversed(verdicts)
                      if name == "implement" and isinstance(v, dict)), None)
    if implement is None:
        return []
    proposals = next((v.get("asks") or [] for name, v in reversed(verdicts)
                      if name == "asks" and isinstance(v, dict)), [])
    anchored = checks.numbered_asks(proposals, request)
    results = implement.get("results")
    results = results if isinstance(results, list) else []
    claims = [c for c in implement.get("not_stated") or [] if c is not None]
    blocked = [b for b in implement.get("blocked_on") or [] if b is not None]
    # When no ask anchored, the whole request is ask 1 (D51 (1)), and the gate
    # accepts a "none stated" claim for it; the caution read only anchored asks
    # and said nothing (final audit, 2026-12-02).
    stated_none = checks.asks_named(
        claims, anchored or [{"number": 1, "quote": request, "kind": ""}])
    out: list[str] = []
    if results:
        answered = checks.asks_named(results, anchored) | stated_none
        open_asks = [ask for ask in anchored
                     if ask["kind"] in RESULT_KINDS and ask["number"] not in answered]
        # A result that names an ask which wants none (a constraint, a format, a step) is a numbering
        # slip, not a missing result: the model counted its results from 1 and not the asks. Each such
        # result stands in for one ask left open, and an answer is told it left asks open only when it
        # left more of them than it had slips. Measured on the 442 fresh answers of 2026-11-23: all six
        # right answers that were told "gives no result for ask N" had a constraint as ask 1 and one
        # result numbered 1 per ask wanted, and every not-right answer told so had fewer results than
        # asks wanted (docs/reviews/2026-11-23-final-tally.md).
        slipped = len(checks.asks_named(
            results, [a for a in anchored if a["kind"] not in RESULT_KINDS]))
        if len(open_asks) > slipped:
            for ask in open_asks:
                out.append(f"The answer gives no result for ask {ask['number']}: "
                           f"\"{ask['quote'][:ASK_QUOTE_CHARS]}\".")
    for entry in blocked:
        why = str((entry.get("why") if isinstance(entry, dict) else "") or "").strip()
        out.append("The answer marks part of the request as one it could not answer"
                   + (f": {why[:BLOCKED_REASON_CHARS]}" if why else "."))
    searched = _largest_page_searched(verdicts)
    for number in sorted(stated_none):
        size = searched.get(number)
        if size is None:
            # No proof of absence was made for this ask: saying a search found
            # none would be false (final audit, 2026-12-02).
            out.append(f"The answer says ask {number} is not stated in the document, and no "
                       f"search of the pages read backs that.")
            continue
        out.append(f"The answer says ask {number} is not stated in the document. The only check "
                   f"behind that is a search of the pages read in full for the words a model "
                   f"listed as the ones such an answer would be printed with, and it found "
                   f"none."
                   + f" The largest page searched for it had {size:,} characters.")
    words = len(str(implement.get("summary") or "").split())
    if results and words < MIN_ANSWER_WORDS:
        out.append(f"The text of this answer is only {words} word{'' if words == 1 else 's'} "
                   f"long, so it may not state the results listed for it.")
    # Owner's ruling, 2026-12-03: a compute check whose program found a claim false
    # (its exit status, never its words) is a caution, never a block.
    check = next((v for name, v in reversed(verdicts)
                  if name == "compute_check" and isinstance(v, dict)), None)
    if check and check.get("outcome") == "failed" and check.get("mode") == "review":
        # Owner's ruling of 2026-12-07 (check review): the review's problems.
        named = "; ".join(str(c) for c in check.get("claims") or [])
        out.append("A second model reviewing this answer against the request "
                   "found problems" + (f": {named}" if named else "")
                   + ". They are in the run's compute_check record.")
    elif check and check.get("outcome") == "failed":
        tested = "; ".join(str(c) for c in check.get("claims") or [])
        out.append("A program written by a second model to test this answer's claims found "
                   "one false" + (f". It tested: {tested}" if tested else "")
                   + ". Its output is in the run's compute_check record.")
    return out


def _summarize(w: Workflow) -> WorkflowSummary:
    return WorkflowSummary(
        id=w.id,
        request=w.request[:200],
        status=w.status.value,
        error=w.error,
        risk_level=w.risk_level,
        iteration=w.iteration,
        total_cost=round(w.total_cost, 4),
        unreconciled_liability=round(w.unreconciled_liability, 4),
        created_at=w.created_at.isoformat(),
        updated_at=w.updated_at.isoformat(),
    )


@router.post("/workflows", status_code=202)
async def submit_workflow(
    body: WorkflowRequest,
    request: Request,
    background: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
):
    # Ruling D45 (6): refused here, before the row exists — a submission that
    # is not admitted must leave nothing behind. Ruling D47: a slot admitted
    # is a slot released — if the commit or the scheduling raises, the gate is
    # restored before the error reaches the caller.
    name, path = _requested_workflow(body)
    caller = _admit_run(request, body.request, name)
    try:
        workflow = Workflow(
            request=body.request,
            status=WorkflowStatus.PENDING,
            user_id=_get_user_id(request),
        )
        session.add(workflow)
        await session.commit()

        background.add_task(_run_workflow_bg, workflow.id, caller,
                            body.request, name, path, body.premium_limit_usd,
                            body.build_on_previous)
    except BaseException:
        _run_gate.release(caller, body.request, name)
        raise

    return {
        "data": _summarize(workflow),
        "meta": {"message": "Workflow queued for execution"},
    }


async def _run_workflow_bg(workflow_id: int, caller: tuple, request_text: str,
                           name: str, path: str | None,
                           premium_limit: float | None = None,
                           build_on_previous: bool = False):
    from autornd.database import async_session

    async def run() -> None:
        async with async_session() as session:
            stmt = select(Workflow).where(Workflow.id == workflow_id)
            result = await session.execute(stmt)
            workflow = result.scalar_one()

            client = _bound_client(premium_limit)
            engine = WorkflowEngine(client, session)
            try:
                # The row the caller was handed is the row the run writes —
                # one submission, one record (ARCH-20261002-109).
                await engine.execute(workflow.request, workflow=workflow,
                                     workflow_file=path,
                                     build_on_previous=build_on_previous)
            finally:
                await client.close()

    # The run is its own task so POST /workflows/{id}/cancel can stop it alone
    # (owner's approval of 2026-12-06). Stopping one run used to mean
    # restarting the server, which ended every run in flight.
    task = asyncio.create_task(run())
    _running[workflow_id] = task
    try:
        await task
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
    finally:
        _running.pop(workflow_id, None)
        _run_gate.release(caller, request_text, name)


@router.post("/workflows/{workflow_id}/cancel")
async def cancel_workflow(
    workflow_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Stop one background run. Its row ends blocked with the cancel reason and
    keeps what it had spent and recorded (the engine's cancel path)."""
    await _load_owned_workflow(workflow_id, request, session)
    task = _running.get(workflow_id)
    if task is None or task.done():
        raise HTTPException(409, "That run is not running on this server")
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=30)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    return {"data": {"id": workflow_id, "cancelled": True}}


@router.post("/workflows/sync")
async def submit_workflow_sync(
    body: WorkflowRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Execute a workflow synchronously and return the full result."""
    name, path = _requested_workflow(body)
    caller = _admit_run(request, body.request, name)

    try:
        workflow = Workflow(
            request=body.request,
            status=WorkflowStatus.PENDING,
            user_id=_get_user_id(request),
        )
        session.add(workflow)
        await session.commit()
    except BaseException:
        _run_gate.release(caller, body.request, name)
        raise

    client = _bound_client(body.premium_limit_usd)
    engine = WorkflowEngine(client, session)
    try:
        workflow = await engine.execute(body.request, workflow=workflow,
                                        workflow_file=path,
                                        build_on_previous=body.build_on_previous)
    finally:
        await client.close()
        _run_gate.release(caller, body.request, name)

    await session.refresh(workflow, ["phases"])
    return {"data": _detail(workflow, await _calls_of(session, workflow.id))}


@router.get("/workflows")
async def list_workflows(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    # A limit of -1 is no limit to SQLite, and any size was taken (final
    # audit, 2026-12-02).
    if not 1 <= limit <= MAX_LIST_LIMIT or offset < 0:
        raise HTTPException(
            422, f"limit must be between 1 and {MAX_LIST_LIMIT}, and offset not below 0.")
    stmt = select(Workflow).order_by(Workflow.created_at.desc())
    user_id = _get_user_id(request)
    if user_id is not None:
        stmt = stmt.where(Workflow.user_id == user_id)
    stmt = stmt.limit(limit).offset(offset)
    result = await session.execute(stmt)
    workflows = result.scalars().all()
    return {
        "data": [_summarize(w) for w in workflows],
        "meta": {"count": len(workflows), "limit": limit, "offset": offset},
    }


@router.get("/workflows/offered")
async def list_offered_workflows():
    """The workflows a request may name, with what each one is (Ruling D55
    (4)). Declared before /workflows/{workflow_id}, so that route is
    unchanged."""
    return {"data": [
        {"name": name, "description": spec.description.strip()}
        for name, spec in offered_workflows().items()]}


async def _load_owned_workflow(
    workflow_id: int, request: Request, session: AsyncSession
) -> Workflow:
    """Load a workflow by id, scoped to the caller when one is authenticated.

    Missing and not-yours both return 404 so ids stay non-enumerable. An id
    the database cannot hold is missing too: it answered 500 with an
    OverflowError (final audit, 2026-12-02).
    """
    if not 1 <= workflow_id <= MAX_ROW_ID:
        raise HTTPException(404, "Workflow not found")
    stmt = (
        select(Workflow)
        .where(Workflow.id == workflow_id)
        .options(selectinload(Workflow.phases))
    )
    user_id = _get_user_id(request)
    if user_id is not None:
        stmt = stmt.where(Workflow.user_id == user_id)
    result = await session.execute(stmt)
    workflow = result.scalar_one_or_none()
    if not workflow:
        raise HTTPException(404, "Workflow not found")
    return workflow


@router.get("/workflows/{workflow_id}")
async def get_workflow(
    workflow_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    workflow = await _load_owned_workflow(workflow_id, request, session)
    return {"data": _detail(workflow, await _calls_of(session, workflow.id))}


async def _calls_of(session: AsyncSession, workflow_id: int) -> list[dict]:
    """The run's call record, oldest first (the serving plan of 2026-12-08): every
    attempt of every model call, with its tokens, its reasoning tokens, the
    provider that answered and what the attempt came to."""
    rows = (await session.execute(
        select(CallRecord).where(CallRecord.workflow_id == workflow_id)
        .order_by(CallRecord.id))).scalars().all()
    return [{
        "phase": r.phase, "tier": r.tier, "model": r.model, "provider": r.provider,
        "prompt_tokens": r.prompt_tokens, "completion_tokens": r.completion_tokens,
        "reasoning_tokens": r.reasoning_tokens, "finish_reason": r.finish_reason,
        "attempt": r.attempt, "cost": round(r.cost or 0.0, 6), "effort": r.effort,
        "outcome": r.outcome,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]


def _detail(w: Workflow, calls: list[dict] | None = None) -> WorkflowDetail:
    phases = sorted(w.phases, key=lambda p: p.created_at)
    candidate = next((json.loads(p.verdict_json) for p in reversed(phases)
                      if p.phase == "candidate"), None)
    verdicts = [(p.phase, json.loads(p.verdict_json)) for p in phases]
    answer = None
    # Owner's ruling of 2026-12-05 (three outcomes): a partial run's answer is delivered too,
    # labelled by the status and by `outcome`, since what it proves is usable.
    if w.status.value in ("completed", "partial"):
        answer = next((v.get("summary") for name, v in reversed(verdicts)
                       if name == "implement" and isinstance(v, dict)), None)
    outcome = _outcome(verdicts) if answer is not None else None
    vote = next((v for name, v in reversed(verdicts)
                 if name == "recompute_vote"), None)
    sources = [v for name, v in verdicts if name == "sources"]
    vote = _settled(verdicts, vote, sources)
    backed: list[int] = []
    unconfirmed: list[dict] = []
    differing: list[dict] = []
    asked = 0
    if answer is not None:
        results = next((v.get("results") for name, v in reversed(verdicts)
                        if name == "implement" and isinstance(v, dict)), None)
        differing = _differing(sources)
        backed, unconfirmed = _checked_figures(results, sources, differing)
        if vote is not None and backed:
            vote = dict(vote, backed_by_source=backed)
        asked = next((len(v.get("asks") or []) for name, v in reversed(verdicts)
                      if name == "asks" and isinstance(v, dict)), 0)
    return WorkflowDetail(
        candidate=candidate,
        answer=answer,
        outcome=outcome,
        recompute_vote=vote,
        decisions=[dict(record, where=v.get("where") or name)
                   for name, v in verdicts
                   if isinstance(v, dict) and isinstance(v.get("records"), list)
                   for record in v["records"] if isinstance(record, dict)
                   and "switch" in record],
        sources=sources,
        cautions=_cautions(vote, sources, answer is not None, asked,
                           unconfirmed, differing,
                           calculation=_judged_a_calculation(verdicts))
        + (_gaps(verdicts, w.request) if answer is not None else []),
        confirmations=_confirmations(backed, answer is not None),
        premium_limit_needed=next((v for phase, v in verdicts
                                   if phase == "premium_limit"), None),
        calls=list(calls or []),
        id=w.id,
        request=w.request,
        status=w.status.value,
        error=w.error,
        risk_level=w.risk_level,
        iteration=w.iteration,
        total_cost=round(w.total_cost, 4),
        unreconciled_liability=round(w.unreconciled_liability, 4),
        created_at=w.created_at.isoformat(),
        updated_at=w.updated_at.isoformat(),
        phases=[
            PhaseDetail(
                phase=p.phase,
                iteration=p.iteration,
                verdict=json.loads(p.verdict_json),
                model_used=p.model_used,
                cost=round(p.cost, 6),
                created_at=p.created_at.isoformat(),
            )
            for p in phases
        ],
    )


@router.get("/workflows/{workflow_id}/doublecheck/estimate")
async def estimate_doublecheck(
    workflow_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    from autornd.config import settings
    premium = tier_model("premium", settings.model_premium)
    if not premium:
        raise HTTPException(404, "Premium model not configured")

    workflow = await _load_owned_workflow(workflow_id, request, session)
    if workflow.status.value not in ("completed", "partial", "escalated", "blocked"):
        raise HTTPException(400, "Workflow is still running")

    payload_chars = len(workflow.request)
    for p in workflow.phases:
        payload_chars += len(p.verdict_json)
    est_tokens = payload_chars // 3
    # Ruling D47 (2): every route that CAN spend passes the run gate. This one
    # makes no call — _estimate_cost is local arithmetic over the catalogue
    # rate — so there is nothing to admit and nothing to count.
    client = OpenRouterClient()
    cost = client._estimate_cost(premium, est_tokens, est_tokens // 2)
    return {"data": {"estimated_cost": round(cost, 4), "model": premium}}


@router.post("/workflows/{workflow_id}/doublecheck")
async def run_doublecheck_endpoint(
    workflow_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    from autornd.config import settings
    from autornd.engine.phases import run_doublecheck
    from autornd.models.verdicts import ImplementVerdict

    if not tier_model("premium", settings.model_premium):
        raise HTTPException(404, "Premium model not configured")

    workflow = await _load_owned_workflow(workflow_id, request, session)
    if workflow.status.value not in ("completed", "partial", "escalated", "blocked"):
        raise HTTPException(400, "Workflow is still running")

    impl_data = None
    for p in sorted(workflow.phases, key=lambda x: x.created_at):
        v = json.loads(p.verdict_json)
        if p.phase == "implement":
            impl_data = v

    # The implement phase's presence proves the workflow produced
    # an answer to doublecheck. The plan is not required —
    # verify-first has none, and Ruling D51 (R-d) took the plan
    # out of the prompt the doublecheck reads, so only the
    # implementation's verdict is constructed.
    if not impl_data:
        raise HTTPException(400, "Workflow missing implement phase")

    # Audit of 2026-12-06 (F12): a stored answer this release's verdict cannot
    # read (a row written by an older release, or a partial record) raised a
    # ValidationError here and answered 500.
    try:
        implement = ImplementVerdict(**impl_data)
    except (ValidationError, TypeError):
        raise HTTPException(
            400, "This run's stored answer cannot be read as an implementation "
                 "verdict, so there is nothing to double check.") from None

    # Ruling D47 (2): the doublecheck can spend, so it passes the same run
    # gate as the submit paths and counts against max_concurrent_runs — no
    # caller multiplies the per-run bounds by calling this many times at once.
    # The dedupe key is the workflow's own request text, under the name
    # "doublecheck" (Ruling D55 (6) keys the gate by workflow too): a second
    # doublecheck of a workflow the caller already has in flight is a
    # duplicate (409).
    caller = _admit_run(request, workflow.request, "doublecheck")
    try:
        client = _bound_client()
        try:
            verdict, response = await run_doublecheck(
                client, workflow.request, implement,
            )
        except BudgetExceeded as exc:
            # Audit of 2026-12-06 (F12): a spend stop answered 500 through the
            # catch-all, and what the stopped call had already booked never
            # reached the run's cost. It is booked, and the caller told why.
            if client.spend:
                workflow.total_cost += client.spend
                await session.commit()
            raise HTTPException(
                400, f"The double check was not run to the end: {exc}") from None
        finally:
            await client.close()

        phase_result = PhaseResult(
            workflow_id=workflow.id,
            phase="doublecheck",
            iteration=1,
            verdict_json=json.dumps(verdict.model_dump()),
            model_used=response.model,
            cost=response.cost,
        )
        session.add(phase_result)
        workflow.total_cost += response.cost
        await session.commit()

        return {
            "data": {
                "verdict": verdict.model_dump(),
                "model": response.model,
                "cost": round(response.cost, 4),
            }
        }
    finally:
        _run_gate.release(caller, workflow.request, "doublecheck")


# ── Settings endpoints ──

SENSITIVE_FIELDS = {"openrouter_api_key", "api_key", "jwt_secret"}
# The largest id a SQLite integer holds, and the most runs one list returns
# (the dashboard asks for 50).
MAX_ROW_ID = 2**63 - 1
MAX_LIST_LIMIT = 200


@router.get("/settings")
async def get_settings():
    from autornd.config import Settings, settings

    data = {}
    for field_name in Settings.model_fields:
        if field_name in ("model_config", "RUNTIME_MUTABLE"):
            continue
        val = getattr(settings, field_name)
        if field_name in SENSITIVE_FIELDS and val:
            # No character of a secret is shown (owner's ruling, 2026-12-02,
            # final audit S6-2): the last four had been, to any signed-in account.
            val = "****"
        elif field_name == "database_url" and val:
            # A database address can carry a password; it was shown whole to
            # any signed-in account (final audit, 2026-12-02).
            val = _without_password(val)
        data[field_name] = val
    return {
        "data": data,
        "meta": {"runtime_mutable": sorted(settings.RUNTIME_MUTABLE)},
    }


def _without_password(url: str) -> str:
    """A database address with any password in it replaced by ***."""
    from sqlalchemy.engine import make_url
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # an address SQLAlchemy cannot read is not shown at all
        return "****"


def _named_profile(name: str):
    """The profile of this name, or a 404 that says so. An unknown name answered
    500 with the server's path in it, and the settings route had already stored
    it (final audit, 2026-12-02)."""
    from autornd.profiles import load_profile
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(404, f"No profile is named {name!r}.")
    try:
        return load_profile(name)
    except FileNotFoundError:
        raise HTTPException(404, f"No profile is named {name!r}.") from None


class SettingsUpdate(BaseModel):
    max_iterations: int | None = None
    escalation_max_tokens: int | None = None
    escalation_recovery_attempts: int | None = None
    autornd_profile: str | None = None
    log_level: str | None = None


@router.put("/settings")
async def update_settings(body: SettingsUpdate, request: Request):
    import logging

    from autornd.config import settings

    # Ruling D45 (3): loopback only. A runtime change applies to every run in
    # flight, so it is not a remote caller's to make.
    if not _is_local_caller(request):
        raise HTTPException(
            403, "Runtime settings are for loopback callers only; change "
                 "them in .env or from this machine.")

    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(
            400, "No settings to update. The settings that can change at "
                 f"runtime are {', '.join(sorted(settings.RUNTIME_MUTABLE))}; "
                 "change any other in .env and restart the server.")

    bad = set(updates) - settings.RUNTIME_MUTABLE
    if bad:
        raise HTTPException(400, f"Cannot change at runtime: {', '.join(sorted(bad))}")

    if "max_iterations" in updates:
        v = updates["max_iterations"]
        if not 1 <= v <= 20:
            raise HTTPException(422, "max_iterations must be between 1 and 20")

    if "log_level" in updates:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if updates["log_level"].upper() not in valid:
            raise HTTPException(422, f"log_level must be one of {sorted(valid)}")
        updates["log_level"] = updates["log_level"].upper()

    # After the validators: an invalid value is still 422. This is the rule
    # itself — Ruling D45 (3): a ceiling may be lowered at runtime and never
    # raised above its startup value, because a raise applies to every run in
    # flight and any caller the middleware admits could make it (review F8).
    # A limit of nought or less is not a tighter limit; it is a broken one
    # (API audit of 2026-11-16: -5 was accepted for a token ceiling).
    not_positive = sorted(
        name for name, value in updates.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        and value <= 0)
    if not_positive:
        raise HTTPException(
            422, f"{', '.join(not_positive)} must be greater than zero.")
    raised = [name for name, value in updates.items()
              if not _only_tightens(name, value)]
    if raised:
        raise HTTPException(
            400,
            "Runtime settings can only tighten; "
            f"{', '.join(sorted(raised))} would be raised above its startup "
            f"value. Change it in .env and restart.")

    profile_changed = False
    profile = None
    if updates.get("autornd_profile") and updates["autornd_profile"] != settings.autornd_profile:
        profile = _named_profile(updates["autornd_profile"])  # before anything is stored
        _refuse_profile_change_mid_run()
    for key, val in updates.items():
        if key == "autornd_profile" and val != settings.autornd_profile:
            profile_changed = True
        setattr(settings, key, val)

    if "log_level" in updates:
        logging.getLogger("autornd").setLevel(updates["log_level"])

    if profile_changed and settings.autornd_profile:
        from autornd.profiles import set_profile
        from autornd.specialists.registry import reload_specialists
        set_profile(profile or _named_profile(settings.autornd_profile))
        reload_specialists()

    return {"data": {"updated": list(updates.keys())}}


@router.get("/health")
async def health():
    from autornd.config import settings
    from autornd.routing.openrouter import get_model_status, serving_policy, unpriced_tiers

    model_status = get_model_status()
    # `None` means the catalogue check itself failed — that is a degraded state,
    # not a healthy one. Only an explicit True counts as verified.
    unverified = [
        fn for fn, st in model_status.items() if st.get("available") is not True
    ]
    return {
        "status": "degraded" if unverified else "ok",
        "unverified_models": unverified,
        "service": "autornd",
        "premium_model": tier_model("premium", settings.model_premium) or None,
        # Ruling D45 (1): the override is reported here and logged at
        # startup, so an open server cannot be mistaken for a closed one.
        "authentication_configured": bool(settings.api_key or settings.jwt_secret),
        "allow_unauthenticated_remote": settings.allow_unauthenticated_remote,
        # The catalogue is public, so the models can read as available with
        # no key to call them with (API audit of 2026-11-16).
        "provider_key_configured": bool(settings.openrouter_api_key.strip()),
        # Audit of 2026-12-06 (F4): the tiers the spend guard is blind for, and
        # whether an API run refuses a call to one rather than making it.
        "unpriced_models": unpriced_tiers(),
        "refuse_unpriced_calls": settings.refuse_unpriced_calls,
        # The serving policy in force and every model exempt from it (owner's
        # rulings of 2026-12-08), named here as the unpriced tiers are, so an
        # exception made for a test is in plain view while it lasts.
        "serving_policy": serving_policy(),
        "models": model_status,
    }


@router.get("/profiles")
async def get_profiles():
    from autornd.profiles import get_profile, list_profiles
    active = get_profile()
    return {
        "data": {
            "active": active.name,
            "available": list_profiles(),
        }
    }


def _refuse_profile_change_mid_run() -> None:
    """Audit of 2026-12-06 (F5), on the owner's word: a profile switch rewrites every
    specialist prompt for every run in flight, so a run measured across one ran half
    on each profile and nothing recorded it. While any API run is in flight the switch
    is refused, and nothing is stored."""
    if _run_gate.count():
        raise HTTPException(
            409, f"{_run_gate.count()} run(s) are in flight, and a profile switch "
                 "would change their prompts part way through. Switch when they "
                 "have finished.")


@router.post("/profiles/{name}")
async def switch_profile(name: str, request: Request):
    from autornd.profiles import set_profile
    from autornd.specialists.registry import reload_specialists

    # Ruling D45 (3): swapping the profile rewrites every specialist prompt
    # for every run in flight — loopback only, like the settings it shadows.
    if not _is_local_caller(request):
        raise HTTPException(
            403, "Switching profiles is for loopback callers only; set "
                 "AUTORND_PROFILE in .env or use this machine.")
    profile = _named_profile(name)
    _refuse_profile_change_mid_run()
    set_profile(profile)
    reload_specialists()
    return {"data": {"active": profile.name}}


@router.get("/knowledge/stats")
async def knowledge_stats():
    from autornd.knowledge.store import get_stats
    return {"data": get_stats()}
