"""OpenRouter client with model routing per function."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import ValidationError

from autornd.config import PINNABLE_TIERS, setting_list, settings
from autornd.routing.pins import active_pin, pinned_order, pins_by_profile, tier_model

logger = logging.getLogger(__name__)

# A 429 here is not our rate: it is OpenRouter's upstream capacity for one
# (model, provider) pair, and the body says "Please retry shortly". Pinned
# tiers run with `allow_fallbacks: False` on purpose (§6.1 — pinning is a
# QUALITY control), so there is nowhere else for the request to go and a
# transient shortage became a dead run. Measured 2026-09-20: the same pin
# 429'd and then completed 90 s later, and a sweep of six servings read as
# six failures when the rotation served the identical model on demand.
#
# Bounded and short, because the pinned tier cannot fall back and the caller
# is holding a scenario clock. Retries bill like any other
# attempt. The same bound and backoff cover the R4 condition
# below — a reply with no choices array — for the same
# reason: both are the serving failing a call a pinned tier
# has nowhere else to send.
#
# Three attempts (6 s of waiting) was set on the 2026-09-20 measurement and
# held until the acceptance run of 2026-11-17: with six processes asking one
# serving at once, 6 of 270 units ended blocked on an upstream 429 after the
# third attempt, and the same six completed when made again minutes later
# (docs/reviews/2026-11-17-acceptance-run.md). Five attempts is 30 s of
# waiting (2, 4, 8, 16). Still bounded, and a 429 is refused before it is
# read, so nothing is billed for the waiting.
#
# 5 -> 7 (2026-11-28, retry wiring): the first hold-out asked again
# (2026-11-24) still lost 3 units to an upstream 429 after the five attempts,
# on the answer seat pinned to one provider with fallbacks off, and all three
# completed when asked again minutes later (the retry check of the same day).
# Seven attempts is 126 s of waiting (2 to 64), still unbilled, and a small
# part of the 1,800 s run budget whose watchdog ends the run cleanly if it
# runs out. The same bound covers the no-choices re-post below.
_RATE_LIMIT_ATTEMPTS = 7
_RATE_LIMIT_BACKOFF_S = 2.0

# The transient-TLS retry (the SSLV3_ALERT_BAD_RECORD_MAC
# repair, ordered in the advisor's review of the 2026-10-05
# delivery PRs): one retry of the post itself. A record-MAC
# alert is a condition of the connection, not a verdict about
# the serving — the same pin answered on retry — so the retry
# is a fresh attempt of the same request. Bounded and short
# for the same reasons as the 429 loop above: the pinned tier
# cannot fall back and the caller holds a scenario clock.
_TRANSIENT_TLS_ATTEMPTS = 2
_TRANSIENT_TLS_BACKOFF_S = 1.0
# A 504 on the answer call: the gateway gave up on the serving and said "The operation was aborted". The
# first hold-out asked again (2026-11-24, docs/reviews/2026-11-24-first-holdout-same-set.md) lost 13 of 126
# units to it, all on the answer model, 11 of them in the third draw and none retried: the unit ended blocked
# with no answer, 1 unit in 10 where the old run had 4 undelivered units in all. Unlike a 429 the attempt may have been
# dispatched and billed, so the retry goes through the same reservation path as the transport retries (the
# failed attempt keeps its own worst case as liability, the retry is re-checked against the ceiling).
# Three attempts was two retries, 2 s and 4 s of waiting: bounded because a pinned tier cannot fall back and
# the caller holds a scenario clock. WHETHER A RETRY WITHIN 6 s IS SERVED was not measured.
#
# 3 attempts at 2 s -> 5 attempts at 15 s (2026-11-28, retry wiring), sized from the same run's records
# (final-runs/firstx, FX-1 and FX-2): the 504s did not come at once but over about 50 minutes, and on one
# invocation the answer call failed in seven units in a row from 03:44 to 03:58 while the other invocation's
# calls to the same pin between them were served. Each 504 arrived 16 to 88 s after the call left. So a retry 2 s
# later lands in the same bad minute; waits of 15, 30, 60 and 120 s (225 s) reach past most of the gaps the run
# shows, though not the middle of a 14-minute one. Worst case about 225 s of waiting and five attempts of up to
# 90 s, under 12 minutes, inside the 1,800 s run budget, whose watchdog ends the run cleanly if it runs out.
# Each failed attempt keeps its worst case as liability, so a full ride costs up to four more answer calls'
# worst case; the spend ceiling is re-checked before every retry. WHETHER THIS RESCUES A LIVE WINDOW is still
# not measured: the next run with a 504 in its log is what says.
_GATEWAY_TIMEOUT_ATTEMPTS = 5
_GATEWAY_TIMEOUT_BACKOFF_S = 15.0
# The reservation holder's marker for a retry whose backoff
# was interrupted before it left this process. Measured
# 2026-10-10 (the advisor's probe): a cancellation landing
# in the backoff used to reach the call site's dispatch
# accounting holding the retry's reservation, which was
# booked as a second failure - an attempt that never left,
# booked as one that did, its worst case counted twice and
# the in-flight count taken once too many. The helper
# releases the retry's reservation and marks the holder
# before the interruption propagates; the call site's
# accounting books nothing for a marked holder (the attempt
# that did leave was booked before the backoff).
_RETRY_NEVER_DISPATCHED: Any = object()

# The node a call is made for, set by the phase runner around each node
# (graph/adapter.py) and read into the call record, so a research, ranker,
# search or reader call is put against the node that made it. None outside a
# node. A context variable, so calls made in parallel each carry their own.
call_phase: ContextVar[str | None] = ContextVar("call_phase", default=None)
# The attempt a chat() call is, set by chat_json around each of its attempts and
# read into the call record. A context variable rather than an argument, so a
# test double that replaces chat() keeps its signature.
call_attempt: ContextVar[int] = ContextVar("call_attempt", default=1)


def _asks_for_reasoning(reasoning: dict[str, Any] | None) -> bool:
    """Whether a call's reasoning option asks the model to reason.

    {"enabled": false} and an effort of "none" do not; an effort, a reasoning
    budget or {"enabled": true} do. No option at all leaves it to the model's
    default, which is not asking."""
    if not isinstance(reasoning, dict) or reasoning.get("enabled") is False:
        return False
    effort = reasoning.get("effort")
    if effort is not None:
        return str(effort).lower() != "none"
    return bool(reasoning.get("max_tokens")) or reasoning.get("enabled") is True


def _effort_of(reasoning: dict[str, Any] | None) -> str | None:
    """What a call's reasoning option asked for, as a short word for the call record."""
    if not isinstance(reasoning, dict):
        return None
    if reasoning.get("enabled") is False:
        return "off"
    if reasoning.get("effort") is not None:
        return str(reasoning["effort"])
    if reasoning.get("max_tokens"):
        return f"{reasoning['max_tokens']} tokens"
    return "on" if reasoning.get("enabled") is True else None


def _hollow(parsed: Any, expect_keys: tuple[str, ...]) -> bool:
    """An empty object, or one that holds none of the keys the call asked for."""
    if not isinstance(parsed, dict):
        return False
    return not parsed or bool(expect_keys) and not any(k in parsed for k in expect_keys)


def _provider_slug(name: str) -> str:
    """A provider's display name as the slug provider.ignore takes ("Google AI
    Studio" is google-ai-studio, "Inference.net" is inference-net), and an order
    entry's provider without its endpoint suffix ("deepinfra/fp8" is deepinfra)."""
    import re

    return re.sub(r"[^a-z0-9]+", "-", name.split("/", 1)[0].lower()).strip("-")


@dataclass
class ModelResponse:
    content: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost: float
    # Why generation stopped, and which upstream served it. Both matter when a
    # reply comes back empty: a reasoning model that spent its whole budget on
    # reasoning returns "length" with no content, which is a very different
    # problem from a provider returning nothing at all.
    finish_reason: str | None = None
    provider: str | None = None
    # Where a search-backed answer came from. Without these a lookup is just
    # another confident assertion, which is the thing it exists to replace.
    citations: list[str] = field(default_factory=list)
    # Tool calls the model requested (arch-20261003-119, arm B's
    # tool loop). Empty unless the call offered tools and the model
    # asked for them; the caller executes the tool and answers with
    # the result on the next call.
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    # The reasoning tokens the reply reports
    # (usage.completion_tokens_details.reasoning_tokens), 0 when it reports
    # none. The serving plan of 2026-12-08: without it no one could see that
    # Together ignored the reasoning setting on every GLM 5.3 and step-5 call
    # in December.
    reasoning_tokens: int = 0
    # This call's row in the client's call record (call_records), so chat_json
    # can say what the attempt came to. None for a response built elsewhere.
    record: dict[str, Any] | None = field(default=None, repr=False, compare=False)



