"""Free checks on the live configuration, before a paid run.

**Why this exists.** Four consecutive attempts at one pre-registered experiment
died in the apparatus on 2026-09-20, and every one of them was detectable for
nothing beforehand:

1. a model id that the provider's catalogue does not list (`-latest` suffixes
   that exist for no model) — a 404 on the first call;
2. a model the *pinned provider does not serve*, which is a property of the
   (model, provider) **pair** and not of either alone — a 404 three calls in,
   after paying for the ones before it;
3. a model map that had drifted from the one a pre-registration's pins were
   settled against, so the run was not the contrast it claimed to be;
4. a standing pin that had silently gone absent from `.env`, which no check
   noticed because the check that was supposed to notice compared two filtered
   lists and passed when the key was missing from both.

The fourth is the reason this is a module rather than a habit. **A check that
cannot fail is not a check** — the same lesson as convention 22, arriving from
configuration rather than from tests.

Non-negotiable 2 says free checks run before paid calls. This is that, for the
configuration itself. It names no model and recommends none: it reads what is
configured and asks the provider whether it is real.

Run it with `python -m autornd.preflight`. Nothing here bills.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass

REQUIRED_TIERS = ("triage", "engineering", "architecture",
                  "escalation", "research", "search")

# The two tiers the harness runs without. They are not checked for being unset —
# unset is their normal state — but a pin on one is checked exactly like any
# other, because a pinned provider that does not serve the model is a 404
# whether or not the tier was optional.
#
# Measured 2026-09-22: `_configured()` read only REQUIRED_TIERS, so pinning
# `ranker:Fireworks,premium:Friendli` against models that WERE set reported
# "pinned to Fireworks but no model is set" — twice, in red, against a correct
# configuration. The instrument had observed "this tier is not in my list" and
# reported "this tier has no model", which is a stronger and different claim
# (convention 26).
#
# The recompute tier joined on 2026-11-13: a 'recompute:' pin was refused
# as "not a tier this harness runs" while the default workflow made three
# recompute calls a run, on whichever provider the router chose.
#
# The reader tier joined on 2026-11-21, a day after it was added to the
# harness (research.py runs it on every long page whenever MODEL_READER is
# set): a 'reader:' pin was refused the same way, and its model's endpoint
# was never looked at.
#
# The progress tier joined with its setting on 2026-12-08 (the owner: the
# progress judge's own model is a fix for the mathematics workflow only).
OPTIONAL_TIERS = ("ranker", "premium", "judge", "recompute", "progress", "decision",
                  "reader", "check")

# The parameters the harness sends, by call path. OpenRouter strips a pinned
# endpoint that does not accept a parameter in the request: "Filter by
# Parameters removed ..." in traces 076, 077, 078 and 082, and on 2026-09-30
# (091 run 2) it removed the escalation pin relace/fp4 and the run died on a
# 404 after paying for eight calls. The endpoints route lists each endpoint's
# supported_parameters, so the check is free.
#
# A hand list, guarded: tests/test_preflight_gate.py builds the real payloads
# through OpenRouterClient.chat_json, .chat and the search lookup and fails
# if these drift from what is actually sent.
CHAT_JSON_PARAMETERS = ("response_format", "max_tokens", "temperature")
CHAT_PARAMETERS = ("max_tokens", "temperature")
# Payload keys that are routing or accounting, not model parameters.
NON_PARAMETER_KEYS = frozenset({"model", "messages", "usage", "provider"})

# Every function name the client is called with, which is what a pin is
# matched on (provider_order_for), not the tier's name in .env. The
# independent pass calls "independent", not "premium" (phases.py). A role on the
# premium tier calls "premium" (owner's ruling, 2026-12-03, #361): run 8 paid
# for three calls and died on a 404 because its 'premium:' pin named a provider
# that does not serve the premium model, and this check had called the pin unused.
# The progress judge calls "progress" only when its tier has a model, else
# "recompute" (OpenRouterClient.progress_function).
CALL_FUNCTIONS = ("triage", "engineering", "architecture", "escalation",
                  "research", "search", "judge", "independent", "ranker",
                  "recompute", "progress", "decision", "reader", "premium", "check")


# A7 (ARCH-20260930-100): temperature is sent on every chat to a model that takes
# it (routing/openrouter.py, model_takes_temperature) but not required of an
# endpoint by this pin check. No trace shows the router stripping an endpoint for
# temperature alone, so its support is reported, not enforced, until one
# does: evidence comes before strictness, as it comes before leniency.
INFORMATIONAL_PARAMETERS = frozenset({"temperature"})

# The functions whose calls send a reasoning option (owner's ruling of 2026-12-08,
# the serving plan: xhigh on every seat but the judge, at max, and the premium
# answer, at high; config.SEAT_EFFORT). An option that turns reasoning off, as the
# asks call, the absence check and the reader send, is still the parameter. The
# recompute samples send none, but the progress judge sends max on the recompute
# tier whenever MODEL_PROGRESS is unset, so recompute stays listed. With
# OPENROUTER_REQUIRE_PARAMETERS on, an endpoint must list reasoning to serve
# them. A hand list, guarded:
# tests/test_preflight_policy.py drives each seat's real call and fails if a
# function sends reasoning and is not listed here, or is listed and sends none.
REASONING_FUNCTIONS = ("triage", "research", "architecture", "engineering",
                       "premium", "recompute", "progress", "check", "reader")


def required_parameters(function: str) -> tuple[str, ...]:
    """What an endpoint must list to pass: the sent set less the
    informational parameters."""
    return tuple(p for p in sent_parameters(function)
                 if p not in INFORMATIONAL_PARAMETERS)


def sent_parameters(function: str) -> tuple[str, ...]:
    """What a call on this function sends. Search is a plain chat (no JSON
    mode); the ranker uses the rerank API, which takes no chat parameters
    (its listwise fallback is best-effort and never fails a run)."""
    if function in ("search", "reader"):
        # The reader's call is a plain chat too. It also sends `reasoning`
        # (off again since the probe of 2026-12-08, research.py), which is NOT
        # listed here: this pin check does not refuse an endpoint for it, a ruling
        # the owner has not made (docs/reviews/2026-11-21-per-profile-pins-and-
        # tuned-prompts.md, questions recorded; tests/test_profile_pin_coverage.py
        # names the gap). With OPENROUTER_REQUIRE_PARAMETERS on, the policy check
        # requires it (REASONING_FUNCTIONS, check_policy), as OpenRouter then does.
        return CHAT_PARAMETERS
    if function in ("ranker", "decision"):
        # The decisions route takes a state and questions, no chat parameters.
        return ()
    return CHAT_JSON_PARAMETERS


@dataclass
class Finding:
    ok: bool
    subject: str
    detail: str

    def __str__(self) -> str:
        return f"[{'ok ' if self.ok else 'FAIL'}] {self.subject:34} {self.detail}"


def _configured() -> dict[str, str]:
    from autornd.config import settings
    return {t: getattr(settings, f"model_{t}", "") or ""
            for t in REQUIRED_TIERS + OPTIONAL_TIERS}


def _pins() -> dict[str, list[str]]:
    """Every tier-scoped entry, each tier with all its providers in order.

    A dict of one provider a tier kept only the last of "engineering:A,
    engineering:B", so the first was never checked (final audit, 2026-12-02,
    on the US provider order)."""
    from autornd.config import settings
    order = settings.openrouter_provider_order or ""
    pins: dict[str, list[str]] = {}
    for entry in order.split(","):
        if ":" not in entry:
            continue
        tier, _, provider = entry.partition(":")
        if provider.strip():
            pins.setdefault(tier.strip(), []).append(provider.strip())
    return pins


def _general_pins() -> list[str]:
    """Entries with no tier, which the client applies to every function
    that has no tier-scoped entry of its own (provider_order_for)."""
    from autornd.config import settings
    order = settings.openrouter_provider_order or ""
    return [p.strip() for p in order.split(",") if p.strip() and ":" not in p]


# Every name a pin can be written under, and the function the client reads it
# for. A pin is matched on the function a call names (provider_order_for). Until
# 2026-12-03 'premium:' was read by no call at all, since the independent pass
# calls 'independent' (phases.py); a role on the premium tier now calls it. Measured 2026-09-30 (096): the old check failed a
# 'judge:' pin with MODEL_JUDGE unset as "no model is set", while the client
# applies that pin to the engineering model, and passed a 'premium:' pin the
# client never applies. A6: the gate refuses exactly what the client would
# fail on.
PIN_FUNCTIONS = ("triage", "engineering", "architecture", "escalation",
                 "research", "search", "judge", "independent", "ranker",
                 "recompute", "progress", "decision", "reader", "premium", "check")


def _function_of(label: str) -> str:
    """The function a target is for. A profile pin's target is labelled
    'profile:function' (check_profile_pins); a plain target is the function."""
    return label.rpartition(":")[2]


def _targets_under(stem: str) -> dict[str, tuple[str, list[str]]]:
    """_call_targets() as the profile with this file stem would resolve it.

    The active profile is swapped for the duration and put back, so the answer is
    the client's own resolution (pins, the engineering fallback, the independent
    model derived from the effective models) and not a second copy of it. A stem
    with no pins, '' included, gives the global resolution every profile reads.
    """
    from autornd.profiles import ProjectProfile, get_profile, set_profile

    previous = get_profile()
    set_profile(ProjectProfile(stem=stem))
    try:
        return _call_targets()
    finally:
        set_profile(previous)


def _pin_target(name: str, models: dict[str, str]) -> tuple[str | None, str]:
    """(the model a call reading this pin asks for, a note). None when no
    call reads the pin. Mirrors OpenRouterClient.get_model and
    independent_model; tests/test_preflight.py holds the mirror to them."""
    if name in REQUIRED_TIERS:
        return models.get(name) or None, ""
    if name == "judge":
        if models.get("judge"):
            return models["judge"], ""
        return (models.get("engineering") or None,
                "MODEL_JUDGE is unset, so the judge calls use the engineering model")
    if name == "independent":
        candidate = models.get("premium") or models.get("architecture") or ""
        if not candidate or candidate == models.get("engineering"):
            return None, ("no independent model (MODEL_PREMIUM and "
                          "MODEL_ARCHITECTURE unset or equal to engineering)")
        return candidate, ""
    if name == "ranker":
        if models.get("ranker"):
            return models["ranker"], ""
        return None, "MODEL_RANKER is unset, so no ranker call is made"
    if name == "recompute":
        # No fallback, as OpenRouterClient.recompute_model has none: an
        # unset tier skips the samples.
        if models.get("recompute"):
            return models["recompute"], ""
        return None, "MODEL_RECOMPUTE is unset, so no recompute call is made"
    if name == "progress":
        # As OpenRouterClient.progress_function: unset, the judge calls the
        # recompute tier, so a 'progress:' pin is read by no call.
        if models.get("progress"):
            return models["progress"], ""
        return None, ("MODEL_PROGRESS is unset, so the progress judge calls the "
                      "recompute tier and reads its 'recompute:' entries")
    if name == "decision":
        if models.get("decision"):
            return models["decision"], ""
        return None, "MODEL_DECISION is unset, so no decision call is made"
    if name == "reader":
        # No fallback: research.py reads long pages with the reader only when
        # the tier has a model, so an unset tier makes no call.
        if models.get("reader"):
            return models["reader"], ""
        return None, "MODEL_READER is unset, so no reader call is made"
    if name == "check":
        # No fallback, as OpenRouterClient.check_model has none.
        if models.get("check"):
            return models["check"], ""
        return None, "MODEL_CHECK is unset, so no check call is made"
    if name == "premium":
        # A role on the premium tier calls it (owner's ruling, 2026-12-03): the
        # premium model, else the architecture model, as get_model resolves it.
        if models.get("premium"):
            return models["premium"], ""
        return (models.get("architecture") or models.get("engineering") or None,
                "MODEL_PREMIUM is unset, so a premium role uses the architecture model")
    return None, ""


async def _fetch(path: str) -> dict:
    """One GET against the provider catalogue. Free, and unauthenticated when no
    key is set, so ids can be checked before a key exists — same reasoning as
    `openrouter._refresh_model_status`."""
    import httpx

    from autornd.config import settings
    headers = {}
    if settings.openrouter_api_key.strip():
        headers["Authorization"] = f"Bearer {settings.openrouter_api_key}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{settings.openrouter_base_url.rstrip('/')}{path}", headers=headers)
        resp.raise_for_status()
        return resp.json()


def _base_model(model: str) -> str:
    """The catalogue id behind a per-request specifier.

    Measured 2026-09-30: `:exacto`-suffixed ids (e.g.
    `moonshotai/kimi-k3:exacto`) are absent from the bulk `/models` listing,
    which carries the plain id only — yet `/models/<exacto-id>/endpoints`
    returns 200 with the same serving list, and InferenceNet served
    kimi-k3-exacto twice that night. The bulk catalogue's silence about a
    suffixed id is not the id not existing; endpoints decide.
    """
    return model.split(":", 1)[0]


def _provider_names(entry: dict) -> set[str]:
    """Every provider identity an endpoint entry carries, normalized.

    Measured 2026-09-30: the endpoints route has (at least) two shapes. Some
    models return a bare `provider_name` (`InferenceNet`); others (Gemini
    3.8 Flash) carry no `provider_name` at all and embed the provider in
    `name` as `"Google AI Studio | google/gemini-3.8-flash-20260902"`.
    Reading only the first shape reported "does not serve" for a pin that
    served live twenty minutes later. Generic rule: collect both, normalize
    both, match on either.
    """
    names: set[str] = set()
    if entry.get("provider_name"):
        names.add(_base_provider(str(entry["provider_name"])))
    name = str(entry.get("name") or "")
    if "|" in name:
        names.add(_base_provider(name.split("|", 1)[0].strip()))
    # Measured 2026-11-12: a third shape. Google's Vertex endpoints carry
    # `provider_name` "Google" and the name a pin is written with only in
    # `tag` ("google-vertex/global"), so a pin that the route lists was
    # reported "does not serve". The tag is the call-time specifier itself;
    # match on it too.
    if entry.get("tag"):
        names.add(_base_provider(str(entry["tag"])))
    return {n for n in names if n}


def _base_provider(pin: str) -> str:
    """The provider name behind a call-time specifier.

    Measured 2026-09-30: pins like `inference-net/fp4` never match the bare
    endpoint names (`InferenceNet`) the endpoints route returns, so every
    quant-suffixed pin FAILed preflight while serving live. The `/fp4` is a
    call-time routing specifier, not part of the name; comparison is on the
    bare name with separators, case and whitespace normalized (the route
    returns `InferenceNet` or `Google AI Studio`, configs write
    `inference-net` or `google-ai-studio`).
    """
    return (pin.split("/", 1)[0].lower().replace("-", "").replace("_", "")
            .replace(" ", ""))


def _serves(endpoints: dict[str, set[str]], model: str, provider: str) -> bool | None:
    """Whether `provider` serves `model`, from the provider names read for it.

    Endpoints are keyed by exact id; a suffixed id resolves to the same serving
    list as its base, so fall back to the base before reporting unresolvable.
    None: the endpoints could not be read.
    """
    serving = endpoints.get(model)
    if serving is None:
        serving = endpoints.get(_base_model(model))
    if serving is None:
        return None
    return _base_provider(provider) in {_base_provider(s) for s in serving}


def check(models: dict[str, str], pins: dict[str, str | list[str]],
          known: set[str], endpoints: dict[str, set[str]],
          general: list[str] | tuple[str, ...] = ()) -> list[Finding]:
    """Pure, so the failure modes above can be simulated in a test. `pins`
    are the tier-scoped entries, `general` the untiered ones."""
    known_base = {_base_model(m) for m in known}
    out: list[Finding] = []
    for tier in REQUIRED_TIERS:
        model = models.get(tier, "")
        if not model:
            out.append(Finding(False, f"model_{tier}", "unset — the harness will refuse to start"))
        elif _base_model(model) not in known_base and model not in endpoints:
            out.append(Finding(False, f"model_{tier}", f"{model} is not in the provider catalogue"))
        else:
            out.append(Finding(True, f"model_{tier}", model))
    def serves(model: str, provider: str) -> bool | None:
        return _serves(endpoints, model, provider)

    for name, provider in ((n, p) for n, ps in pins.items()
                           for p in ([ps] if isinstance(ps, str) else ps)):
        subject = f"pin {name}"
        if name not in PIN_FUNCTIONS + OPTIONAL_TIERS:
            out.append(Finding(False, subject, (
                f"pinned to {provider} but '{name}' is not a tier this harness "
                f"runs — check the spelling against "
                f"{', '.join(PIN_FUNCTIONS)}")))
            continue
        model, note = _pin_target(name, models)
        if model is None:
            if name in REQUIRED_TIERS:
                out.append(Finding(False, subject,
                                   f"pinned to {provider} but no model is set"))
            else:
                # Informational: no call reads this pin, so nothing can fail
                # on it (A6). Said so, rather than passed silently.
                out.append(Finding(True, subject,
                                   f"unused — pinned to {provider}, but {note}"))
            continue
        why = f" ({note})" if note else ""
        served = serves(model, provider)
        if served is None:
            out.append(Finding(False, subject,
                               f"cannot resolve endpoints for {model}{why}"))
        elif not served:
            out.append(Finding(False, subject, (
                f"{provider} does not serve {model} — with fallbacks disabled "
                f"this is a 404{why}")))
        else:
            out.append(Finding(True, subject, f"{provider} serves {model}{why}"))
    # General entries apply to every function with no tier entry of its own,
    # as provider_order_for reads them. The router tries them in order, so a
    # call fails only when none of them serves its model.
    for function in PIN_FUNCTIONS if general else ():
        if function in pins:
            continue
        model, note = _pin_target(function, models)
        if model is None:
            continue
        subject = f"pin {function} (general)"
        verdicts = {p: serves(model, p) for p in general}
        serving = [p for p, v in verdicts.items() if v]
        why = f" ({note})" if note else ""
        if serving:
            out.append(Finding(True, subject, f"{serving[0]} serves {model}{why}"))
        elif any(v is None for v in verdicts.values()):
            out.append(Finding(False, subject,
                               f"cannot resolve endpoints for {model}{why}"))
        else:
            out.append(Finding(False, subject, (
                f"none of {', '.join(general)} serves {model} — with fallbacks "
                f"disabled this is a 404{why}")))
    from autornd.routing.openrouter import provider_fallbacks_allowed
    if provider_fallbacks_allowed():
        out.append(Finding(True, "fallbacks", "preferred-first failover open (OPENROUTER_PROVIDER_FALLBACKS)"))
    return out


def _call_targets() -> dict[str, tuple[str, list[str]]]:
    """function -> (model, provider order), resolved exactly as a call is.

    The model comes from the client's own lookup (so an unset judge tier
    resolves to the engineering model, as the judging nodes do), and the
    order from provider_order_for, which reads tier-scoped AND general pins.
    A function the harness cannot reach is left out: the ranker and the reader
    with no model, the independent pass with no independent model.

    Resolved for the ACTIVE profile, so its own PROFILE_MODELS pins count; see
    _targets_under for a profile that is not the active one.
    """
    from autornd.config import settings
    from autornd.routing.openrouter import OpenRouterClient, provider_order_for
    from autornd.routing.pins import tier_model

    client = OpenRouterClient(api_key="preflight")
    targets: dict[str, tuple[str, list[str]]] = {}
    for function in CALL_FUNCTIONS:
        if function == "ranker":
            model = tier_model("ranker", settings.model_ranker) or ""
        elif function == "reader":
            model = tier_model("reader", settings.model_reader) or ""
        elif function == "independent":
            model = client.independent_model() or ""
        elif function == "recompute":
            model = client.recompute_model() or ""
        elif function == "progress":
            # Only when the tier has a model: unset, the judge is the recompute seat.
            model = client.progress_model() or ""
        elif function == "check":
            model = client.check_model() or ""
        elif function == "decision":
            model = client.decision_model() or ""
        else:
            model = client.get_model(function)
        if model:
            targets[function] = (model, provider_order_for(function))
    return targets


def check_profile_pins(pins: dict, stems: list[str] | tuple[str, ...],
                       known: set[str],
                       endpoints: dict[str, set[str]]) -> list[Finding]:
    """Pure: is every PROFILE_MODELS pin read by a profile, real, and served?

    One finding per pin. A pin whose profile has no file is read by nothing,
    so a typo in the profile's name would run that profile on the global model
    without a word: it fails, naming the profiles that exist. A pin without a
    provider is reported, not failed: the router decides who serves it, and no
    provider order is applied to it (autornd/routing/pins.py).
    """
    known_base = {_base_model(m) for m in known}
    out: list[Finding] = []
    for stem, tiers in pins.items():
        for tier, pin in tiers.items():
            subject = f"pin {stem}:{tier}"
            if stem not in stems:
                out.append(Finding(False, subject, (
                    f"no profile file '{stem}.yaml' (the profiles are "
                    f"{', '.join(stems)}): nothing reads this pin, so '{stem}' "
                    f"would run on the global model")))
            elif _base_model(pin.model) not in known_base and pin.model not in endpoints:
                out.append(Finding(False, subject,
                                   f"{pin.model} is not in the provider catalogue"))
            elif not pin.provider:
                out.append(Finding(True, subject, (
                    f"{pin.model}; no provider named, so the router decides and "
                    f"OPENROUTER_PROVIDER_ORDER is not applied to it")))
            else:
                served = _serves(endpoints, pin.model, pin.provider)
                if served is None:
                    out.append(Finding(False, subject,
                                       f"cannot resolve endpoints for {pin.model}"))
                elif not served:
                    out.append(Finding(False, subject, (
                        f"{pin.provider} does not serve {pin.model} — with "
                        f"fallbacks disabled this is a 404")))
                else:
                    out.append(Finding(True, subject,
                                       f"{pin.provider} serves {pin.model}"))
    return out


def _select(listing: list[dict], pin: str) -> list[dict] | None:
    """The endpoints a pin selects, matched the way the router matches.

    Measured 2026-09-30 (091 run 8): the pin `google` matched no endpoint
    of a model whose endpoint tags were google-ai-studio[/flex|/priority]
    and google-vertex/global[...], and the router removed all of them. It
    matches slugs, not display names (Vertex's provider_name is "Google").
    So: an endpoint whose tag equals the pin; failing that, those whose
    tag's first segment equals it. Case is ignored: pins written Nebius and
    DigitalOcean served live against nebius/fp8 and digitalocean. None when
    the listing carries no tags at all, which leaves the match blind.
    """
    wanted = pin.strip().lower()
    tagged = [(e, str(e.get("tag") or "").strip().lower()) for e in listing]
    if not any(tag for _, tag in tagged):
        return None
    exact = [e for e, tag in tagged if tag == wanted]
    if exact:
        return exact
    return [e for e, tag in tagged if tag.split("/", 1)[0] == wanted]


def _temperature_finding(function: str, provider: str, model: str,
                         listings: dict[str, list[dict]]) -> Finding:
    """A7: whether the pinned endpoint lists temperature. Informational, so
    always ok; present, absent or blind, never silent."""
    listing = listings.get(model)
    selected = _select(listing, provider) if listing is not None else None
    listed = [e for e in (selected or []) if "supported_parameters" in e]
    if not listed:
        state = "blind — the endpoint listing cannot say"
    elif any("temperature" in (e.get("supported_parameters") or []) for e in listed):
        state = "present"
    else:
        state = "absent"
    return Finding(True, f"temperature {function} via {provider}",
                   f"{state} (informational, A7: not required until a trace "
                   f"shows the router stripping an endpoint for it)")


def check_temperature(targets: dict[str, tuple[str, list[str]]],
                      listings: dict[str, list[dict]]) -> list[Finding]:
    """Pure, A7: one informational finding per (function, pinned provider)
    whose call sends temperature. Kept apart from check_parameters, whose
    findings decide the gate."""
    return [_temperature_finding(label, provider, model, listings)
            for label, (model, order) in targets.items()
            if INFORMATIONAL_PARAMETERS & set(sent_parameters(_function_of(label)))
            for provider in order]


def check_parameters(targets: dict[str, tuple[str, list[str]]],
                     listings: dict[str, list[dict]]) -> list[Finding]:
    """Pure: does every pinned endpoint accept what the harness sends?

    One finding per (function, pinned provider). An unpinned function is
    reported and does not fail. A listing that cannot say (no listing, no
    tags, no supported_parameters field) is BLIND and fails: no evidence
    must never be reported as no problem (convention 28).
    """
    out: list[Finding] = []
    for label, (model, order) in targets.items():
        function = _function_of(label)
        sent = required_parameters(function)
        if not order:
            out.append(Finding(True, f"params {label}",
                               "unpinned — parameter support depends on the "
                               "router's choice"))
            continue
        for provider in order:
            subject = f"params {label} via {provider}"
            if not sent:
                out.append(Finding(True, subject,
                                   "rerank API — sends no chat parameters"))
                continue
            listing = listings.get(model)
            if listing is None:
                out.append(Finding(False, subject, (
                    f"blind — no endpoint listing for {model}, so whether "
                    f"{provider} accepts {', '.join(sent)} is unknown")))
                continue
            selected = _select(listing, provider)
            if selected is None:
                out.append(Finding(False, subject, (
                    f"blind — the listing for {model} carries no endpoint "
                    f"tags to match {provider} against")))
                continue
            if not selected:
                tags = sorted({str(e.get("tag")) for e in listing})
                out.append(Finding(False, subject, (
                    f"{provider} selects no endpoint of {model} (tags: "
                    f"{', '.join(tags)}) — the router removes every candidate")))
                continue
            listed = [e for e in selected if "supported_parameters" in e]
            tags = ", ".join(str(e.get("tag")) for e in selected)
            if not listed:
                out.append(Finding(False, subject, (
                    f"blind — {tags} carries no supported_parameters, so "
                    f"whether it accepts {', '.join(sent)} is unknown")))
                continue
            accepting = [e for e in listed
                         if set(sent) <= set(e.get("supported_parameters") or [])]
            if accepting:
                out.append(Finding(True, subject, (
                    f"{', '.join(str(e.get('tag')) for e in accepting)} "
                    f"accepts {', '.join(sent)}")))
                continue
            missing = sorted(set(sent) - set().union(
                *(set(e.get("supported_parameters") or []) for e in listed)))
            out.append(Finding(False, subject, (
                f"{tags} for {model} does not list {', '.join(missing)}; the "
                f"harness sends {', '.join(sent)} on '{function}' and the "
                f"router strips an endpoint it filters by parameters")))
    return out


def policy_parameters(function: str, model: str,
                      reasons: dict[str, bool] | None = None,
                      temperatures: dict[str, bool] | None = None) -> tuple[str, ...]:
    """What an endpoint must list to serve a call while require_parameters is on.

    Every parameter the call sends, temperature included, since OpenRouter then
    filters on all of them; but no temperature, nor reasoning where the call sends
    it, when the catalogue lists the model without it, since the client then sends
    none (routing/openrouter.py, model_takes_temperature and model_can_reason).
    """
    sent = list(sent_parameters(function))
    tempered = (temperatures or {}).get(
        model, (temperatures or {}).get(_base_model(model), True))
    if not tempered:
        sent = [p for p in sent if p != "temperature"]
    listed = (reasons or {}).get(model, (reasons or {}).get(_base_model(model), True))
    if function in REASONING_FUNCTIONS and listed:
        sent.append("reasoning")
    return tuple(sent)


def _quantization(endpoint: dict) -> str:
    """An endpoint's precision as the listing gives it; none given is unknown."""
    return str(endpoint.get("quantization") or "unknown").strip().lower()


def _tag(endpoint: dict) -> str:
    return str(endpoint.get("tag") or endpoint.get("provider_name") or "an untagged endpoint")


def _policy_rules(function: str, model: str, preferences: dict,
                  reasons: dict[str, bool] | None,
                  temperatures: dict[str, bool] | None = None
                  ) -> list[tuple[str, str, object]]:
    """The rules of the policy a call is sent with, in the order they are read:
    (a short name, the rule in full, why it removes an endpoint or None)."""
    rules: list[tuple[str, str, object]] = []
    floor = preferences.get("quantizations")
    if floor:
        allowed = set(floor)

        def below(endpoint: dict, allowed=allowed) -> str | None:
            quantization = _quantization(endpoint)
            return None if quantization in allowed else f"{_tag(endpoint)} is {quantization}"

        rules.append(("the floor", f"the precision floor ({', '.join(floor)})", below))
    if preferences.get("require_parameters"):
        needed = policy_parameters(function, model, reasons, temperatures)

        def lacking(endpoint: dict, needed=needed) -> str | None:
            if "supported_parameters" not in endpoint:
                return f"{_tag(endpoint)} lists no parameters"
            missing = sorted(set(needed) - set(endpoint.get("supported_parameters") or []))
            return f"{_tag(endpoint)} does not list {', '.join(missing)}" if missing else None

        if needed:
            rules.append(("require_parameters",
                          f"require_parameters ({', '.join(needed)})", lacking))
    return rules


def _apply(candidates: list[dict], rules: list[tuple[str, str, object]]
           ) -> tuple[list[dict], list[str], str | None]:
    """The rules in order: what survives them all, why each removed endpoint went,
    and the rule in full that removed the last one (None while one survives)."""
    remaining = list(candidates)
    removed: list[str] = []
    for short, full, why in rules:
        verdicts = [why(e) for e in remaining]
        removed += [f"{short}: {v}" for v in verdicts if v is not None]
        remaining = [e for e, v in zip(remaining, verdicts) if v is None]
        if not remaining:
            return [], removed, full
    return remaining, removed, None


def _closing(subject: str, model: str, candidates: list[dict],
             rules: list[tuple[str, str, object]]) -> Finding:
    """The seat's one closing line: how many endpoints qualify, or which rule
    removed the last one."""
    if not candidates:
        return Finding(False, subject, f"no endpoint of {model} qualifies — the order selects none")
    left, removed, last = _apply(candidates, rules)
    gone = f"; removed: {'; '.join(removed)}" if removed else ""
    if last:
        return Finding(False, subject, (
            f"no endpoint of {model} qualifies — {last} removed the last{gone}"))
    tags = ", ".join(f"{_tag(e)} ({_quantization(e)})" for e in left)
    return Finding(True, subject, (
        f"{len(left)} of {len(candidates)} endpoints of {model} qualify: {tags}{gone}"))


def check_policy(targets: dict[str, tuple[str, list[str]]],
                 listings: dict[str, list[dict]],
                 reasons: dict[str, bool] | None = None,
                 temperatures: dict[str, bool] | None = None) -> list[Finding]:
    """Pure: does every seat keep an endpoint under the owner's serving policy?

    The serving plan of 2026-12-08 (its rollout, step 2): with fallbacks off,
    OpenRouter answers 404 when no endpoint passes every rule, and that must never
    happen mid-run. A seat's candidates are the endpoints its order selects when
    the order is the allow-list (fallbacks off), else every endpoint its model has;
    an exempt model with no pin goes unordered, as its calls do. The rules are read
    as the call sends them (provider_preferences): the precision floor, unless the
    tier is skipped, then require_parameters, with reasoning where the seat sends
    it. An order entry the rules leave with nothing fails, naming the rule; each
    seat ends with one line, how many endpoints qualify or which rule removed the
    last. Data collection and zero retention are not in the endpoint listing, so
    the capped probe checks them. Nothing at all when no policy is set.
    """
    from autornd.routing.openrouter import (exemption_warnings, policy_exempt_models,
                                            policy_in_force, provider_fallbacks_allowed,
                                            provider_preferences)
    if not policy_in_force():
        return []
    out = [Finding(True, "policy exempt", line) for line in exemption_warnings()]
    for label, (model, order) in targets.items():
        function = _function_of(label)
        preferences = provider_preferences(function, model) or {}
        if model.lower() in policy_exempt_models() and "order" not in preferences:
            order = []
        subject = f"policy {label}"
        listing = listings.get(model)
        if listing is None:
            listing = listings.get(_base_model(model))
        if listing is None:
            out.append(Finding(False, subject, (
                f"blind — no endpoint listing for {model}, so whether any "
                f"endpoint passes the policy is unknown")))
            continue
        rules = _policy_rules(function, model, preferences, reasons, temperatures)
        if order and not provider_fallbacks_allowed():
            candidates: list[dict] = []
            for entry in order:
                selected = _select(listing, entry)
                if not selected:
                    # Blind or empty: check_parameters reports it for a pinned seat.
                    continue
                _, removed, last = _apply(selected, rules)
                if last:
                    out.append(Finding(False, f"{subject} via {entry}", (
                        f"{last} removes every endpoint it selects: "
                        f"{'; '.join(removed)}")))
                candidates += [e for e in selected if e not in candidates]
        else:
            candidates = list(listing)
        out.append(_closing(subject, model, candidates, rules))
    out.append(Finding(True, "policy data rules", (
        "data collection and zero retention are not in the endpoint listing; "
        "the capped probe checks them")))
    return out


async def run() -> list[Finding]:
    from autornd.profiles import list_profiles
    from autornd.routing.pins import pins_by_profile

    models, pins, general = _configured(), _pins(), _general_pins()
    # What every profile reads for a tier it has not pinned, then, for each
    # profile that has pins, only the calls its pins change (labelled
    # 'profile:function'). The run is checked whichever profile is active.
    profile_pins = pins_by_profile()
    targets = _targets_under("")
    baseline = dict(targets)
    for stem in profile_pins:
        for function, target in _targets_under(stem).items():
            if target != baseline.get(function):
                targets[f"{stem}:{function}"] = target
    pin_models = {pin.model for tiers in profile_pins.values() for pin in tiers.values()}
    catalogue = (await _fetch("/models")).get("data", [])
    known = {m["id"] for m in catalogue}
    # Which models the catalogue says can reason, as the client reads it at start
    # (routing/openrouter.py, model_can_reason): a model listed without reasoning
    # is sent none, so no endpoint of it is asked to take it.
    reasons = {m["id"]: "reasoning" in m["supported_parameters"] for m in catalogue
               if isinstance(m.get("supported_parameters"), list) and m["supported_parameters"]}
    # And which take a temperature, read the same way (model_takes_temperature).
    temperatures = {m["id"]: "temperature" in m["supported_parameters"] for m in catalogue
                    if isinstance(m.get("supported_parameters"), list)
                    and m["supported_parameters"]}
    endpoints: dict[str, set[str]] = {}
    listings: dict[str, list[dict]] = {}
    # The model each pin lands on, as the client resolves it (A6): a 'judge:'
    # pin with MODEL_JUDGE unset lands on the engineering model.
    named = list(pins) + (list(PIN_FUNCTIONS) if general else [])
    pinned_models = {_pin_target(n, models)[0] for n in named} - {None, ""}
    targeted = {model for model, order in targets.values() if order}
    from autornd.routing.openrouter import policy_in_force
    if policy_in_force():
        # Every seat's endpoints, not only the pinned ones: under the serving policy
        # an unpinned seat can lose every endpoint too (the serving plan, 2026-12-08).
        targeted |= {model for model, _ in targets.values()}
    for model in pinned_models | targeted | pin_models:
        # Ask the endpoints route for every pinned model, INCLUDING ones absent
        # from /models. Measured 2026-09-22: `qwen/qwen3-reranker-8b` is not in
        # /models at all — that route lists chat models, and a reranker is not
        # one — yet /models/qwen/qwen3-reranker-8b/endpoints resolves to
        # Fireworks perfectly well. Skipping on `known` reported "cannot resolve
        # endpoints" for a model whose endpoints were one request away. The
        # catalogue's silence about a model was being read as the model not
        # existing, which is the same shape as the bug above it.
        try:
            data = (await _fetch(f"/models/{model}/endpoints")).get("data", {})
        except Exception:
            continue                      # left unresolved, and reported as such
        listings[model] = list(data.get("endpoints", []))
        if model in pinned_models or model in pin_models:
            names: set[str] = set()
            for e in listings[model]:
                names |= _provider_names(e)
            endpoints[model] = names
    return (check(models, pins, known, endpoints, general)
            + check_profile_pins(profile_pins, list_profiles(), known, endpoints)
            + check_parameters(targets, listings)
            + check_temperature(targets, listings)
            + check_policy(targets, listings, reasons, temperatures))


def main() -> int:
    findings = asyncio.run(run())
    for f in findings:
        print(f)
    bad = [f for f in findings if not f.ok]
    print(f"\n{len(findings) - len(bad)} ok, {len(bad)} failing")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