def provider_fallbacks_allowed() -> bool:
    """Whether a pinned tier may fail over beyond its pin.

    Measured 2026-09-26 (probe, committed in the 082 record): the same
    112768-token ask to `z-ai/glm-5` pinned to StreamLake 404s with
    `allow_fallbacks: False` (Context Length filter strips the pin, zero
    candidates remain) and serves first try with `allow_fallbacks: True`
    — through StreamLake itself. The killer was never the ceiling, the
    model, or the provider; it was fallback-off meeting the filter.

    Hard pins stay the default (reproducibility — §6.1 measured why).
    Setting this opens preferred-first failover: the pin is still tried
    first, but the router may serve beyond it instead of 404ing. Who
    answers is recorded per call (`providers_by_function`), so the
    ledger keeps attribution and a failover run reads as one.
    """
    raw = (settings.openrouter_provider_fallbacks or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def provider_order_for(function: str) -> list[str]:
    """Which providers may serve this tier, highest preference first.

    Per tier, because a pin has to be. Tiers run different models and no
    provider serves them all — a global pin of the triage provider would have
    the search tier asking it for a model it does not host, and with fallbacks
    disabled that is a hard failure rather than a slow one. Shipping a global
    pin and advising people to use it was a defect; this is the fix.

    Syntax, comma separated:

        StreamLake                      every tier prefers StreamLake
        triage:StreamLake,search:       triage pinned, search left free
        triage:StreamLake,Together      triage pinned, everything else Together

    A tier named with an empty value is explicitly unpinned, which is how one
    tier opts out of a global default.

    A profile's own pin for the tier (PROFILE_MODELS, autornd/routing/pins.py)
    carries its own serving and is read first: `@vendor` gives [vendor], a pin
    with no provider gives [] and the router decides. The global order above
    was written for the global model, and a provider that does not host the
    pinned one answers 404 under hard pins, so it is not applied. The
    independent call follows the tier that supplies its model (premium when
    that has a model for the profile, else architecture), and so does a tier
    that has no model of its own, whose calls run on the engineering model
    (get_model): they take that model's serving with it. A name that is no
    tier (an arm that names its own serving) is left to the order above. With
    no pin set nothing here changes.
    """
    pinned = pinned_order(_serving_tier(function))
    if pinned is not None:
        return pinned
    return _listed_order(function)


def _serving_tier(function: str) -> str:
    """The tier whose model, and so whose serving, a call with this function runs on.

    One resolution for the provider order (a profile's pin) and the serving policy
    (provider_preferences), so the two cannot drift: the independent call follows
    premium when that has a model, else architecture; a premium role with no premium
    model follows architecture; a tier with no model of its own and no pin follows
    engineering. Any other name, a tier or an arm's own, is itself.
    """
    source = function.lower()
    if source == "independent":
        source = "premium" if tier_model("premium", settings.model_premium) else "architecture"
    elif source == "premium" and not tier_model("premium", settings.model_premium):
        # A premium role with no premium model runs on the architecture model
        # (get_model, owner's ruling of 2026-12-03), so it takes that model's
        # serving. Found 2026-12-03 by the preflight repair: it fell through to
        # the engineering serving below, which need not host the architecture model.
        source = "architecture"
    elif (source in PINNABLE_TIERS and source not in OpenRouterClient.FUNCTION_MODELS
          and active_pin(source) is None):
        source = "engineering"
    return source


def _listed_order(function: str) -> list[str]:
    """OPENROUTER_PROVIDER_ORDER's providers for a call: its own entry, else the general list.

    Read under the call's own function name, as it always was; a profile's pin is
    read first by provider_order_for."""
    raw = (settings.openrouter_provider_order or "").strip()
    if not raw:
        return []

    general: list[str] = []
    per_tier: dict[str, list[str]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            tier, _, provider = entry.partition(":")
            tier, provider = tier.strip().lower(), provider.strip()
            per_tier.setdefault(tier, [])
            if provider:
                per_tier[tier].append(provider)
        else:
            general.append(entry)

    if function.lower() in per_tier:
        return per_tier[function.lower()]
    return general


def policy_exempt_models() -> list[str]:
    """The model ids OPENROUTER_POLICY_EXEMPT names, lower case."""
    return setting_list(settings.openrouter_policy_exempt)


def exemption_warnings() -> list[str]:
    """One warning per model OPENROUTER_POLICY_EXEMPT names, said at server start and in preflight."""
    return [
        f"{model} is exempt from the serving policy's data rules and provider order "
        f"(OPENROUTER_POLICY_EXEMPT): its calls may go to a provider outside the US that "
        f"keeps or trains on the data. The precision floor and require_parameters still "
        f"apply. Remove it from OPENROUTER_POLICY_EXEMPT when its test ends."
        for model in policy_exempt_models()
    ]


def policy_in_force() -> bool:
    """Whether any serving-policy setting is set (OPENROUTER_QUANTIZATIONS and the rest)."""
    return bool(setting_list(settings.openrouter_quantizations)
                or settings.openrouter_require_parameters
                or (settings.openrouter_data_collection or "").strip()
                or setting_list(settings.openrouter_zdr))


def serving_policy() -> dict[str, Any]:
    """The serving policy in force, as the settings give it, for the health report and preflight."""
    return {
        "quantizations": setting_list(settings.openrouter_quantizations),
        "quantizations_skip": setting_list(settings.openrouter_quantizations_skip),
        "require_parameters": bool(settings.openrouter_require_parameters),
        "data_collection": (settings.openrouter_data_collection or "").strip().lower() or None,
        "zdr": setting_list(settings.openrouter_zdr),
        "exempt_models": policy_exempt_models(),
        "provider_order": (settings.openrouter_provider_order or "").strip() or None,
        "allow_fallbacks": provider_fallbacks_allowed(),
    }


def provider_preferences(function: str, model: str | None = None) -> dict[str, Any] | None:
    """The whole provider object a call sends, or None when there is nothing to send.

    The order and allow_fallbacks are what provider_order_for gave before. The owner's
    serving policy of 2026-12-08 adds, from its settings: the precision floor
    (quantizations) unless the call's tier is skipped, require_parameters, the data
    rule (data_collection) and zero retention (zdr) where named. Every request path
    builds its object here (chat, decide, rerank), so a rule reaches every call.

    The tier is _serving_tier's, the one provider_order_for reads a pin under. A model
    OPENROUTER_POLICY_EXEMPT names keeps the floor and require_parameters and loses the
    data rules and OPENROUTER_PROVIDER_ORDER, the US list; a profile's pin is the owner's
    ratified serving for that model (G-2) and stays. With none of the new settings set
    the object is what was sent before, key for key, and None where none was sent.
    """
    tier = _serving_tier(function)
    exempt = bool(model) and model.lower() in policy_exempt_models()
    order = provider_order_for(function)
    if exempt and pinned_order(tier) is None:
        order = []
    preferences: dict[str, Any] = {}
    if order:
        preferences["order"] = order
        preferences["allow_fallbacks"] = provider_fallbacks_allowed()
    floor = setting_list(settings.openrouter_quantizations)
    if floor and tier not in setting_list(settings.openrouter_quantizations_skip):
        preferences["quantizations"] = floor
    if settings.openrouter_require_parameters:
        preferences["require_parameters"] = True
    if not exempt:
        collection = (settings.openrouter_data_collection or "").strip().lower()
        if collection:
            preferences["data_collection"] = collection
        zero_retention = setting_list(settings.openrouter_zdr)
        if "all" in zero_retention or tier in zero_retention:
            preferences["zdr"] = True
    return preferences or None


def _raise_for_status(resp, what: str) -> None:
    """raise_for_status, but keep the half of the error that explains it.

    httpx renders only the status line, and a status code is not a diagnosis. A
    403 here was read as rate limiting and blamed on concurrent runs; the body
    said `Workspace weekly budget of $10.00 exceeded`, which is a different
    problem with a different fix, and it had been discarded at the point of
    raising. One request recovered it. The provider puts the reason in the body
    on every error class it returns — spend ceilings, data-policy refusals,
    unknown models — so the body travels with the exception from here on.
    """
    # Status code rather than `is_success`, so this works against any response
    # object with a status and a body — the test doubles included.
    if resp.status_code < 400:
        return
    detail = ""
    try:
        payload = resp.json()
        error = payload.get("error") or {}
        detail = error.get("message") or resp.text
        # The message is sometimes a category rather than a reason. A 429 reads
        # "Provider returned error", while `metadata.raw` carries the upstream's
        # own sentence — "<model> is temporarily rate-limited upstream. Please
        # retry shortly" — which names the model, says the condition is
        # transient, and is the difference between diagnosing a bad serving and
        # diagnosing a busy one. Measured 2026-09-20: ten 429s across five
        # servings were read as five failing providers because this half of the
        # body was dropped here. Same lesson as the 403 above, one status code
        # along.
        raw = (error.get("metadata") or {}).get("raw")
        if raw and str(raw) not in str(detail):
            detail = f"{detail} — {raw}"
    except Exception:
        detail = resp.text
    raise httpx.HTTPStatusError(
        f"{resp.status_code} from {what}: {str(detail)[:400]}",
        request=resp.request, response=resp,
    )


class BudgetExceeded(RuntimeError):
    """A run asked for more calls or more money than it was allowed."""


# D45 amendment (b): a bound, not a mean. The prompt's worst-case tokens used
# to be estimated as prompt_chars / 4 — a mean, which under-counts on any
# prompt a tokenizer finds expensive and is therefore not a worst case at all.
# A byte-level tokenizer never emits more tokens than bytes, so the prompt's
# UTF-8 byte length IS an upper bound on its tokens.
#
# The allowance covers what the chat template adds around the content strings.
# Measured 2026-10-02 on the wire shape this client sends: the JSON message
# envelope (roles and scaffolding) is 96 bytes for the two-message chat every
# phase sends, 33 bytes per additional message (json.dumps of the messages
# array with content strings excluded). The three chat-template families in
# circulation (ChatML, Llama-3, Mistral) wrap turns in under 64 bytes of
# markers each. 512 bytes is those figures rounded up to a power of two:
# headroom above a bound, and bytes rather than tokens so the bound holds.
CHAT_TEMPLATE_ALLOWANCE_BYTES = 512


def _prompt_bytes(*parts: str) -> int:
    """UTF-8 byte length of a prompt — the token bound described above."""
    return sum(len(p.encode("utf-8")) for p in parts)


class _Reservation:
    """One dispatch's worst case, released only by the call that made it.

    D47's instrument repair of D45 (5): the guard held reservations in a FIFO
    deque and released whatever was oldest when a call reconciled, so
    out-of-order completions moved ANOTHER call's worst case. The advisor's
    case: with A ($0.06) in flight, B ($0.01) completing released A's
    reservation, and a $0.05 call then dispatched and booked $0.111 against a
    $0.10 ceiling. Identity is the fix: a token travels with its call and only
    that call can release it.
    """

    __slots__ = ("worst", "function", "model", "released")

    def __init__(self, worst: float, function: str, model: str) -> None:
        self.worst = worst
        self.function = function
        self.model = model
        self.released = False


def _failure_kind(exc: BaseException) -> str:
    """The kind of failure that made a dispatched call unreconcilable.

    D45 (5) names four: an error status that is not retried, a transport
    error, a timeout, a cancellation. Anything else is recorded under its own
    class name rather than folded into a class it does not belong to
    (convention 26).
    """
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return "error_status"
    if isinstance(exc, httpx.TransportError):
        return "transport_error"
    return type(exc).__name__


def _is_transient_tls_alert(exc: BaseException) -> bool:
    """The transient TLS record-MAC alert, matched by type.

    The fourth sample's failure surfaced as a raw ssl.SSLError
    whose .reason is the alert name — the ssl module sets it, a
    hand-built error does not carry it — and the same alert
    behind httpx would ride in a TransportError's chain instead.
    Matched by type and reason, never by message text (hard
    rule 2): an SSLError with a different reason is a verdict
    about the serving, not a condition of the connection, and
    retrying it would spend the same worst case twice; text that
    merely names the alert is not this condition at all.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (isinstance(current, ssl.SSLError)
                and getattr(current, "reason", None)
                == "SSLV3_ALERT_BAD_RECORD_MAC"):
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_read_error(exc: BaseException) -> bool:
    """A connection that broke while the response was being read, by type.

    Measured live 2026-11-13: an engineering call's connection was reset
    mid-read (``httpx.ReadError``) and, unretried, ended a nine-minute run
    blocked with its lookup already paid for. The same family as the server
    disconnect: a failure of the transport, not a verdict about the serving,
    so it takes the same bounded retries and the same D45 accounting under
    its own counted class. Checked after the TLS alert, which can arrive
    wrapped in this type and keeps its own class.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.ReadError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_server_disconnect(exc: BaseException) -> bool:
    """A server disconnect before any response, matched by type.

    R5 (2026-10-16, the close-out of the smoke re-measurement's
    Q16 block): the serving closed the connection before answering —
    ``httpx.RemoteProtocolError`` — a transport failure, not a
    verdict about the serving, so it joins the retried kinds with
    the transient TLS alert's bounded retries. The smoke's Q16 unit
    blocked on exactly this shape at its first call, unretried.
    Matched by type, never by message text (hard rule 2): the
    message is prose a serving could echo on any error, and an
    httpx error of another class is a different failure with its
    own accounting.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.RemoteProtocolError):
            return True
        current = current.__cause__ or current.__context__
    return False


class SpendGuardRefused(BudgetExceeded):
    """F3: a call whose worst case could not fit the remaining budget was not
    made. Typed, so the record names the tier, model, worst case and what
    remained. The message starts 'stopped at $', the spend-ceiling form the
    eval runner already routes on."""

    def __init__(self, function: str, model: str, worst_case: float,
                 remaining: float, spend: float, ceiling: float) -> None:
        self.function, self.model = function, model
        self.worst_case, self.remaining = worst_case, remaining
        super().__init__(
            f"stopped at ${spend:.4f} before a call (ceiling ${ceiling:.4f}): "
            f"the {function} call to {model} could cost up to "
            f"${worst_case:.4f}, and ${remaining:.4f} remained")


class UnpricedCallRefused(BudgetExceeded):
    """Audit of 2026-12-06 (F4): a call to a model the catalogue does not price was
    not made, because the client was told to refuse blind calls
    (REFUSE_UNPRICED_CALLS). Typed, naming the tier and model, in the spend-stop
    form the other refusals take."""

    def __init__(self, function: str, model: str, spend: float, ceiling: float) -> None:
        self.function, self.model = function, model
        super().__init__(
            f"stopped at ${spend:.4f} before a call (ceiling ${ceiling:.4f}): "
            f"the {function} call to {model} has no catalogue price, so its worst "
            f"case cannot be reserved, and unpriced calls are refused "
            f"(REFUSE_UNPRICED_CALLS)")


class PremiumLimitNeeded(BudgetExceeded):
    """A premium call was about to be made and the caller set no premium limit.

    Owner's ruling, 2026-12-03: the premium model costs several times the other
    seats, and an abstract question can use a long reply, so the harness asks the
    caller for a limit before any premium spend and raises the premium reply's
    room to what that limit buys. A spend stop, so it travels as one: nothing
    swallows it, and the run ends blocked with this sentence. `rate` is the
    model's published price per output token, 0.0 when the catalogue has none."""

    def __init__(self, model: str, rate: float) -> None:
        self.model, self.rate = model, rate
        example = (f" At its published rate a reply of {PREMIUM_EXAMPLE_TOKENS:,} tokens "
                   f"costs about ${rate * PREMIUM_EXAMPLE_TOKENS:.2f}." if rate else "")
        super().__init__(
            f"This request goes to the premium model ({model}), which needs a spend "
            f"limit before it is used.{example} Submit it again with "
            f"premium_limit_usd set to the most you will spend on it.")


# The reply length the premium limit's sentence prices, so a caller can size the
# limit: the length run 6's reasoning model used up without an answer.
PREMIUM_EXAMPLE_TOKENS = 65_536
# The longest premium reply the limit can buy, whatever its size. Chosen, not
# measured: eight times the 65,536 run 6 used up, under every serving's
# advertised ceiling for the premium model of 2026-12-03 (943,718). Raised from
# 262,144 the same day on the owner's ruling ("way more context").
PREMIUM_MAX_REPLY_TOKENS = 524_288
# How a premium limit is split (owner's ruling, 2026-12-03, "favoring reasoning,
# say 60 40"): this share buys the reply and its reasoning, the rest buys context,
# the pages the run's lookups hand on (premium_reading_chars).
PREMIUM_REPLY_SHARE = 0.6
# Characters to a token, for turning the context share into pages. A plain
# estimate; the spend guard prices what is actually sent.
CHARS_PER_TOKEN = 4
# Room kept in the premium model's window for the prompt's own text beside the
# pages and the reply. Chosen, not measured.
PREMIUM_PROMPT_ROOM_TOKENS = 16_384
# A model whose catalogue entry gives no context window is taken to have this
# one, so the pages never outgrow a window nobody stated. Chosen, not measured.
UNKNOWN_CONTEXT_TOKENS = 131_072
# The seats whose prompts carry the pages a run's lookups hand on (the plan, the
# answer, its reviews, judges and recompute samples; graph/adapter.py passes
# them the run's context). The search, ranker and reader seats read pages before
# they are handed on, and are not counted.
SEATS_THAT_READ_PAGES = ("architecture", "engineering", "escalation", "judge",
                         "recompute", "premium")


class MissingProviderKey(RuntimeError):
    """A provider call was about to be made with no key configured."""


class ProviderFailure(RuntimeError):
    """A provider ended the run without producing usable output.

    Raised when every retry for one call consumed its budget and emitted
    nothing — the -071 shape: `finish_reason=length`, the full
    `completion_tokens` spent, `content` empty, three attempts, zero
    verdicts. It is NOT a schema rejection (a reply the truth table could
    not repair) and NOT a parse failure (text that was not JSON): there
    was no reply at all, so there was nothing to validate or parse.
    Carries the serving that produced it, because a tier is not a system
    and "the engineering tier failed" names no one. The message is the
    last attempt's detail, so the terminal that quotes it names the
    provider, the finish reason, and the spent budget.
    """

    def __init__(self, function: str, provider: str | None, detail: str):
        super().__init__(detail)
        self.function = function
        self.provider = provider

    # The serving that produced the failure, for the unit record beside
    # `rejections_by_provider`. Recorded as "provider/model" when both are
    # known — the ledger counts servings, not providers alone — else
    # whichever half is known, else None.
    def serving(self, model: str | None = None) -> str | None:
        if self.provider and model:
            return f"{self.provider}/{model}"
        return self.provider


def _rejection_note(error: Exception) -> str:
    """Tell the next attempt what the last one got wrong.

    Pydantic's message already names the offending value and lists every
    permitted one, which is more than a re-ask conveys and more than a
    hand-written hint would.
    """
    return (
        "\n\nYour previous reply was rejected and must be corrected:\n"
        f"{error}\n"
        "Return only a JSON object. Use only values the schema permits — do not "
        "invent new field values, and do not add fields that are not in the schema."
    )


class OpenRouterClient:
    """Async client that routes requests to the right model via OpenRouter."""

    FUNCTION_MODELS: dict[str, str] = {
        "triage": settings.model_triage,
        "engineering": settings.model_engineering,
        "architecture": settings.model_architecture,
        "escalation": settings.model_escalation,
        "research": settings.model_research,
        "search": settings.model_search,
        **({"ranker": settings.model_ranker} if settings.model_ranker else {}),
        **({"premium": settings.model_premium} if settings.model_premium else {}),
        # Ruling D35: when set, the judge tier serves domain_review/validate/
        # review/rework_review. Dropped when unset so resolve_model falls back to
        # the engineering tier — the prior homogeneous behaviour.
        **({"judge": settings.model_judge} if settings.model_judge else {}),
        # Ruling D53: the recompute tier serves the recompute node's blind
        # samples. Dropped when unset — the node then skips (the adapter
        # reads recompute_model() and records the skip), so a recompute can
        # never silently fall back to the engineering tier.
        **({"recompute": settings.model_recompute}
           if settings.model_recompute else {}),
        # The progress tier (the owner, 2026-12-08): exhaustive_deep's progress
        # judge. Dropped when unset, and the judge then calls the recompute tier
        # as before (progress_function).
        **({"progress": settings.model_progress}
           if settings.model_progress else {}),
        # The decision tier: same optional-tier contract, no fallback.
        **({"decision": settings.model_decision}
           if settings.model_decision else {}),
        # The reader tier (owner's ruling, 2026-11-20): same contract; a
        # lookup reads its long pages with it only when it is set.
        **({"reader": settings.model_reader} if settings.model_reader else {}),
        # The check tier (owner's ruling, 2026-12-03): same contract; the
        # compute check runs only when it is set.
        **({"check": settings.model_check} if settings.model_check else {}),
    }

    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        self.api_key = api_key or settings.openrouter_api_key
        self.base_url = base_url or settings.openrouter_base_url
        self._client: httpx.AsyncClient | None = None

        # Spend and call counts live here, on the one object every request must
        # pass through, because accounting kept anywhere else gets bypassed.
        # It was: the phase runner tallied cost inside run_ai, so research
        # lookups, context expansion and reranking — the three most expensive
        # paths — were free as far as any report was concerned. Eight sectors
        # doing roughly thirty-two search calls self-reported $0.0025.
        self.spend: float = 0.0
        self.calls: int = 0
        self.spend_by_function: dict[str, float] = {}
        self.calls_by_function: dict[str, int] = {}
        # Which upstream actually served each tier. A model id is not a system:
        # the same id served by two providers is two different systems, with
        # different output lengths, latencies, prices and answers. Measured —
        # one triage model moved provider between two runs of the same suite and
        # went from $0.0003 to $0.00001 a call, 70-token replies, and a
        # different risk classification on four sectors. Without this recorded,
        # that looks like a code regression.
        self.providers_by_function: dict[str, set[str]] = {}
        # The model each reply names, per function. A profile's pin changes which model answers a call, and the
        # provider cannot say it did: the model the owner pins and the sibling the global tier runs can both be
        # one provider's, so only the model the reply names shows which one was served. Kept only when the reply
        # names one; a reply that omits it records nothing rather than the id that was asked for.
        self.models_by_function: dict[str, set[str]] = {}
        # Optional budgets, used by experiments. Left unset in production: an
        # abort half-way through a real workflow throws away the work done so
        # far, whereas an experiment that runs away is a thing that has already
        # happened here once — forty minutes and $1.28 for an inconclusive run.
        self.tokens_by_function: dict[str, dict[str, int]] = {}
        # Schema rejections per tier. The retry loop has always logged these at
        # WARNING, but the eval CLI configures no logging, so they reached only
        # the lastResort stderr handler — and of nine recorded runs, three run
        # logs survived long enough to be counted. A rate that can only be
        # measured from a temp file is not an instrument. Counted here, it lands
        # in the JSONL beside the normalisation count it must be read with:
        # a normalisation is a reply the truth table repaired, a rejection is a
        # reply it could not.
        self.rejections_by_function: dict[str, int] = {}
        # And by serving, because a tier is not a system — B4's whole lesson.
        # Asked which serving refused the four verdicts that killed four
        # convergence traces, the per-tier count could only answer "the
        # engineering tier", and the tier's unpinned provider *set* per unit
        # was 4/4 OpenInference against 12/18 of the survivors: proportional,
        # therefore silent. A count attributed to the serving that produced the
        # reply can answer it; a count attributed to the tier never can.
        self.rejections_by_provider: dict[str, int] = {}
        # EVERY retry, by class, so the two counters above can be read as what
        # they are rather than as what they look like.
        #
        # Measured 2026-09-22 on the B17 prohibition run: three retry events in
        # stderr — one JSON parse failure and two empty replies — and both
        # rejection counters EMPTY in the unit record. The counters were right:
        # they are scoped to schema rejections, and none of the three was one.
        # But a reader seeing `rejections_by_tier: {}` beside 23 calls cannot
        # tell "nothing was refused" from "the refusals were a class this does
        # not count", and convention 26 makes that the instrument's defect
        # rather than the reader's error.
        #
        # So this counts all three classes and the record reconciles them:
        # total == attributed + unattributed, with the unattributed classes
        # named. Widening `rejections_by_function` instead would have destroyed
        # the distinction its own comment above exists to preserve — a schema
        # rejection is a reply the truth table could not repair, which an empty
        # reply is not.
        self.retries_by_kind: dict[str, int] = {}
        self.provider_failures: list[dict[str, Any]] = []
        self.call_ceiling: int | None = None
        self.spend_ceiling: float | None = None
        # Audit of 2026-12-06 (F4): refuse, rather than make blind, a call the
        # catalogue cannot price while a ceiling is set. Off unless the caller
        # sets it; the API sets it from REFUSE_UNPRICED_CALLS.
        self.refuse_unpriced: bool = False
        # The caller's premium limit in USD (owner's ruling, 2026-12-03), None
        # until one is given: a premium call is then refused before any spend.
        self.premium_limit: float | None = None
        # F3: calls the pre-call guard could not bound, because the model's
        # rate was not in the loaded catalogue. They were made, and are
        # bounded only by the after-the-call check (convention 28).
        self.spend_guard_blind: list[dict[str, Any]] = []
        # D45 (5), repaired by D47: the guard HOLDS across concurrent calls,
        # failed calls and reranking — and each reservation is IDENTIFIED, so
        # only the call that made one releases it (see _Reservation for the
        # out-of-order case that motivated this). A call that fails after
        # dispatch keeps its own worst case as unreconciled liability for the
        # rest of the run: the money may have been spent (a request that
        # errored server-side can still be billed), so the worst case is
        # counted against the ceiling and recorded with the kind of failure
        # that prevented reconciliation.
        self._reservations: list[_Reservation] = []
        self.reserved: float = 0.0
        self._in_flight: int = 0
        self.unreconciled_liability: float = 0.0
        self.failed_after_dispatch: list[dict[str, Any]] = []
        self._init_call_record()

    def _init_call_record(self) -> None:
        """The serving plan's instruments (2026-12-08), empty.

        Reasoning tokens per tier, beside tokens_by_function. NO_REASONING: a call
        that asked for reasoning and got a reply reporting none, counted by provider
        and by tier and never acted on (the owner decides after a week of runs
        whether it becomes a retry). The calls whose retries ran out on an empty
        object. And the call record itself: one row per attempt of every call, the
        research, ranker, search and reader calls and every failed attempt
        included, kept here until the engine writes it to call_records (migration
        3). A quarter of December's spend sat on no phase row; every call has a row
        now."""
        self.reasoning_tokens_by_function: dict[str, int] = {}
        self.no_reasoning_by_provider: dict[str, int] = {}
        self.no_reasoning_by_function: dict[str, int] = {}
        self.lost_to_empty: list[dict[str, Any]] = []
        self.call_records: list[dict[str, Any]] = []

    def take_call_records(self) -> list[dict[str, Any]]:
        """The call record's rows made since the last take, for the engine to write."""
        taken, self.call_records = self.call_records, []
        return taken

    def _record_call(self, function: str, model: str, *, provider: str | None = None,
                     prompt_tokens: int = 0, completion_tokens: int = 0,
                     reasoning_tokens: int = 0, finish_reason: str | None = None,
                     attempt: int = 1, cost: float = 0.0, effort: str | None = None,
                     outcome: str = "ok") -> dict[str, Any]:
        row = {
            "phase": call_phase.get(), "tier": function, "model": model,
            "provider": provider, "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
            "reasoning_tokens": int(reasoning_tokens or 0),
            "finish_reason": finish_reason, "attempt": attempt,
            "cost": float(cost or 0.0), "effort": effort, "outcome": outcome,
            "created_at": datetime.now(timezone.utc),
        }
        self.call_records.append(row)
        return row

    # NO_REASONING (the serving plan, 2026-12-08): a call asked for reasoning and
    # the reply reported 0 reasoning tokens. Counted, not retried.
    NO_REASONING = "no_reasoning"

    def _note_reasoning(self, function: str, provider: str | None,
                        reasoning: dict[str, Any] | None, reasoning_tokens: int) -> None:
        if reasoning_tokens:
            self.reasoning_tokens_by_function[function] = (
                self.reasoning_tokens_by_function.get(function, 0) + reasoning_tokens)
            return
        if not _asks_for_reasoning(reasoning):
            return
        who = provider or "unknown"
        self.no_reasoning_by_provider[who] = self.no_reasoning_by_provider.get(who, 0) + 1
        self.no_reasoning_by_function[function] = (
            self.no_reasoning_by_function.get(function, 0) + 1)
        logger.warning(
            "%s: %s asked for reasoning (%s) and the reply from %s reports 0 reasoning "
            "tokens — the provider may have ignored the setting",
            self.NO_REASONING, function, _effort_of(reasoning), who)

    def _account(self, function: str, cost: float,
                 provider: str | None = None,
                 prompt_tokens: int = 0, completion_tokens: int = 0,
                 reservation: _Reservation | None = None,
                 model: str | None = None) -> None:
        """Record one billable request. Called for every request, no exceptions.

        Budgets are enforced here rather than by the caller, so a ceiling covers
        research lookups and reranking too. A run that exceeds one has already
        paid for the request in hand — this stops the next one.

        D47: this books cost and releases NOTHING. Releasing belongs to the
        call site that made the reservation (chat/rerank), because a test
        double books cost without ever having guarded — the old FIFO release
        here let such a booking consume another call's reservation.
        """
        self.calls += 1
        self.calls_by_function[function] = self.calls_by_function.get(function, 0) + 1
        if provider:
            self.providers_by_function.setdefault(function, set()).add(provider)
        if model:
            self.models_by_function.setdefault(function, set()).add(model)
        if cost:
            self.spend += cost
            self.spend_by_function[function] = (
                self.spend_by_function.get(function, 0.0) + cost)
        # Tokens per tier, not just money. Cost conflates rate with volume, so a
        # tier that got more expensive cannot be told from one that was handed
        # more to read — which is exactly the question the escalation line
        # raises now that the failure log carries every criterion and finding.
        if prompt_tokens or completion_tokens:
            seen = self.tokens_by_function.setdefault(
                function, {"prompt": 0, "completion": 0})
            seen["prompt"] += prompt_tokens
            seen["completion"] += completion_tokens

        if self.call_ceiling is not None and self.calls > self.call_ceiling:
            raise BudgetExceeded(
                f"stopped at {self.calls} model calls (ceiling {self.call_ceiling}); "
                f"raise max_calls on the scenario if this is expected. "
                f"By tier: {self.calls_by_function}"
            )
        if self.spend_ceiling is not None and self._committed() > self.spend_ceiling:
            raise BudgetExceeded(
                f"stopped at ${self._committed():.4f} (ceiling "
                f"${self.spend_ceiling:.4f}). By tier: "
                f"{ {k: round(v, 4) for k, v in self.spend_by_function.items()} }"
                + (f". Unreconciled liability kept from failed calls: "
                   f"${self.unreconciled_liability:.4f}"
                   if self.unreconciled_liability else "")
            )

    def _committed(self) -> float:
        """What this run is on the hook for: booked spend, plus the worst case
        of every call still in flight, plus the worst case of every call that
        failed after dispatch and could not be reconciled."""
        return self.spend + self.reserved + self.unreconciled_liability

    def _release(self, reservation: _Reservation | None) -> None:
        """The call that made a reservation is the call that releases it.

        D47: by identity, never by order. A call that reserved nothing
        (blind, or no ceiling set) releases nothing — and a test double that
        books cost without guarding never reaches here at all.
        """
        self._in_flight = max(0, self._in_flight - 1)
        if reservation is None or reservation.released:
            return
        reservation.released = True
        self._reservations.remove(reservation)
        self.reserved -= reservation.worst

    def _fail_call(self, function: str, model: str, kind: str,
                   reservation: _Reservation | None) -> None:
        """D45 (5): a call that failed after dispatch keeps its own worst case.

        The request left this process, so the money may have been spent — a
        call that errored server-side can still be billed — and no actual cost
        will ever arrive to replace the estimate. The reservation becomes
        unreconciled liability: counted against the ceiling for the rest of the
        run, and recorded with the kind of failure that made reconciliation
        impossible (error_status, timeout, transport_error, cancelled). The
        reservation is the call's own — a failed call keeps its own worst
        case, never another in-flight call's. A call that never reserved (an
        unrated model) keeps nothing: no worst case was ever computed, and
        inventing one is the guessing the guard exists to avoid; its
        blindness is already recorded.
        """
        self._in_flight = max(0, self._in_flight - 1)
        worst = 0.0
        if reservation is not None and not reservation.released:
            reservation.released = True
            self._reservations.remove(reservation)
            self.reserved -= reservation.worst
            worst = reservation.worst
            self.unreconciled_liability += worst
        self.failed_after_dispatch.append({
            "function": function, "model": model, "kind": kind,
            "worst_case": round(worst, 6),
        })

    def _guard_spend(self, function: str, model: str, prompt_bytes: int,
                     max_tokens: int) -> _Reservation | None:
        """Refuse, before it is made, a call that cannot fit — and reserve it.

        F3 (ARCH-20261001-104): 102's IA run ended at $0.1570 against $0.08
        because one escalation call cost $0.1142 and the ceiling was only
        checked after the call. D45 amendment (b): the prompt side is now a
        bound (UTF-8 bytes plus the template allowance) rather than a mean.
        D45 (5), repaired by D47: the worst case is RESERVED, by identity,
        until the call that made it is reconciled or fails — a reservation
        is released only by the call that made it, never by whichever is
        oldest. The guard is blind — the call is made and the blindness
        recorded, never guessed — in three ways: the model is not in the
        catalogue, the catalogue prices neither side of the call (an absent
        component is unknown, not free), or the entry carries a charge
        the worst case cannot bound (a component priced above the rate
        its side is charged at, or one the bound does not know). A
        per-request charge is part of the bound, added once per call.
        Returns the reservation, or None for a blind call."""
        if self.call_ceiling is not None and (
                self.calls + self._in_flight + 1 > self.call_ceiling):
            # Amendment (c): checked before dispatch, and every in-flight call
            # counts — blind ones included — or a fan-out could start ten calls
            # at the ninth call.
            raise BudgetExceeded(
                f"stopped at {self.calls} model calls with "
                f"{self._in_flight} in flight (ceiling "
                f"{self.call_ceiling}); raise max_calls on the scenario if "
                f"this is expected. By tier: {self.calls_by_function}"
            )
        if self.spend_ceiling is None:
            return None
        rates = _model_pricing.get(model)
        if not rates:
            if self.refuse_unpriced:
                raise UnpricedCallRefused(function, model, self._committed(),
                                          self.spend_ceiling)
            self.spend_guard_blind.append({"function": function, "model": model})
            return None
        prompt_rate, completion_rate = rates
        worst = ((prompt_bytes + CHAT_TEMPLATE_ALLOWANCE_BYTES) * prompt_rate
                 + max_tokens * completion_rate
                 + _model_per_request.get(model, 0.0))
        remaining = self.spend_ceiling - self._committed()
        if worst > remaining:
            raise SpendGuardRefused(function, model, worst, remaining,
                                    self._committed(), self.spend_ceiling)
        reservation = _Reservation(worst, function, model)
        self._reservations.append(reservation)
        self.reserved += worst
        return reservation

    def reset_accounting(self) -> None:
        self.spend = 0.0
        self.spend_guard_blind = []
        self._reservations.clear()
        self.reserved = 0.0
        self._in_flight = 0
        self.unreconciled_liability = 0.0
        self.failed_after_dispatch = []
        self.calls = 0
        self.tokens_by_function = {}
        self.spend_by_function = {}
        self.calls_by_function = {}
        self.providers_by_function = {}
        self.models_by_function = {}
        self.rejections_by_function = {}
        self.rejections_by_provider = {}
        self.retries_by_kind = {}
        # Provider failures that ended a call: one entry per exhausted
        # empty-reply sequence, naming the tier and the serving. Beside
        # `rejections_by_provider`, not inside it — an empty reply is not a
        # schema rejection, and widening that counter would destroy the
        # distinction its own comment exists to preserve.
        self.provider_failures = []
        self._init_call_record()

    # Retry classes. Named constants rather than string literals at the call
    # sites, because the reconciliation below subtracts one from the total and
    # a typo there would silently move events into "unattributed".
    RETRY_SCHEMA_REJECTION = "schema_rejection"
    RETRY_EMPTY_REPLY = "empty_reply"
    RETRY_PARSE_FAILURE = "parse_failure"
    # The transient-TLS retry. Counted so the reconciliation
    # states every retry by class — a retry the record cannot
    # name is a blind spot a reader inherits (convention 26).
    RETRY_TRANSIENT_TLS = "transient_tls"
    # The server-disconnect retry (R5, 2026-10-16): the same
    # counting, for its own class — the reconciliation's
    # by_kind names which transient condition each retry was.
    RETRY_SERVER_DISCONNECT = "server_disconnect"
    # The read-error retry (2026-11-13): a connection reset while the
    # response was being read, counted as its own class.
    RETRY_READ_ERROR = "read_error"
    # The 504 retry (2026-11-24): the gateway aborted the call. Counted as its own class.
    RETRY_GATEWAY_TIMEOUT = "gateway_timeout"
    # The re-post of a reply with no choices array, counted since the final
    # audit of 2026-12-02 found it the one retry that booked nothing.
    RETRY_NO_CHOICES = "no_choices"

    def _count_retry(self, kind: str) -> None:
        self.retries_by_kind[kind] = self.retries_by_kind.get(kind, 0) + 1

    def retry_reconciliation(self) -> dict[str, Any]:
        """Every retry, split into the part the rejection counters explain and the part they do not.

        Convention 28: this states the total BEFORE the breakdown, and the
        unattributed figure is always present — never omitted when it is zero,
        because an absent field and a measured zero are different claims and
        only one of them is evidence.
        """
        total = sum(self.retries_by_kind.values())
        attributed = self.retries_by_kind.get(self.RETRY_SCHEMA_REJECTION, 0)
        unattributed = total - attributed
        return {
            "total": total,
            "attributed": attributed,
            "unattributed": unattributed,
            "by_kind": dict(self.retries_by_kind),
            # Named so a reader of an empty rejection count knows what it
            # excludes without reading this file.
            "excluded_from_rejection_counters": [
                self.RETRY_EMPTY_REPLY, self.RETRY_PARSE_FAILURE,
                self.RETRY_TRANSIENT_TLS,
                self.RETRY_SERVER_DISCONNECT,
                self.RETRY_READ_ERROR,
                self.RETRY_GATEWAY_TIMEOUT],
        }

    async def _post_retrying_transient_faults(
            self, client: httpx.AsyncClient, path: str,
            payload: dict[str, Any], model: str, function: str,
            prompt_bytes: int, max_tokens: int,
            reservation_holder: list[Any]
            ) -> httpx.Response:
        """POST, retrying the connection's transient conditions.

        Three conditions retry, each matched by type: the TLS
        record-MAC alert (a condition of the connection's
        record layer), the server disconnect (R5: the
        serving closed the connection before answering — a
        transport failure, not a verdict about the serving)
        and the read error (2026-11-13: the connection was
        reset while the response was being read).
        The retry is a fresh attempt of the same request.
        Bounded and backed off like the 429 loop above, and
        counted by class, so the record reconciles every
        retry.

        D45: both conditions arrive while the response is
        being read or before it begins, so the generation
        was likely dispatched — the money may have been
        spent. Before the retry leaves, the failed attempt
        keeps its own worst case as unreconciled liability,
        and the retry is re-checked against the remaining
        ceiling — refusing instead of retrying when it does
        not fit. The reservation travels in the holder, not
        the return value: a retried attempt re-reserves,
        and an attempt that raises still leaves the holder
        pointing at the last dispatched attempt's
        reservation, which is the one the call site's
        dispatch accounting books or releases. A backoff
        interrupted before the retry leaves marks the
        holder instead (see _RETRY_NEVER_DISPATCHED):
        the retry's reservation is released and the call
        site's accounting books nothing for it. An
        exhausted condition still raises, and that
        accounting books the last attempt's worst case as
        before.
        `except Exception` on purpose: a cancellation is a
        BaseException and must reach the watchdog's cut
        untried.
        """
        for attempt in range(_TRANSIENT_TLS_ATTEMPTS):
            try:
                if function == "premium":
                    return await client.post(path, json=payload,
                                             timeout=_premium_timeout())
                return await client.post(path, json=payload)
            except Exception as exc:
                if _is_transient_tls_alert(exc):
                    retry_kind = self.RETRY_TRANSIENT_TLS
                    condition = "transient TLS alert"
                elif _is_server_disconnect(exc):
                    retry_kind = self.RETRY_SERVER_DISCONNECT
                    condition = "server disconnect"
                elif _is_read_error(exc):
                    retry_kind = self.RETRY_READ_ERROR
                    condition = "read error"
                else:
                    raise
                if attempt + 1 >= _TRANSIENT_TLS_ATTEMPTS:
                    raise
                self._fail_call(function, model, _failure_kind(exc),
                                reservation_holder[0])
                reservation_holder[0] = self._guard_spend(
                    function, model, prompt_bytes, max_tokens)
                self._in_flight += 1
                self._count_retry(retry_kind)
                delay = _TRANSIENT_TLS_BACKOFF_S * (2 ** attempt)
                logger.warning(
                    "%s (%s) for %s (attempt "
                    "%d/%d) — a condition of the "
                    "connection, retrying in %.1fs",
                    condition, type(exc).__name__, model,
                    attempt + 1,
                    _TRANSIENT_TLS_ATTEMPTS, delay,
                )
                try:
                    await asyncio.sleep(delay)
                except BaseException:
                    # The backoff was interrupted before the
                    # retry left this process, so nothing is
                    # booked for it: the reservation the retry
                    # would have carried is released, the
                    # in-flight count is taken back, and the
                    # holder is marked so the call site's
                    # dispatch accounting books nothing for
                    # the retry - the failure the ledger
                    # carries is the attempt that did leave,
                    # booked above. The interruption itself
                    # (a cancellation, the watchdog's cut)
                    # reaches the caller untried.
                    self._in_flight = max(0, self._in_flight - 1)
                    held = reservation_holder[0]
                    if held is not None and not held.released:
                        held.released = True
                        self._reservations.remove(held)
                        self.reserved -= held.worst
                    reservation_holder[0] = _RETRY_NEVER_DISPATCHED
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _retry_gateway_timeout(
            self, client: httpx.AsyncClient, payload: dict[str, Any],
            model: str, function: str, prompt_bytes: int, max_tokens: int,
            reservation_holder: list[Any], attempt: int) -> httpx.Response:
        """One retry of a call the gateway answered with a 504.

        The failed attempt was dispatched, so it keeps its own worst case as
        unreconciled liability before the retry leaves, and the retry is
        re-checked against what remains (refused, not made, when it does not
        fit), exactly as `_post_retrying_transient_faults` does for a
        transport fault. A backoff interrupted before the retry leaves
        releases the retry's reservation and marks the holder, as there.
        """
        delay = _GATEWAY_TIMEOUT_BACKOFF_S * (2 ** (attempt - 1))
        logger.warning(
            "504 for %s (attempt %d/%d) — the gateway aborted the call, "
            "retrying in %.1fs", model, attempt,
            _GATEWAY_TIMEOUT_ATTEMPTS, delay)
        return await self._retry_dispatched(
            client, payload, model, function, prompt_bytes, max_tokens,
            reservation_holder, delay, self.RETRY_GATEWAY_TIMEOUT)

    async def _retry_dispatched(
            self, client: httpx.AsyncClient, payload: dict[str, Any],
            model: str, function: str, prompt_bytes: int, max_tokens: int,
            reservation_holder: list[Any], delay: float,
            kind: str) -> httpx.Response:
        """A retry of an attempt that was dispatched and failed: the failed
        attempt keeps its worst case, the retry is re-checked against what
        remains, and a backoff interrupted before the retry leaves releases
        the retry's reservation. Shared by the 504 retry and, since the final
        audit of 2026-12-02, the re-post of a reply with no choices array,
        which had re-posted up to six times under one reservation and booked
        only the last attempt."""
        self._fail_call(function, model, "error_status",
                        reservation_holder[0])
        reservation_holder[0] = self._guard_spend(
            function, model, prompt_bytes, max_tokens)
        self._in_flight += 1
        self._count_retry(kind)
        try:
            await asyncio.sleep(delay)
        except BaseException:
            self._in_flight = max(0, self._in_flight - 1)
            held = reservation_holder[0]
            if held is not None and not held.released:
                held.released = True
                self._reservations.remove(held)
                self.reserved -= held.worst
            reservation_holder[0] = _RETRY_NEVER_DISPATCHED
            raise
        return await self._post_retrying_transient_faults(
            client, "/chat/completions", payload, model, function,
            prompt_bytes, max_tokens, reservation_holder)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # With no key the header below is "Bearer " and the transport
            # refuses it as an illegal header value, which says nothing a
            # user can act on (API audit of 2026-11-16).
            if not str(self.api_key or "").strip():
                raise MissingProviderKey(
                    "No provider key is set. Put OPENROUTER_API_KEY in .env "
                    "and restart the server.")
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "HTTP-Referer": "https://github.com/ohioy000/autornd-os",
                    "X-Title": "AutoRnD",
                    "Content-Type": "application/json",
                },
                timeout=120.0,
            )
        return self._client

    def premium_reply_tokens(self, model: str, asked: int) -> int:
        """The room a premium reply gets: what is left of the caller's premium limit buys.

        Owner's rulings, 2026-12-03. No limit: the call is refused before any
        spend (PremiumLimitNeeded). The reply's share of what is left of the
        limit (PREMIUM_REPLY_SHARE, 60 percent; the rest pays for the pages,
        premium_reading_chars): runs 10 and 11 used about 20,000 reply tokens
        of the room half the limit bought. The price: a reply that comes back
        empty has little room left to be written again, and the spend guard
        stops the run. Never below what the node
        asked for, never above PREMIUM_MAX_REPLY_TOKENS; a model with no
        published rate keeps what it asked for.
        """
        rate = self._estimate_cost(model, 0, 1)
        if self.premium_limit is None:
            raise PremiumLimitNeeded(model, rate)
        if rate <= 0:
            return asked
        # What is left of the limit, so a second premium call in the run (a
        # revision) gets the rest rather than being refused by the spend guard.
        left = self.premium_limit - self.spend_by_function.get("premium", 0.0)
        bought = int(PREMIUM_REPLY_SHARE * max(left, 0.0) / rate)
        return max(asked, min(bought, PREMIUM_MAX_REPLY_TOKENS))

    def premium_reading_chars(self, model: str) -> int:
        """How many characters of pages a premium run's lookups may hand on.

        Owner's ruling, 2026-12-03: the context share of the premium limit
        (1 - PREMIUM_REPLY_SHARE) at the model's prompt rate, in tokens, times
        CHARS_PER_TOKEN. Never more than fits: half the smallest window among the
        seats that read them (SEATS_THAT_READ_PAGES), not the premium one alone,
        and the premium window less the reply the limit buys and room for the
        prompt. 0 means read as any other run: no limit, or no prompt rate.
        """
        if self.premium_limit is None:
            return 0
        prompt_rate = _model_pricing.get(model, (0.0, 0.0))[0]
        if prompt_rate <= 0:
            return 0
        bought = (1 - PREMIUM_REPLY_SHARE) * self.premium_limit / prompt_rate
        seats = {self.FUNCTION_MODELS.get(seat) for seat in SEATS_THAT_READ_PAGES}
        windows = [_model_context.get(m, UNKNOWN_CONTEXT_TOKENS) for m in seats | {model} if m]
        reply = self.premium_reply_tokens(model, 0)
        fits = min(min(windows) // 2,
                   _model_context.get(model, UNKNOWN_CONTEXT_TOKENS)
                   - reply - PREMIUM_PROMPT_ROOM_TOKENS)
        return max(0, int(min(bought, fits))) * CHARS_PER_TOKEN

    def needs_premium_limit(self) -> bool:
        """Would a premium call be refused for want of a limit?"""
        return bool(tier_model("premium", settings.model_premium)) and self.premium_limit is None

    def get_model(self, function: str) -> str:
        # The active profile's own pin for the tier is read first (PROFILE_MODELS,
        # autornd/routing/pins.py), and a tier nothing sets falls back to the
        # engineering model that profile reads, its pin included. With no pin set
        # every line below is the expression it was before pins existed.
        engineering = tier_model("engineering", settings.model_engineering)
        if function == "independent":
            return self.independent_model() or engineering
        if function == "premium":
            # A role on the premium tier (the Applied Mathematician, owner's
            # ruling of 2026-12-03) runs on the architecture model where no
            # premium model is set, as the independent pass does: the next
            # strongest seat, never silently the engineering one.
            return (tier_model("premium", settings.model_premium)
                    or tier_model("architecture", settings.model_architecture) or engineering)
        pin = active_pin(function)
        if pin:
            return pin.model
        return self.FUNCTION_MODELS.get(function, engineering)

    def independent_model(self) -> str | None:
        """A model for the independent pass, or None if there isn't an honest one.

        The premium tier when configured, otherwise the architecture tier —
        already configured, and a different family from the engineering tier
        that produces the work and its reviews.

        None when the resolution lands on the engineering model, because a
        review by the model under review is not a second opinion. This is not
        hypothetical: `premium` is dropped from FUNCTION_MODELS when unset, and
        the lookup then falls back to engineering, so the "independent" check
        would quietly have been the same model all along.
        """
        # Derived from the models the active profile reads, pins included: a
        # profile that pins its engineering model to the architecture model has
        # no honest second opinion, and one that pins a premium model has one.
        candidate = (tier_model("premium", settings.model_premium)
                     or tier_model("architecture", settings.model_architecture))
        if not candidate or candidate == tier_model("engineering", settings.model_engineering):
            return None
        return candidate

    def check_model(self) -> str | None:
        """The check tier's model, or None when it is not configured.

        No fallback, as recompute_model has none: a check written by the model
        that wrote the answer is not the second reading the owner ruled for
        (2026-12-03). A pin on this tier for the active profile turns it on.
        """
        return tier_model("check", self.FUNCTION_MODELS.get("check"))

    def recompute_model(self) -> str | None:
        """The recompute tier's model, or None when it is not configured.

        Ruling D53: the recompute node's own skip test. The tier is
        optional like the premium tier; unset means the node skips and
        records the skip — a recompute that fell back to the engineering
        tier would not be blind to nothing in particular, but it would
        silently run on the model that produced the answer, which is
        not what the vote measures.

        A pin on this tier for the active profile turns it on for that profile.
        """
        return tier_model("recompute", self.FUNCTION_MODELS.get("recompute"))

    def progress_model(self) -> str | None:
        """The progress tier's model, or None when it is not configured.

        The owner, 2026-12-08: the progress judge's new model was a fix for the
        mathematics workflow, not for the whole harness. The judge ran on the
        recompute tier, so naming the new model there put the general recompute
        samples on it too, and it is the model that writes the general answers.
        Unset, the judge runs on the recompute tier as it always has.

        A pin on this tier for the active profile turns it on for that profile.
        """
        return tier_model("progress", self.FUNCTION_MODELS.get("progress"))

    def progress_function(self) -> str:
        """The function the progress judge calls: its own tier when that has a
        model, else the recompute tier, so with MODEL_PROGRESS unset every call,
        pin and record is what it was."""
        return "progress" if self.progress_model() else "recompute"

    def decision_model(self) -> str | None:
        """The decision tier's model, or None when it is not configured.

        No fallback, as the recompute tier has none: a chat model cannot
        answer the decisions route, so an unset tier is a skip. A pin on this
        tier for the active profile turns it on for that profile.
        """
        return tier_model("decision", self.FUNCTION_MODELS.get("decision"))

    def decisions_url(self) -> str:
        """Where a decisions request is posted.

        The route sits beside the chat API, not under it: .../api/v1 for
        chat, .../api/alpha/decisions for this. It is an alpha route (read
        2026-11-13), so its shape may change; the call below reads only
        `answers` and `usage`.
        """
        base = self.base_url.rstrip("/").removesuffix("/v1")
        return f"{base}/alpha/decisions"

    async def decide(
        self, state: dict[str, Any], questions: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, Any], ModelResponse]:
        """Ask a decision model typed questions about `state`.

        Returns (answers keyed by question name, the response). An answer
        is the provider's own typed object: {"type": "noul", "noul": p},
        a choice with its probabilities, or a score. Nothing here reads
        text. Guarded and accounted as every other post is (D45, D47); a
        decision reply has no completion side, so the worst case is the
        request's bytes bounded as prompt.
        """
        model = self.get_model("decision")
        client = await self._get_client()
        body: dict[str, Any] = {"model": model, "state": state,
                                "questions": questions}
        preferences = provider_preferences("decision", model)
        if preferences is not None:
            body["provider"] = preferences
        reservation = self._guard_spend(
            "decision", model, _prompt_bytes(json.dumps(body)), max_tokens=0)
        self._in_flight += 1
        reconciled = False
        try:
            resp = await client.post(self.decisions_url(), json=body)
            # A busy model answers 429 before it reads the request, so
            # nothing was dispatched and the same reservation stands.
            # Bounded and backed off as the chat's 429 loop is. Measured
            # live 2026-11-13: one of sixteen decision calls got "Model
            # busy, retry later" and, untried again, its notes were lost.
            for attempt in range(1, _RATE_LIMIT_ATTEMPTS):
                if resp.status_code != 429:
                    break
                delay = _RATE_LIMIT_BACKOFF_S * (2 ** (attempt - 1))
                logger.warning("429 for %s (attempt %d/%d) — retrying in %.1fs",
                               model, attempt, _RATE_LIMIT_ATTEMPTS, delay)
                await asyncio.sleep(delay)
                resp = await client.post(self.decisions_url(), json=body)
            _raise_for_status(resp, "decisions")
            data = resp.json()
            answers = data.get("answers")
            if not isinstance(answers, dict):
                raise ValueError("the decisions reply carries no answers")
            usage = data.get("usage", {}) or {}
            cost = float(usage.get("cost") or 0.0)
            tokens = int(usage.get("input_tokens") or 0)
            reconciled = True
            self._release(reservation)
            self._record_call("decision", str(data.get("model") or model),
                              provider=data.get("provider"), prompt_tokens=tokens,
                              completion_tokens=int(usage.get("output_tokens") or 0),
                              cost=cost)
            self._account("decision", cost, prompt_tokens=tokens,
                          reservation=reservation)
        except BaseException as exc:
            if not reconciled:
                self._fail_call("decision", model, _failure_kind(exc),
                                reservation)
                self._record_call("decision", model,
                                  outcome=f"failed: {_failure_kind(exc)}")
            raise
        return answers, ModelResponse(
            content="", model=str(data.get("model") or model),
            prompt_tokens=tokens,
            completion_tokens=int(usage.get("output_tokens") or 0),
            cost=cost, provider=data.get("provider"))

    async def chat(
        self,
        function: str,
        system_prompt: str,
        user_message: str,
        response_format: dict[str, Any] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 16384,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        reasoning: dict[str, Any] | None = None,
        ignore_providers: list[str] | None = None,
    ) -> ModelResponse:
        # `ignore_providers` (the serving plan of 2026-12-08): providers the
        # request must not go to, sent as provider.ignore — chat_json's retry
        # after a reply cut off at the ceiling. Unset, the payload is unchanged.
        # `reasoning` (2026-11-20, the reader tier's beta): OpenRouter's own
        # option, sent as given, for example {"enabled": False}. Unset, the
        # payload carries none and the provider's default decides, as before.
        # Additive (arch-20261003-119): a call may name its serving
        # directly (the tier-3 arms' TIER3_* pins, resolved from the
        # environment by the experiment's own settings class), and may
        # offer tools. Neither parameter changes an existing path: with
        # both unset the call resolves and behaves exactly as before.
        # The provider preference works the same way for a named
        # serving as for a tier - provider_order_for(function) reads
        # the per-tier syntax under the caller's function name, so an
        # arm named "tier3_arm_a" takes "tier3_arm_a:Provider".
        # tool_choice (R2) is additive the same way: unset, the
        # payload carries no tool_choice and the provider's own
        # default decides; set (arm B's final call sends "none"), it
        # declares the tools while forbidding their use.
        model = model or self.get_model(function)
        if function == "premium" and tier_model("premium", settings.model_premium):
            max_tokens = self.premium_reply_tokens(model, max_tokens)
        # Reasoning only to a model that can reason (the serving plan, 2026-12-08):
        # the catalogue says which, and the record shows what was sent.
        if reasoning and not model_can_reason(model):
            reasoning = None
        prompt_bytes = _prompt_bytes(system_prompt, user_message)
        # The client first, before anything is reserved, as decide() and the ranker do. Found
        # 2026-12-01 on a cold start from the README with no key: the client was asked for
        # inside the dispatch block, so a call refused for want of a key, which never left
        # this process, was booked as failed after dispatch and its worst case ('$0.0049')
        # kept as unreconciled liability on a run the README says bills nothing.
        client = await self._get_client()
        reservation = self._guard_spend(
            function, model, prompt_bytes, max_tokens)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        payload: dict[str, Any] = {"model": model, "messages": messages}
        # Temperature only to a model that takes it (2026-12-08), as reasoning above:
        # with require_parameters on, a parameter no endpoint of the model lists
        # leaves its seat with no provider (model_takes_temperature).
        if model_takes_temperature(model):
            payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
        if reasoning:
            payload["reasoning"] = reasoning
        # Ask for real spend rather than inferring it. Providers that ignore
        # this simply omit usage.cost and we fall back to catalogue rates.
        payload["usage"] = {"include": True}

        # Optionally pin who serves the request. A model id alone does not
        # determine behaviour: pinning each of five providers that served one
        # tier gave 28/36, 30/36 and 33/36 on the same suite at 12x price
        # spread. Leave unset for availability; set it when a run has to be
        # reproducible or when quality has been measured. The serving policy's
        # rules ride in the same object (provider_preferences).
        preferences = provider_preferences(function, model)
        if ignore_providers:
            preferences = dict(preferences or {})
            preferences["ignore"] = sorted({_provider_slug(p) for p in ignore_providers})
        if preferences is not None:
            payload["provider"] = preferences

        # D45 (5): a call that fails after dispatch keeps its worst case. The
        # request left this process, so no actual cost will ever arrive to
        # replace the reservation — it becomes unreconciled liability with the
        # kind of failure recorded. `reconciled` is set before the release:
        # this call's own reservation, by identity, released only here.
        self._in_flight += 1
        reconciled = False
        # The transient-TLS retry re-reserves the call before
        # each retry (D45), so the reservation the surviving
        # attempt holds travels in a holder: an attempt that
        # raises still leaves the holder pointing at the last
        # dispatched attempt's reservation, which is the one
        # the dispatch accounting below books or releases.
        reservation_holder = [reservation]
        try:
            resp = await self._post_retrying_transient_faults(
                client, "/chat/completions", payload, model,
                function, prompt_bytes, max_tokens,
                reservation_holder)
            if resp.status_code == 400 and response_format:
                logger.warning(
                    "400 with response_format for %s — retrying without it. Body: %s",
                    model, resp.text[:300],
                )
                payload.pop("response_format", None)
                resp = await self._post_retrying_transient_faults(
                    client, "/chat/completions", payload, model,
                    function, prompt_bytes, max_tokens,
                    reservation_holder)
            for attempt in range(1, _RATE_LIMIT_ATTEMPTS):
                if resp.status_code != 429:
                    break
                delay = _RATE_LIMIT_BACKOFF_S * (2 ** (attempt - 1))
                logger.warning(
                    "429 for %s (attempt %d/%d) — upstream capacity, retrying in "
                    "%.1fs. Body: %s",
                    model, attempt, _RATE_LIMIT_ATTEMPTS, delay, resp.text[:200],
                )
                await asyncio.sleep(delay)
                resp = await self._post_retrying_transient_faults(
                    client, "/chat/completions", payload, model,
                    function, prompt_bytes, max_tokens,
                    reservation_holder)
            for attempt in range(1, _GATEWAY_TIMEOUT_ATTEMPTS):
                if resp.status_code != 504:
                    break
                resp = await self._retry_gateway_timeout(
                    client, payload, model, function, prompt_bytes,
                    max_tokens, reservation_holder, attempt)
            _raise_for_status(resp, "chat/completions")
            data = resp.json()

            # R4: a serving can fail a call at a success status —
            # the reply is JSON, it carries an error, and there
            # is no choices array to read. Reading it as
            # data["choices"][0] raised a bare KeyError, which
            # the runners' generic handlers class with broken
            # runs: the unit went "incomplete" and the serving
            # that produced the reply went unnamed. It is a
            # provider failure like the 429's — the same bound
            # and backoff, for the same reason (a pinned tier
            # cannot fall back and the caller is holding a
            # scenario clock) — and when the retries exhaust, the
            # failure is raised typed, carrying the tier, the
            # model and the body that says what happened.
            for attempt in range(1, _RATE_LIMIT_ATTEMPTS):
                choices = (data.get("choices")
                           if isinstance(data, dict) else None)
                if choices:
                    break
                delay = _RATE_LIMIT_BACKOFF_S * (2 ** (attempt - 1))
                logger.warning(
                    "no choices array in %s's reply (attempt "
                    "%d/%d) — the serving failed the call at "
                    "status %s, retrying in %.1fs. Body: %s",
                    model, attempt, _RATE_LIMIT_ATTEMPTS,
                    resp.status_code, delay, resp.text[:200],
                )
                # The re-post is a dispatch like the others:
                # the failed attempt keeps its worst case and
                # the re-post is guarded (_retry_dispatched).
                resp = await self._retry_dispatched(
                    client, payload, model, function, prompt_bytes,
                    max_tokens, reservation_holder, delay,
                    self.RETRY_NO_CHOICES)
                _raise_for_status(resp, "chat/completions")
                data = resp.json()
            choices = (data.get("choices")
                       if isinstance(data, dict) else None)
            if not choices:
                raise ProviderFailure(
                    function,
                    data.get("provider")
                    if isinstance(data, dict) else None,
                    f"{model} returned a reply with no choices "
                    f"array (HTTP {resp.status_code}); the body "
                    f"said: {resp.text[:400]}")
            choice = choices[0]
            content = choice["message"]["content"] or ""
            tool_calls = choice["message"].get("tool_calls") or []
            finish_reason = choice.get("finish_reason")
            citations = [
                (a.get("url_citation") or {}).get("url", "")
                for a in (choice.get("message", {}).get("annotations") or [])
            ]
            citations = [c for c in citations if c]
            provider = data.get("provider")
            # `or {}`: a reply of "usage": null raised AttributeError after the
            # call was paid (final audit, 2026-12-02).
            usage = data.get("usage") or {}

            if not content.strip():
                logger.warning(
                    "Empty content from %s via %s (finish_reason=%s, "
                    "completion_tokens=%s, max_tokens=%s)",
                    model, provider, finish_reason,
                    usage.get("completion_tokens"), max_tokens,
                )
            prompt_tokens = usage.get("prompt_tokens") or 0
            completion_tokens = usage.get("completion_tokens") or 0
            details = usage.get("completion_tokens_details")
            reasoning_tokens = int((details.get("reasoning_tokens") or 0)
                                   if isinstance(details, dict) else 0)

            reported = (data.get("usage") or {}).get("cost")
            if reported is not None:
                cost = float(reported)
            else:
                cost = self._estimate_cost(model, prompt_tokens, completion_tokens)

            # Every attempt counts, retries included. A retry storm that costs real
            # money should look expensive rather than free.
            reconciled = True
            reservation = reservation_holder[0]
            self._release(reservation)
            replied = data.get("model")
            # Before the booking, which may raise at a ceiling: the call was made
            # and paid either way, so it is on the record either way.
            self._note_reasoning(function, provider, reasoning, reasoning_tokens)
            row = self._record_call(
                function, replied if isinstance(replied, str) else model,
                provider=provider, prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens, reasoning_tokens=reasoning_tokens,
                finish_reason=finish_reason, attempt=call_attempt.get(), cost=cost,
                effort=_effort_of(reasoning),
                outcome="ok" if content.strip() or tool_calls else "empty")
            self._account(function, cost, provider,
                          prompt_tokens=prompt_tokens,
                          completion_tokens=completion_tokens,
                          reservation=reservation,
                          model=replied if isinstance(replied, str) else None)
        except BaseException as exc:
            # A BudgetExceeded here is the transient-TLS retry's
            # re-check refusing an attempt that was never dispatched
            # (D45): the runner records the refusal, and the
            # dispatch ledger records only calls that left. The
            # holder's marker is the same boundary seen from the
            # other side: a backoff interrupted before the retry
            # left books nothing here - the helper booked the
            # attempt that did leave and released the retry's
            # reservation before the interruption reached this
            # handler.
            if not reconciled and not isinstance(exc, BudgetExceeded):
                held = reservation_holder[0]
                if held is not _RETRY_NEVER_DISPATCHED:
                    self._fail_call(function, model, _failure_kind(exc),
                                    held)
                    self._record_call(function, model, attempt=call_attempt.get(),
                                      effort=_effort_of(reasoning),
                                      outcome=f"failed: {_failure_kind(exc)}")
            raise

        return ModelResponse(
            content=content,
            model=model,
            finish_reason=finish_reason,
            provider=provider,
            citations=citations,
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost=cost,
            reasoning_tokens=reasoning_tokens,
            record=row,
        )

    async def rerank(
        self, model: str, query: str, documents: list[str], top_n: int
    ) -> list[tuple[int, float]]:
        """Score documents against a query with a purpose-built rerank model.

        Returns (original_index, relevance_score) best first. Raises if the
        provider or model does not support the rerank API, which is how the
        caller learns to fall back.
        """
        client = await self._get_client()
        # D45 (5): reranking passes the same guard. Before this it posted with
        # no pre-call check at all — the one dispatch in the client that could
        # spend without asking. Rerank responses carry no completion side, so
        # the worst case is the document bytes bounded as prompt.
        reservation = self._guard_spend(
            "ranker", model,
            _prompt_bytes(query, *documents), max_tokens=0)
        # The serving policy reaches the ranker too (owner's rulings of
        # 2026-12-08): this post sent no provider object at all, which is why the
        # ranker went to Fireworks and PrimeIntellect unasked in December. It is
        # sent only while a policy setting is in force, so with none set the body
        # is the one sent before, provider order or not. Whether /rerank accepts
        # a provider object is not documented; the plan's first capped probe
        # settles it, and its remedy if refused is to leave the ranker in
        # OPENROUTER_QUANTIZATIONS_SKIP, which here sends no object at all.
        body: dict[str, Any] = {
            "model": model,
            "query": query,
            "documents": documents,
            "top_n": top_n,
        }
        if (policy_in_force()
                and "ranker" not in setting_list(settings.openrouter_quantizations_skip)):
            preferences = provider_preferences("ranker", model)
            if preferences is not None:
                body["provider"] = preferences
        self._in_flight += 1
        reconciled = False
        try:
            resp = await client.post("/rerank", json=body)
            _raise_for_status(resp, "rerank")
            data = resp.json()
            usage = data.get("usage", {}) or {}
            # This cost used to reach a debug log and go no further, so reranking
            # was the one tier that never appeared in any total.
            reconciled = True
            self._release(reservation)
            self._record_call("ranker", model, provider=data.get("provider"),
                              prompt_tokens=int(usage.get("total_tokens") or 0),
                              cost=float(usage.get("cost") or 0.0))
            self._account("ranker", float(usage.get("cost") or 0.0),
                          prompt_tokens=int(usage.get("total_tokens") or 0),
                          reservation=reservation)
        except BaseException as exc:
            if not reconciled:
                self._fail_call("ranker", model, _failure_kind(exc),
                                reservation)
                self._record_call("ranker", model,
                                  outcome=f"failed: {_failure_kind(exc)}")
            raise
        logger.debug(
            "rerank %s: %s docs, %s tokens, cost %s",
            model, len(documents), usage.get("total_tokens"), usage.get("cost"),
        )
        return [
            (int(r["index"]), float(r.get("relevance_score", 0.0)))
            for r in data.get("results", [])
        ]

    async def chat_json(
        self,
        function: str,
        system_prompt: str,
        user_message: str,
        temperature: float = 0.3,
        max_tokens: int = 16384,
        max_retries: int = 3,
        schema: type | None = None,
        reasoning: dict[str, Any] | None = None,
        expect_keys: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any], ModelResponse]:
        """Chat and parse the response as JSON. Returns (parsed_dict, response).

        When `schema` is a Pydantic model, the parsed object is validated against
        it inside the retry loop. Syntactically valid JSON of the wrong shape is
        as useless as unparseable text, and a model that produced one usually
        produces a correct one on the next attempt — so both get the same retries.

        An empty object, or one holding none of `expect_keys`, is an empty reply
        too (the serving plan of 2026-12-08): GLM 5.3 sent {} 65 times in
        December and every one was accepted, so 28 of 43 runs lost a research
        step without a word. It is asked again while attempts remain. When they
        run out, the call returns that reply exactly as it did before this
        repair, so every caller falls back as it always has, and the loss is put
        on the record (lost_to_empty, and the attempt's call-record row).
        """
        import asyncio as _aio

        # Audit of 2026-12-06: with no attempt the loop below never ran and the
        # final `raise last_error` raised None, a TypeError naming nothing.
        if max_retries < 1:
            raise ValueError(f"chat_json needs at least one attempt (max_retries={max_retries})")
        last_error = None
        # What the previous attempt got wrong, fed back into the next one.
        # Re-asking an identical question is close to hoping: a model that
        # answered `infrastructure_engineer` for a role enum has no reason to
        # answer differently second time. The rejection text already names the
        # offending value and every permitted one, so the cheapest way to spend
        # a retry is to say what was wrong.
        correction = ""
        # The empty-reply attempts of THIS call, for the provider-failure
        # record if the retries exhaust. Tracked per call, not per client:
        # a call that eventually parses must not carry earlier calls'
        # failures, and the record below is one entry per exhausted call.
        # Counted, not flagged: a mixed sequence (some empty, some
        # malformed) has no single owning class, and claiming one would be
        # convention 26.
        empty_attempts = 0
        empty_provider: str | None = None
        empty_finish: str | None = None
        empty_completion: int = 0
        # The serving plan of 2026-12-08: a reply cut off at the ceiling with no
        # text is never sent again as it was. Run 80 sent the same request to the
        # provider that had cut it off three times, 24 minutes. The next attempt
        # names every provider that cut it off in provider.ignore, so another one
        # answers; when the seat has no other, the call ends at once with the
        # error it always ended with, and no second bill is run up.
        cut_off_by: list[str] = []
        attempts_made = 0
        # The last empty object, which is what this call returned before the
        # repair, and what it returns when no later attempt does better.
        fallback: tuple[dict[str, Any], ModelResponse] | None = None
        for attempt in range(max_retries):
            if attempt > 0:
                if cut_off_by and not self._provider_left(function, cut_off_by):
                    logger.warning(
                        "%s was cut off at its ceiling by %s, and no other provider may "
                        "serve it — not sent again", function, ", ".join(cut_off_by))
                    break
                await _aio.sleep(min(2 ** attempt, 8))
            numbered = call_attempt.set(attempt + 1)
            try:
                response = await self.chat(
                    function=function,
                    system_prompt=system_prompt,
                    user_message=user_message + correction,
                    response_format={"type": "json_object"},
                    temperature=temperature,
                    max_tokens=max_tokens,
                    # Absent unless asked for, as in chat(): a call that sets no
                    # effort reaches chat() exactly as it did before the option.
                    **({"reasoning": reasoning} if reasoning else {}),
                    **({"ignore_providers": list(cut_off_by)} if cut_off_by else {}),
                )
            except BudgetExceeded:
                raise
            except Exception as exc:
                # With the cut-off providers ignored, a 404 is the router finding
                # no other endpoint: the seat had one provider after all.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if cut_off_by and status == 404:
                    logger.warning(
                        "%s was cut off at its ceiling by %s, and the router has no "
                        "other provider for it — not sent again",
                        function, ", ".join(cut_off_by))
                    break
                # A retry this repair added must not fail a call that had a reply.
                if fallback is not None:
                    logger.warning("%s: a retry after an empty object failed (%s) — "
                                   "the empty object stands", function, exc)
                    break
                raise
            finally:
                call_attempt.reset(numbered)
            attempts_made += 1
            if not (response.content or "").strip():
                detail = (
                    f"model returned no text (provider={response.provider}, "
                    f"finish_reason={response.finish_reason}"
                )
                if response.finish_reason == "length":
                    detail += (
                        f", completion_tokens={response.completion_tokens} of "
                        f"max_tokens={max_tokens} — a reasoning model can spend "
                        f"its whole budget before emitting an answer; raise "
                        f"max_tokens or use a non-reasoning model for this tier"
                    )
                detail += ")"
                last_error = ValueError(detail)
                self._count_retry(self.RETRY_EMPTY_REPLY)
                # The last attempt's serving wins: with fallbacks disabled a
                # call is one serving throughout, and if that ever changes the
                # failure belongs to the serving that ended it.
                empty_attempts += 1
                empty_provider = response.provider
                empty_finish = response.finish_reason
                empty_completion = response.completion_tokens
                if (response.finish_reason == "length" and response.provider
                        and response.provider not in cut_off_by):
                    cut_off_by.append(response.provider)
                logger.warning(
                    "Empty reply (attempt %d/%d) for %s: %s",
                    attempt + 1, max_retries, function, detail,
                )
                continue

            try:
                parsed = self._extract_json(response.content)
                if schema is not None:
                    schema(**parsed)
                if not _hollow(parsed, expect_keys):
                    return parsed, response
                fallback = (parsed, response)
                if response.record is not None:
                    response.record["outcome"] = "empty_object"
                if attempt + 1 < max_retries:
                    self._count_retry(self.RETRY_EMPTY_REPLY)
                    logger.warning(
                        "Empty object (attempt %d/%d) for %s from %s: %s",
                        attempt + 1, max_retries, function, response.provider,
                        (response.content or "")[:120])
                    continue
                break
            # ValidationError subclasses ValueError, so it must be caught first
            # or the clause below swallows it — which is what happened, and it
            # logged every schema violation as a parse failure.
            except ValidationError as e:
                last_error = e
                correction = _rejection_note(e)
                if response.record is not None:
                    response.record["outcome"] = "schema_rejection"
                self._count_retry(self.RETRY_SCHEMA_REJECTION)
                self.rejections_by_function[function] = (
                    self.rejections_by_function.get(function, 0) + 1)
                if response.provider:
                    self.rejections_by_provider[response.provider] = (
                        self.rejections_by_provider.get(response.provider, 0) + 1)
                logger.warning(
                    "Response did not match %s (attempt %d/%d) for %s: %s",
                    getattr(schema, "__name__", schema), attempt + 1, max_retries,
                    function, e,
                )
            except (json.JSONDecodeError, ValueError) as e:
                last_error = e
                correction = _rejection_note(e)
                if response.record is not None:
                    response.record["outcome"] = "parse_failure"
                self._count_retry(self.RETRY_PARSE_FAILURE)
                logger.warning(
                    "JSON parse failed (attempt %d/%d) for %s: %s — raw: %s",
                    attempt + 1, max_retries, function, e, (response.content or "")[:300],
                )
        if fallback is not None:
            parsed, response = fallback
            self.lost_to_empty.append({
                "function": function,
                "provider": response.provider,
                "model": response.model,
                "attempts": attempts_made,
                "reply": sorted(parsed) if parsed else "{}",
            })
            logger.warning(
                "%s: every attempt came back empty or failed; the empty object from %s "
                "stands and this step is lost", function, response.provider)
            return parsed, response
        # The retries exhausted. An all-empty sequence means the provider
        # ended the call without producing output — a distinct failure
        # class, not a schema rejection and not a parse failure, so it
        # raises its own exception carrying the serving. Counted per call
        # above (empty_attempts), not read back from the client-wide
        # counter, so a call whose own attempts were mixed — or a client
        # with history — cannot be misread as all-empty. A call ended early
        # because no provider was left after a cut-off is all-empty over the
        # attempts it made.
        if attempts_made and empty_attempts == attempts_made and empty_provider is not None:
            failure = ProviderFailure(function, empty_provider, str(last_error))
            self.provider_failures.append({
                "function": function,
                "provider": empty_provider,
                "model": self.get_model(function),
                "serving": failure.serving(self.get_model(function)),
                "finish_reason": empty_finish,
                "completion_tokens": empty_completion,
                "attempts": attempts_made,
            })
            raise failure from last_error
        raise last_error

    def _provider_left(self, function: str, ignored: list[str]) -> bool:
        """Whether a provider is left for this call once `ignored` are left out.

        Known only when the call sends an order with fallbacks off: the order is
        then every provider it may go to. Otherwise the router may have another,
        and the next attempt asks it."""
        preferences = provider_preferences(function, self.get_model(function)) or {}
        order = preferences.get("order") or []
        if not order or preferences.get("allow_fallbacks"):
            return True
        gone = {_provider_slug(p) for p in ignored}
        return any(_provider_slug(p) not in gone for p in order)

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        """Find the JSON object in a model's reply.

        Dropping the first line positionally to remove a fence was wrong for
        three shapes seen in practice — a fence with the object on the same
        line (which took the object with it), a closing fence with no newline
        before it, and a sentence of preamble. Each cost a full retry, and one
        of them parsed into a valid-but-meaningless dict rather than failing.
        So: strip fences by pattern, then fall back to the outermost balanced
        object.
        """
        if not text:
            raise ValueError("Empty response content — model returned no text")
        import re

        # Reasoning models put their working in <think> blocks.
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        # ```json ... ``` in any of its spellings, including same-line content.
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text).strip()
        text = re.sub(r"```\s*$", "", text).strip()

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            span = OpenRouterClient._outermost_object(text)
            if span is None:
                raise
            parsed = json.loads(span)

        if not isinstance(parsed, dict):
            raise ValueError(
                f"Expected JSON object, got {type(parsed).__name__}: {text[:200]}")
        return parsed

    @staticmethod
    def _outermost_object(text: str) -> str | None:
        """The first balanced {...} span, ignoring braces inside strings."""
        start = text.find("{")
        if start < 0:
            return None
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        return None

    @staticmethod
    def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
        """Estimate from the provider's own published rates.

        Rates are learned from the model catalogue at startup — AutoRnD hardcodes
        no prices, because it hardcodes no models. An unknown model estimates as
        0.0 rather than inventing a number; a fabricated cost is worse than an
        obviously absent one. Actual spend is read from the provider's usage
        accounting when it reports any, and only falls back to this.
        """
        rates = _model_pricing.get(model)
        if not rates:
            return 0.0
        prompt_rate, completion_rate = rates
        return prompt_tokens * prompt_rate + completion_tokens * completion_rate

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()


_model_status: dict[str, dict] = {}

# model id -> (prompt rate, completion rate) per token, from the provider catalogue
_model_pricing: dict[str, tuple[float, float]] = {}

# model id -> its context window in tokens, from the provider catalogue
# (premium_reading_chars keeps a premium run's pages inside it)
_model_context: dict[str, int] = {}

# model id -> the request parameters its endpoints take (the catalogue's
# supported_parameters), from the provider catalogue. Read by model_can_reason and
# model_takes_temperature.
_model_parameters: dict[str, frozenset[str]] = {}


def model_can_reason(model: str | None) -> bool:
    """Whether a reasoning option may be sent to this model.

    Owner's ruling of 2026-12-08 (the serving plan): reasoning only to a model that
    can reason. With OPENROUTER_REQUIRE_PARAMETERS on, a reasoning field sent to a
    model whose endpoints do not take it leaves the seat with no provider. False
    only when the catalogue lists the model's parameters without reasoning; a model
    the catalogue does not list, or lists with no parameters, is sent the option as
    the call asked.
    """
    listed = _model_parameters.get(model or "")
    return listed is None or "reasoning" in listed


def model_takes_temperature(model: str | None) -> bool:
    """Whether a temperature may be sent to this model.

    Read the way model_can_reason reads reasoning. Found 2026-12-08, on the owner's
    computer: with OPENROUTER_REQUIRE_PARAMETERS on, preflight failed the recompute
    seat because none of its model's five endpoints lists temperature, so every call
    would have found no provider. Before the serving plan require_parameters was off,
    the router did not filter on it, and the maker served 1,014 of the tier's 1,053
    logged calls (the OpenRouter log, September to December 2026). False only when
    the catalogue lists the model's parameters without temperature; a model it does
    not list, or lists with no parameters, is sent the temperature the call asked for.
    """
    listed = _model_parameters.get(model or "")
    return listed is None or "temperature" in listed


def _premium_timeout() -> httpx.Timeout:
    """How long a premium call may wait for its reply.

    The client waits 120 seconds for a reply, and a call that is not streamed
    sends nothing until the reply is written: run 13 (2026-12-03) asked for a
    long premium reply and failed at 120 seconds with a read timeout. A premium
    call waits as long as the run's time budget, which the watchdog (D38) keeps.
    """
    budget = settings.run_time_budget_seconds
    return httpx.Timeout(120.0, read=budget if budget else None)

# model id -> the flat per-request charge (the catalogue's per-request
# components, a search surcharge among them), from the provider
# catalogue. The worst-case bound adds it once per request the call
# can make.
_model_per_request: dict[str, float] = {}

# The catalogue's component classes, as the worst-case bound reads
# them. The tier-3 preflight applies the same classes
# (evals/tier3/runner.py: _unboundable_reason), and a test asserts
# the two agree.
_CACHE_COMPONENT_PREFIX = "input_cache_"
_REASONING_COMPONENTS = ("internal_reasoning",)
_PER_REQUEST_COMPONENTS = ("web_search", "request")
# image_output and audio_output: read on 2026-11-22 as the only unknown
# components in the 476-model catalogue (12 models, image and audio generators);
# a chat call that asks for text never carries them, as it never carries `image`.
_MODALITY_COMPONENTS = ("image", "audio", "input_audio_cache",
                        "image_output", "audio_output")
# What an `overrides` layer carries besides prices: the condition that selects it.
_OVERRIDE_CONDITIONS = ("utc_days", "utc_start", "utc_end",
                        "min_prompt_tokens", "max_prompt_tokens")


def extract_json(text: str) -> dict[str, Any]:
    """The JSON object in a model's reply, found as chat_json finds it.

    Ruling D56 (1): the search lookup is a plain chat whose reply is typed,
    so it reads its reply the way every JSON call does.
    """
    return OpenRouterClient._extract_json(text)


def _worst_case_rates(pricing: dict[str, Any]) -> tuple[float, float, float] | None:
    """The (prompt, completion, per-request) rates a call to this catalogue
    entry can be charged at in the worst case, or None when it cannot be bounded.

    Ruling of the owner, 2026-11-22 ("make sure any model can be used for any tier
    ... plug and play"): a price shape the bound did not foresee no longer leaves
    the model unrated. The bound takes the HIGHEST rate each side can be charged
    at, across the entry and every `overrides` layer (a time-of-day price, a price
    that steps up above a prompt size): the prompt side at the highest of the
    prompt rate and every cache component (a cache write above the prompt rate is
    a prompt token billed higher), the completion side at the highest of the
    completion rate and the reasoning rate, the flat per-request charges added once
    at their highest. A bound is an upper limit, so it may be above what a call
    costs and is never below it. The modality components never charge on a
    text-only call. **A component the bound does not know is still a charge it
    cannot bound**, and the entry stays unrated and named in the log; so is a
    price that does not parse, an override that is not a list of mappings, and an
    entry that prices neither side (an absent component is unknown, not free — D49;
    an explicit "0" is a published zero and stays priced).

    Measured 2026-11-22 (docs/traces/lineup-smoke-A.jsonl and the line-up
    record): the owner's global answer model was blind for a time-of-day
    `overrides` list, and a model with a cache-write rate above its prompt rate was
    blind for that rate. Both ran unbounded on every call.
    """
    if not isinstance(pricing, dict):
        return None

    def number(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    base = {k: v for k, v in pricing.items() if k != "overrides"}
    layers = [base]
    overrides = pricing.get("overrides")
    if overrides not in (None, ""):
        if not isinstance(overrides, list):
            return None
        for layer in overrides:
            if not isinstance(layer, dict):
                return None
            layers.append({**base, **layer})
    prompt_rate = completion_rate = per_request = None
    for layer in layers:
        prompt = number(layer.get("prompt"))
        completion = number(layer.get("completion"))
        if prompt is None or completion is None:
            return None
        side_prompt, side_completion, flat = prompt, completion, 0.0
        for key, value in layer.items():
            if key in ("prompt", "completion") or value in (None, ""):
                continue
            if key in _OVERRIDE_CONDITIONS:
                continue
            rate = number(value)
            if rate is None:
                return None
            if key in _MODALITY_COMPONENTS:
                continue
            if key in _PER_REQUEST_COMPONENTS:
                flat += rate
            elif key.startswith(_CACHE_COMPONENT_PREFIX):
                side_prompt = max(side_prompt, rate)
            elif key in _REASONING_COMPONENTS:
                side_completion = max(side_completion, rate)
            else:
                return None
        prompt_rate = side_prompt if prompt_rate is None else max(prompt_rate, side_prompt)
        completion_rate = (side_completion if completion_rate is None
                           else max(completion_rate, side_completion))
        per_request = flat if per_request is None else max(per_request, flat)
    return prompt_rate, completion_rate, per_request or 0.0


def _unreadable_charges(pricing: dict[str, Any]) -> list[str]:
    """The names of the catalogue components `_worst_case_rates` cannot read:
    a component the bound does not know, a price that does not parse, an
    `overrides` list that is not a list of mappings. Named so that the blind
    model says which charge it could not bound, never only that it was blind."""
    if not isinstance(pricing, dict):
        return ["pricing"]
    names: list[str] = []
    overrides = pricing.get("overrides")
    layers = [{k: v for k, v in pricing.items() if k != "overrides"}]
    if overrides not in (None, ""):
        if not isinstance(overrides, list) or not all(
                isinstance(layer, dict) for layer in overrides):
            names.append("overrides")
        else:
            layers.extend(overrides)
    known = (_MODALITY_COMPONENTS + _PER_REQUEST_COMPONENTS + _REASONING_COMPONENTS
             + _OVERRIDE_CONDITIONS + ("prompt", "completion"))
    for layer in layers:
        for key, value in layer.items():
            if value in (None, "") or key in _OVERRIDE_CONDITIONS:
                continue
            try:
                float(value)
            except (TypeError, ValueError):
                names.append(key)
                continue
            if key not in known and not key.startswith(_CACHE_COMPONENT_PREFIX):
                names.append(key)
    return sorted(set(names))


def _prices_what_the_guard_cannot_bound(pricing: dict[str, Any]) -> bool:
    """Does this catalogue entry carry a charge the worst-case bound
    cannot bound? The inverse of `_worst_case_rates`."""
    return _worst_case_rates(pricing) is None


async def check_models() -> dict[str, dict]:
    """Validate configured models against OpenRouter's model list."""
    global _model_status
    configured = {
        "triage": settings.model_triage,
        "engineering": settings.model_engineering,
        "architecture": settings.model_architecture,
        "escalation": settings.model_escalation,
    }
    configured["research"] = settings.model_research
    configured["search"] = settings.model_search
    for tier, model_id in (
        ("ranker", settings.model_ranker),
        ("premium", settings.model_premium),
        ("judge", settings.model_judge),
        # Listed since the API audit of 2026-11-16: a wrong model on either
        # tier showed only when a run reached it, and health said "ok".
        ("recompute", settings.model_recompute),
        ("progress", settings.model_progress),
        ("decision", settings.model_decision),
        ("reader", settings.model_reader),
        ("check", settings.model_check),
    ):
        if model_id:
            configured[tier] = model_id
    # PROFILE_MODELS: every profile's pin is confirmed and rated here with the rest, under
    # the label 'profile:tier', not only the active profile's. A profile can be switched to
    # at run time, and a pinned model the catalogue cannot rate would run it with the spend
    # guard blind; a pin the catalogue does not list shows in health as unverified.
    for stem, pinned in pins_by_profile().items():
        for tier, pin in pinned.items():
            configured[f"{stem}:{tier}"] = pin.model

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # The catalogue is usually public, and httpx rejects a bare
            # "Bearer " — so only authenticate when there is a key to send.
            # This lets tier ids be validated before a key is configured.
            headers = {}
            if settings.openrouter_api_key.strip():
                headers["Authorization"] = f"Bearer {settings.openrouter_api_key}"
            resp = await client.get(
                f"{settings.openrouter_base_url.rstrip('/')}/models",
                headers=headers,
            )
            _raise_for_status(resp, "models catalogue")
            catalogue = resp.json().get("data", [])
            available_ids = {m["id"] for m in catalogue}
            for m in catalogue:
                # Read before the price: a model the spend guard cannot rate still
                # names the parameters it takes (model_can_reason).
                parameters = m.get("supported_parameters")
                if isinstance(parameters, list) and parameters:
                    _model_parameters[m["id"]] = frozenset(str(p) for p in parameters)
                pricing = m.get("pricing") or {}
                # A component the catalogue does not price is unknown,
                # not free: the model stays unrated — the guard is
                # blind for it — rather than entering the table at
                # $0.00, which a bounded client would read as "a call
                # costs nothing". An explicit "0" is a published
                # price of zero and stays priced, so the two facts
                # remain distinguishable (Ruling D49's distinction,
                # applied to pricing; ARCH-20261002-116). A charge
                # the worst-case bound cannot bound — a component
                # priced above the rate its side is charged at, or
                # one the bound does not know — leaves the model
                # unrated too: a bound built from the token rates
                # alone would understate what the call can cost. The
                # components the bound does cover (the cache and
                # reasoning components at or below their side's
                # rate, the per-request charge added once per
                # request, the modality components a text-only call
                # never carries) leave it rated.
                bound = _worst_case_rates(pricing)
                if bound is None:
                    logger.warning(
                        "model %s carries a catalogue charge the worst-case bound "
                        "cannot read (%s); the spend guard is blind for it",
                        m.get("id"), ", ".join(_unreadable_charges(pricing)) or "none named")
                    continue
                prompt_rate, completion_rate, per_request = bound
                _model_pricing[m["id"]] = (prompt_rate, completion_rate)
                if isinstance(m.get("context_length"), int) and m["context_length"] > 0:
                    _model_context[m["id"]] = m["context_length"]
                # The per-request components, at their highest, the bound adds
                # once per request, recorded beside the token rates so the
                # guard charges them on every call.
                if per_request:
                    _model_per_request[m["id"]] = per_request
    except Exception as exc:
        logger.warning("Could not fetch OpenRouter model list: %s", exc)
        _model_status = {fn: {"model": mid, "available": None} for fn, mid in configured.items()}
        return _model_status

    # The bulk catalogue lists chat models only. Other classes a provider serves
    # — rerankers, embedding models — are absent from it but perfectly valid to
    # configure, so confirm each miss individually before calling it missing.
    misses = {m for m in configured.values() if m and m not in available_ids}
    if misses:
        available_ids |= await _confirm_models(misses)

    # A variant suffix (':exacto' among them) names a serving of the
    # base model. The bulk catalogue prices the base entry; the
    # per-model endpoint confirms a variant is served but carries no
    # pricing of its own, so a confirmed variant is rated at its base
    # entry's published price — the known price, not an unknown one
    # (D49: a known price is not unknown).
    for model_id in sorted(available_ids):
        if model_id in _model_pricing or ":" not in model_id:
            continue
        base, _separator, _variant = model_id.rpartition(":")
        if base in _model_parameters and model_id not in _model_parameters:
            _model_parameters[model_id] = _model_parameters[base]
        if base in _model_pricing:
            _model_pricing[model_id] = _model_pricing[base]
            if base in _model_context:
                _model_context[model_id] = _model_context[base]
            if base in _model_per_request:
                _model_per_request[model_id] = (
                    _model_per_request[base])

    status = {}
    for fn, model_id in configured.items():
        status[fn] = {"model": model_id, "available": model_id in available_ids}
    _model_status = status
    return status


async def _confirm_models(model_ids: set[str]) -> set[str]:
    """Check ids one by one against the per-model endpoint.

    A served model returns 200 there whatever its output modality; an unknown id
    returns 404. Anything else (network fault, rate limit) is treated as
    unconfirmed rather than absent — the caller reports that as degraded, which
    is the honest answer when we could not check.
    """
    base = settings.openrouter_base_url.rstrip("/")
    headers = {}
    if settings.openrouter_api_key.strip():
        headers["Authorization"] = f"Bearer {settings.openrouter_api_key}"

    confirmed: set[str] = set()

    async def _check(client: httpx.AsyncClient, model_id: str) -> None:
        try:
            resp = await client.get(f"{base}/models/{model_id}/endpoints", headers=headers)
            if resp.status_code == 200:
                confirmed.add(model_id)
        except Exception as exc:
            logger.warning("Could not confirm model %s: %s", model_id, exc)

    async with httpx.AsyncClient(timeout=15.0) as client:
        await asyncio.gather(*[_check(client, m) for m in model_ids])
    return confirmed


def get_model_status() -> dict[str, dict]:
    return _model_status


def unpriced_tiers() -> list[str]:
    """The configured tiers whose model the loaded catalogue does not price: the
    spend guard is blind for every call to them (audit of 2026-12-06, F4). Read
    when asked, so a catalogue that could not be fetched reads as every tier
    unpriced, which is what the guard then is."""
    return sorted(fn for fn, status in _model_status.items()
                  if status.get("model") and status["model"] not in _model_pricing)


def rebuild_function_models() -> None:
    OpenRouterClient.FUNCTION_MODELS = {
        "triage": settings.model_triage,
        "engineering": settings.model_engineering,
        "architecture": settings.model_architecture,
        "escalation": settings.model_escalation,
        "research": settings.model_research,
        "search": settings.model_search,
        **({"ranker": settings.model_ranker} if settings.model_ranker else {}),
        **({"premium": settings.model_premium} if settings.model_premium else {}),
        # Ruling D35: same optional-tier contract as FUNCTION_MODELS above —
        # unset drops `judge` so judging nodes fall back to engineering.
        **({"judge": settings.model_judge} if settings.model_judge else {}),
        # Ruling D53: same optional-tier contract — unset drops `recompute`
        # so the recompute node skips rather than falling back.
        **({"recompute": settings.model_recompute}
           if settings.model_recompute else {}),
        # The progress tier: unset, the judge calls the recompute tier.
        **({"progress": settings.model_progress}
           if settings.model_progress else {}),
        # The decision tier: same optional-tier contract, no fallback.
        **({"decision": settings.model_decision}
           if settings.model_decision else {}),
        # The reader tier (owner's ruling, 2026-11-20): same contract; a
        # lookup reads its long pages with it only when it is set.
        **({"reader": settings.model_reader} if settings.model_reader else {}),
        # The check tier (owner's ruling, 2026-12-03): same contract; the
        # compute check runs only when it is set.
        **({"check": settings.model_check} if settings.model_check else {}),
    }
