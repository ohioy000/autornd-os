import os
import re
from pathlib import Path
from typing import NamedTuple

from pydantic import ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings

# Ruling D55 (7): a workflow renamed, old name to new. Used only to word the
# refusal of an old name, in the setting and in a request. It never resolves
# one: there is no alias.
RENAMED_WORKFLOWS = {"engineering-rnd": "full-team"}


# Settings that were removed, by name. The lookup that reads the documents is
# the only lookup now; the second request for documents and the withholding
# of unverified answers were measured and taken out (owner, 2026-11-16).
RETIRED_SETTINGS = frozenset({
    "lookup_reads_documents", "lookup_documents_ask_again",
    "lookup_withhold_unverified",
})


# The tiers a profile may pin: every tier a setting names, the six required and the eight
# optional. Not 'independent': that one is derived from the premium and architecture tiers
# (OpenRouterClient.independent_model), so pinning it would name a model the harness works
# out for itself. Pin premium or architecture instead.
PINNABLE_TIERS = (
    "triage", "engineering", "architecture", "escalation", "research", "search",
    "ranker", "premium", "judge", "recompute", "progress", "reader", "decision", "check",
)

# The precisions OpenRouter's provider.quantizations accepts, as its routing
# documentation lists them (read 2026-12-08). OPENROUTER_QUANTIZATIONS may name
# only these, so a typo stops the server instead of leaving a seat with no
# provider at its first call.
QUANTIZATIONS = (
    "int4", "int8", "fp4", "mxfp4", "nvfp4", "fp6", "fp8", "mxfp8", "fp16",
    "bf16", "fp32", "unknown",
)

# The serving-policy settings, in the order the refusal at start names them.
SERVING_POLICY_SETTINGS = (
    "openrouter_quantizations", "openrouter_quantizations_skip",
    "openrouter_require_parameters", "openrouter_data_collection",
    "openrouter_zdr", "openrouter_policy_exempt",
)

# The reasoning effort a seat asks for (owner's ruling of 2026-12-08, the serving
# plan): xhigh on every seat, "chosen as the safest for price", but the progress
# judge (max, engine/progress.py JUDGE_EFFORT) and the premium answer (high,
# engine/phases.py PREMIUM_EFFORT); the check asks for its own level (low since
# 2026-12-10, engine/compute_check.py CHECK_EFFORT), and the recompute
# samples send no reasoning option, so the model's own default decides (owner,
# later on 2026-12-08: first thinking off, a simple step that should not think
# long, then the default again after the probe; engine/phases.py run_recompute).
# It replaces the ruling of 21 November (research at medium). OpenRouter gives a
# budget model about 95% of a call's token ceiling at xhigh, so each seat whose
# ceiling would leave its reply too little room has it raised with the effort
# (research, asks, the reader and the absence check, to 65,536). After the
# 12-request probe of 2026-12-08, on the owner's go-ahead to set each seat from its
# numbers, the asks call and the page reader are off again, as they were before the
# plan: at xhigh each ran out of tokens with nothing written (2 of 12 asks calls, 3
# of 65 reader calls), while off the asks call never failed from 3 to 7 December
# and 14,244 reader calls cost '$2.22' in all (engine/phases.py run_asks,
# knowledge/research.py _read_chunk). The absence check's words call is off again
# too, on the owner's word the same day: in run 22 (CAL1) it spent its whole
# 65,536-token ceiling at xhigh and wrote nothing (knowledge/absence.py
# name_terms). Every other seat was served at its level and keeps it. Sent only to
# a model whose catalogue entry lists reasoning (routing/openrouter.py,
# model_can_reason).
SEAT_EFFORT = "xhigh"


def setting_list(raw: str) -> list[str]:
    """A comma-separated setting as its stripped, lower-case, non-empty parts."""
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


class ProfilePin(NamedTuple):
    """One profile's own model for one tier, and the provider that serves it ('' for none)."""

    model: str
    provider: str = ""


def parse_profile_models(raw: str) -> dict[str, dict[str, ProfilePin]]:
    """PROFILE_MODELS as {profile file stem: {tier: ProfilePin}}.

        legal:engineering=vendor/legal-model@vendor,finance:triage=vendor/other-model

    A malformed entry raises ValueError with a sentence that names it. Nothing is guessed: an
    entry that did not parse would otherwise run a profile on the wrong model without a word.
    The model id is split off at the first '=' and the provider at the '@', so an id that
    carries a ':variant' reads as written.
    """
    out: dict[str, dict[str, ProfilePin]] = {}
    shape = "Write <profile>:<tier>=<model-id>[@<provider>]"
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        head, equals, value = entry.partition("=")
        if not equals:
            raise ValueError(f"'{entry}' has no '='. {shape}.")
        profile, colon, tier = head.partition(":")
        profile, tier = profile.strip(), tier.strip().lower()
        if not colon or not profile or not tier:
            raise ValueError(f"'{entry}' does not start with <profile>:<tier>. {shape}.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", profile):
            raise ValueError(
                f"'{entry}': '{profile}' is not a profile file name (letters, digits, '_', "
                f"'-' and '.', without the '.yaml').")
        if tier == "independent":
            raise ValueError(
                f"'{entry}': 'independent' follows from the premium and architecture tiers; "
                f"pin one of those instead.")
        if tier not in PINNABLE_TIERS:
            raise ValueError(
                f"'{entry}': '{tier}' is not a tier a profile can pin. "
                f"The tiers are {', '.join(PINNABLE_TIERS)}.")
        value = value.strip()
        if value.count("@") > 1:
            raise ValueError(f"'{entry}' has more than one '@'. {shape}.")
        model, at, provider = value.partition("@")
        model, provider = model.strip(), provider.strip()
        if "/" not in model or any(ch.isspace() for ch in model):
            raise ValueError(
                f"'{entry}': the model id must look like vendor/name, with a '/' and no "
                f"spaces (got '{model}').")
        if at and not provider:
            raise ValueError(f"'{entry}' ends in '@' with no provider after it.")
        if any(ch.isspace() for ch in provider):
            raise ValueError(f"'{entry}': the provider '{provider}' has a space in it.")
        pins = out.setdefault(profile, {})
        if tier in pins:
            raise ValueError(f"'{profile}:{tier}' is pinned twice.")
        pins[tier] = ProfilePin(model, provider)
    return out


class Settings(BaseSettings):
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    database_url: str = "sqlite+aiosqlite:///./autornd.db"

    # Loopback, because AutoRnD has no rate limiting and spends real money:
    # the safe default is the one that cannot be reached from another machine.
    # Read only when launching via `python -m autornd.main` — the bundled
    # Dockerfile passes --host 0.0.0.0 on its own command line, so containers
    # are unaffected. Serving a LAN from the module entry point now needs
    # API_HOST=0.0.0.0 set deliberately. This was 0.0.0.0 since the initial
    # commit while both .env.example and the README said it defaulted to
    # loopback; the documents were right about what it should be.
    api_host: str = "127.0.0.1"
    api_port: int = 8100

    log_level: str = "INFO"

    # AutoRnD ships no model defaults — it is a harness, not a model recommendation.
    # Every tier must name a model your provider serves. See .env.example.
    model_triage: str = ""
    model_engineering: str = ""
    model_architecture: str = ""
    model_escalation: str = ""
    # Research is core, not an enhancement. Grounding a request in real
    # documentation and looking up what that documentation does not cover is
    # the thing that separates this from a model with a checklist — and a
    # measured run showed a capable model confabulating a component and an RF
    # limit with full confidence. There is no confidence signal to gate that
    # on, so the lookup is not optional.
    model_research: str = ""
    model_search: str = ""
    # Ranking only improves the order of retrieved context; without it,
    # retrieval falls back to embedding distance. A degradation, not a break.
    model_ranker: str = ""
    model_premium: str = ""
    # The heterogeneous judge (Ruling D35). When set, the implementation-judging
    # nodes — domain_review, validate, review, rework_review — run on THIS model
    # instead of the engineering tier, so a different pretraining lineage reviews
    # the work rather than the model that produced it grading its own blind spots.
    # Optional: unset means those nodes fall back to the engineering tier (the
    # prior homogeneous behaviour), so nothing breaks when it is empty.
    model_judge: str = ""
    # The recompute tier (Ruling D53): blind recomputation of an
    # answer's typed results, as three samples on the
    # answer-and-recompute workflow, voted into a note that never
    # blocks, routes or revises. Optional like the premium tier:
    # unset means the recompute node skips — a skip is recorded,
    # never read as a pass — and the workflow runs without it.
    model_recompute: str = ""
    # The progress tier (the owner, 2026-12-08): the model that judges whether
    # exhaustive_deep's answer is still improving. The judge ran on the recompute
    # tier, so naming its new model there moved the general recompute samples off
    # their own model and onto the answer model, which the owner had not asked
    # for: the new judge was a fix for the mathematics workflow, not for the whole
    # harness. Optional: unset, the judge runs on the recompute tier as before.
    model_progress: str = ""
    # The reader tier (owner's ruling, 2026-11-20): small, fast models read the
    # long pages a lookup fetched, many at once, one call a stretch of the page,
    # and copy back the words that bear on the question. Optional like the
    # premium tier: unset, a lookup hands on the stretches chosen by shared
    # words alone, as it always did. It reads and copies; it never summarises,
    # and every stretch it returns is put through the same quote check.
    model_reader: str = ""
    # The check tier (owner's ruling, 2026-12-03): a second model writes a
    # program that tests a mathematics answer's claims, from the question and
    # the answer, and the harness runs it with no network (engine/compute_check.py).
    # Optional: unset, the check node skips and records why.
    model_check: str = ""
    # The check runs model-written code on this machine, so it is off until the
    # owner turns it on here (G-3), whatever model is set.
    compute_check_enabled: bool = False
    # The longest the check's program may run, in seconds, and the most memory
    # it may hold, in megabytes. Chosen, not measured: an exact count of a
    # finite structure at the sizes a question names, not a search.
    compute_check_seconds: int = 120
    compute_check_memory_mb: int = 2048
    # The check model's own output ceiling, reasoning included (owner, 2026-12-07).
    # At its top effort it spent the whole 32,768-token plan ceiling thinking on
    # R1's answer and returned no text (run 4 on kaylab); at 65,536 it returned
    # its review twice (run 5). Billed only when used.
    compute_check_max_tokens: int = 65536
    # Folders of mathematics software the check's program may use, comma
    # separated, highest priority first (owner, 2026-12-07): a conda env such as
    # kaymath (GAP with FinInG, nauty, bliss, SAT solvers, pysat), a SageMath env,
    # an elan home for Lean. Each is bound read-only into the shut-in root at its
    # own path and its bin put on the program's PATH; the program sees nothing
    # else outside /usr. Empty: the program has the system's /usr only, as before.
    compute_check_tool_dirs: str = ""
    # The decision tier: a decision model, which returns typed answers with
    # probabilities and no text, asked a few narrow questions about a
    # finished answer and recorded as notes. Nothing routes on them (owner,
    # 2026-11-13: record first, and give a note a role only if a measurement
    # shows it tracks correctness). Optional like the recompute tier: unset
    # means the node skips and records the skip.
    model_decision: str = ""

    # Pin which upstream serves requests, comma separated, highest first. Empty
    # means the provider decides, which favours availability over
    # reproducibility — and the two are not the same: a model id served by a
    # different provider produced shorter replies, a 30x lower price and
    # different risk classifications between two runs of one eval suite.
    openrouter_provider_order: str = ""

    # Preferred-first failover beyond the pin. Empty/false (default) keeps
    # hard pins: the router serves ONLY the named providers and 404s when
    # its filters strip them all — measured 2026-09-26 on four traces
    # (076/077/078/082), where the same 112768-token ask 404d pinned and
    # served first try with fallbacks allowed, through the pin itself.
    # Set to 1/true to let the router fail over instead of 404ing. The
    # pin is still tried first; who answers is recorded per call, so the
    # ledger keeps attribution. Owner config (like the order itself).
    openrouter_provider_fallbacks: str = ""

    # The serving policy, on the owner's rulings of 2026-12-08: "fp8 min if not
    # 16 when available", "always us when possible and never shared data", and
    # MiniMax excepted while it is under test. Each setting is a field of the
    # request's provider object (routing/openrouter.py, provider_preferences),
    # and each is empty by default, so with none set every request is the one
    # sent before. The owner sets them in .env (G-3).
    #
    # Why all of them together, from the OpenRouter log of December (88,161
    # calls): GLM 5.3's 194 December calls all went to Together, which declares
    # no precision; a third came back as one token, and every one reported 0
    # reasoning tokens though the harness asked for medium effort. In November
    # the same model on Wafer's fp4 endpoint returned one token on none of 5,598
    # calls, so the floor alone fixes neither failure. The step-5 judge's 11
    # calls on Together also reported 0 reasoning tokens at xhigh, and the one
    # call StepFun served itself did reason. require_parameters is the part that
    # keeps a call off a provider that drops a parameter we send.
    #
    # Only endpoints at these precisions (provider.quantizations), from
    # QUANTIZATIONS above: the ruling's value is fp8,mxfp8,fp16,bf16,fp32, which
    # leaves out fp4, mxfp4, nvfp4, fp6, int4, int8 and unknown.
    openrouter_quantizations: str = ""
    # Tiers that get no precision floor. For closed models served only by their
    # maker, whose endpoints list no precision (the ruling names search and
    # decision); the maker's own serving is the real model.
    openrouter_quantizations_skip: str = ""
    # On: only providers that support every parameter the call sends, reasoning
    # and response_format included (provider.require_parameters).
    openrouter_require_parameters: bool = False
    # allow or deny (provider.data_collection). deny: never a provider that
    # stores data non-transiently or may train on it.
    openrouter_data_collection: str = ""
    # Tiers served only with zero data retention (provider.zdr), or all.
    # Stricter than deny; set per tier once preflight shows a qualifying
    # endpoint keeps no data.
    openrouter_zdr: str = ""
    # Model ids exempt from the data rules and from OPENROUTER_PROVIDER_ORDER,
    # comma separated: the owner's temporary exception for a model under test
    # whose only provider is outside the US and whose data practice is not
    # known. The precision floor and require_parameters still apply to it. The
    # server and preflight name every exempt model at start, every time, so an
    # exception cannot be forgotten; remove the line when the test ends.
    openrouter_policy_exempt: str = ""

    max_iterations: int = 5

    # How many times review may send work back before the run escalates.
    # Measured §15.1: three of four traces ended blocked at review (n=1 each),
    # with the findings unread by anything downstream. A round costs about one
    # body pass, $0.02-0.05 [derived: §15.2 per-trace cost], and exhaustion
    # routes to the escalation autopsy rather than looping — review and
    # implement can disagree indefinitely, the graph cannot.
    review_rework_attempts: int = 2

    # The plan node ran at Specialist.run's 16,384 default, with no setting of
    # its own, while every serving of the planning model advertises a ceiling
    # above 262,000. On hard requests it burned seven full-budget retries
    # returning nothing (§14.1) — the same shape as validate at 3000 tokens
    # (§6.4), where a reasoning model spent the whole budget thinking and
    # emitted no text. A ceiling is billed only when used, so headroom costs
    # nothing on the runs that were already fine, and one 32k success is
    # cheaper than seven 16k failures.
    plan_max_tokens: int = 32768
    escalation_max_tokens: int = 16384

    # The research tier (query expansion, the briefing, the request scoping)
    # ran at chat_json's 16,384 default. Measured 2026-11-20/21 on the hold-out
    # questions: at the provider's default reasoning the scoping call spent
    # 4,000 to 10,500 tokens, and on X12 15,000 to 30,400, returning nothing
    # twice at the cap (182 s and '$0.023' each) before a third try just fit
    # under it. Owner's ruling of 2026-11-21: correctness first, so give the tier
    # room. A ceiling is billed only when used, so this costs nothing on the calls
    # that were already fine; the scoping call also asked for medium effort, which
    # used 650 to 1,030 tokens, so the room was a margin and not the working size.
    # Owner's ruling of 2026-12-08 (the serving plan): the tier asks for xhigh now
    # (config.SEAT_EFFORT), and at xhigh about 31,000 of 32,768 tokens could go to
    # reasoning, leaving about 1,600 for the briefing, so the ceiling is raised with
    # the effort to 65,536.
    research_max_tokens: int = 65536

    # Validate judges work; it does not redo it. Measured against live models
    # an unbounded validator produced 15k output tokens for a green/red verdict,
    # taking three minutes and costing more than the implementation it checked.
    #
    # 3000 was too tight, though, and tight in the worst way: the default
    # engineering tier is a reasoning model, and on a hard request it spent the
    # whole 3000 on reasoning and emitted nothing — three times, so the run
    # failed having paid for 9000 tokens of nothing. A ceiling is only billed
    # when it is used, so raising it costs nothing on the runs that were already
    # fine and rescues the ones that were not. Still far below the 15k an
    # unbounded validator reached.
    validate_max_tokens: int = 8000

    # Ceiling for the judge tier's nodes (domain_review, validate, review,
    # rework_review) when a judge model is configured. A judge emits a verdict
    # with findings, not a second implementation, so it is capped tight and
    # separately from the plan/implement ceiling — this is the guard that keeps a
    # premium judge model's per-token rate from running away across the
    # high-frequency review nodes (Ruling D35).
    judge_max_tokens: int = 8000

    # Ceiling for the recompute tier's samples (Ruling D53). A
    # sample recomputes the answer's key figures from the request
    # and the grounding alone — a full calculation, not a verdict —
    # so it is plan-sized, not judge-sized. The tier-4 vote samples
    # (the probe that measured the vote: evals/tier4/probes/
    # recompute_vote.py over docs/traces/20261018T*Z-recompute-vote-
    # samples.json) ran at 32768 and produced complete JSON results
    # at that cap; a reasoning sample spends the budget thinking
    # before it emits, so a tight cap returns an empty reply with
    # finish_reason=length rather than a short one.
    recompute_max_tokens: int = 32768

    # Budget for one lookup, which carries every blocking gap at once.
    #
    # Measured, not assumed. Sonar-pro bills $15.00 per million output tokens
    # plus about $0.007 a request, and the model fills whatever cap it is given
    # (2907 of 3000). So at a 3000-token cap the fee is 13% of the cost and
    # tokens are 87% — "it is priced per call, so give it the maximum" is the
    # opposite of what the billing does.
    #
    # Accuracy tracks the token budget almost linearly. Graded against published
    # figures across eight sectors: ~4800 tokens recovered 7/8, ~2900 recovered
    # 5/8, ~1400 recovered 3/8 — roughly one sector per 800 tokens. Tokens buy
    # figures, so this is a real trade rather than waste to be cut.
    #
    # Which is why it scales with consequence instead of being one number. Low
    # risk looks nothing up at all; medium gets a lean budget; work where a
    # wrong figure is expensive gets room to answer completely.
    search_max_tokens: int = 1500

    # Budget when being wrong is expensive — high and critical risk. About
    # $0.067 a lookup against $0.028 at the lean budget: the extra 2500 tokens
    # are the difference between a complete answer and a truncated one on the
    # work that can least afford a missing figure.
    search_max_tokens_consequential: int = 4000

    # Owner's direction of 2026-11-14. Measured the same day: 128 of 409
    # quotes in three lookup tests were on pages that could not be read, 116
    # of them on one site that answers every fetch "HTTP 403".
    # lookup_avoid_unreadable: a site that refuses twice, and was never read
    # in the process, is named to every later lookup, which is told to quote
    # from a copy that can be read. On by the owner's word of 2026-11-15,
    # after the 88-answer sweep: quotes on unread pages fell from 9 of 73 to
    # 3 of 64, the five rule questions passed 19 of 20 with it and without,
    # and it cost about an eighth more.
    # Withholding a lookup answer with no found passage was built and
    # removed (2026-11-16): in the same sweep such an answer was still right
    # about three times in four, and nothing replaced what was withheld.
    lookup_avoid_unreadable: bool = True

    # The lookup asks the search model for documents, not for an answer; the
    # harness fetches them and hands on their own words. There is no setting:
    # it is the only lookup. Measured 2026-11-15 (the root-cause test): with
    # the governing section's own text handed on, 8 of 8 answers were right
    # on two questions that had been wrong 8 times when the answer step read
    # a search model's summary. In the comparison
    # (docs/reviews/2026-11-15-lookup-reads-documents.md) it was never worse,
    # 18 percent cheaper an answer, and 724 of 743 quotes on read pages were
    # found against 106 of 160. On the set where a summary misleads it was
    # right in 144 of 144 answers read blind, against 141 of 144 for the
    # lookup that asked for an answer, which the owner then had removed
    # (2026-11-16, docs/reviews/2026-11-16-misleading-set-run.md). A second
    # request for documents after a miss was measured in the same run: it
    # fired in 13 of 144 lookups and gained nothing, and was removed too.
    escalation_recovery_attempts: int = 3

    # Ruling D38: the API path's declared time budget, in seconds. A budgeted
    # run that is running out of time ends by its own terminal (status
    # blocked, a typed watchdog record) rather than running unbounded.
    # Measured need: 094 was killed at 3,600 s mid-review after its build
    # judges had agreed at $0.070, and returned nothing.
    #
    # Ruling D45 (2): every API run carries one now, so the default is a
    # bound rather than None. 1800 measured 2026-10-02: 098's three runs had
    # 1,800 s budgets and reached judge-approved answers at 15.6 and 20.7
    # minutes. The owner may change it in .env (G-3).
    #
    # Ruling D56 re-derived it, unchanged. A lookup now fetches its quoted
    # pages, together, in at most 10 s a round, and may ask once more: at most
    # two rounds a lookup and three lookups a run, so 60 s of fetching and
    # three more search calls. That fits the 558 s between 20.7 minutes and
    # this bound while a search call takes under about 160 s; the measurement
    # of record checks it. 2026-11-13: the fetch bound went from 10 s to 25 s
    # a round (fetch.py), so the same sum is 150 s of fetching, which still
    # fits the 558 s only while a search call takes under about 135 s.
    # 2026-11-20: the bound went from 25 s to 60 s a round (owner's ruling),
    # so the same sum is 360 s of fetching, and the 558 s fit only while a
    # search call takes under about 66 s.
    run_time_budget_seconds: float | None = 1800.0

    # Owner's ruling, 2026-12-04: every run that reaches an answer writes it as
    # JSON under this folder (autornd/engine/run_memory.py), and a rerun that
    # asks may build on it. Relative to the repository root, git-ignored.
    run_memory_enabled: bool = True
    run_memory_dir: str = "docs/run-memory"

    # Ruling D45 (2): the API run's spend ceiling, in USD. Runs measured
    # since 102 cost $0.02 to $0.19 end to end, so 0.50 is several whole runs
    # of headroom and still a bound on an unwatched endpoint. The owner may
    # change it in .env (G-3).
    #
    # Ruling D56 re-derived it, unchanged. A fetch makes no provider call. A
    # second search request goes only to questions whose quoted passage was
    # not found: one a lookup, three a run, about $0.067 each at the
    # consequential budget, so at most about $0.20 on top of the measured
    # runs, still inside 0.50.
    run_spend_ceiling_usd: float = 0.50

    # Audit of 2026-12-06 (F4), on the owner's word: a call to a model the
    # catalogue cannot price is made blind — the ceiling cannot reserve its
    # worst case, so the run can pass the ceiling by one whole call before the
    # booking stops it. /api/health lists such tiers as unpriced_models. With
    # this on, an API run refuses a blind call before it is made and ends
    # blocked, naming the tier. Off by default, which is how runs behaved
    # before; a tier no catalogue prices (a reranker, often) then stops any run
    # that reaches it. The owner's choice, in .env (G-3).
    refuse_unpriced_calls: bool = False

    # Ruling D45 (6): how many API runs may be in flight at once. A per-run
    # ceiling bounds one run, not a caller who submits many. Measured
    # 2026-10-02: the owner runs one workflow at a time, and two leave room
    # for one synchronous call beside one asynchronous run. A submission
    # beyond the cap is refused with 429 and creates no row. The owner may
    # change it in .env (G-3).
    max_concurrent_runs: int = 2

    # Ruling D45 (1): with neither API_KEY nor JWT_SECRET configured, the API
    # serves loopback callers only. This override serves remote callers
    # anyway — unauthenticated, spending the owner's credits — so it is off
    # by default, logged at startup and reported by /api/health.
    allow_unauthenticated_remote: bool = False

    chromadb_path: str = "./chromadb_data"

    api_key: str = ""
    jwt_secret: str = ""
    registration_enabled: bool = True

    autornd_profile: str = ""

    # A model, and optionally a provider, for one profile's one tier, so a legal team and an
    # engineering team need not draft on the same model: `<profile>:<tier>=<model-id>[@<provider>]`,
    # comma separated (autornd/routing/pins.py). Empty changes nothing: every profile reads the
    # tiers above. Not in RUNTIME_MUTABLE: a pin names who is paid, so it is the owner's line in .env.
    profile_models: str = ""

    # Which workflow graph to run. A bare name resolves inside workflows/.
    # A request may name an offered workflow instead (Ruling D55); this is
    # the one a request that names none runs. answer-and-recompute, on the
    # owner's decision of 2026-11-12: the audit of 2026-11-11 found that a
    # judge in full-team cannot block an answer on a wrong number, so the
    # default no longer pays for judges. full-team stays offered by name.
    autornd_workflow: str = "answer-and-recompute"

    # The settings PUT /api/settings accepts, and no others. Thirteen were
    # named here while the endpoint's body took five: the other eight were
    # dropped without a word and the call answered "No settings to update"
    # (API audit of 2026-11-16). Cut to the five on the owner's word of that
    # day; tests/test_settings.py holds the two lists together.
    RUNTIME_MUTABLE: set[str] = {
        "max_iterations", "escalation_max_tokens", "escalation_recovery_attempts",
        "autornd_profile", "log_level",
    }

    # The suite never reads the owner's .env (ARCH-20261002-112): with
    # AUTORND_TESTING set — by tests/conftest.py, before the first import —
    # there is no dotenv file at all, so no setting can arrive from one. A
    # checkout that holds the owner's .env and a checkout that does not are
    # the same configuration for the suite.
    model_config = {
        "env_file": None if os.environ.get("AUTORND_TESTING") else ".env",
        "env_file_encoding": "utf-8",
    }

    @model_validator(mode="before")
    @classmethod
    def drop_retired_settings(cls, data):
        # A name in .env that is not a setting stops the server from
        # starting. These three were settings until 2026-11-16, so an .env
        # written before then may still carry them: each is dropped and
        # said, not refused. Any other unknown name is still refused.
        if isinstance(data, dict):
            for name in [k for k in data if str(k).lower() in RETIRED_SETTINGS]:
                data.pop(name)
                import logging
                logging.getLogger(__name__).warning(
                    "%s is no longer a setting and is ignored (removed "
                    "2026-11-16); delete it from .env", str(name).upper())
        return data

    @field_validator("run_time_budget_seconds", mode="before")
    @classmethod
    def validate_run_time_budget(cls, v):
        # `RUN_TIME_BUDGET_SECONDS=` with no value reads as unset, not as a
        # parse failure that stops the server from starting.
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        if float(v) <= 0:
            raise ValueError("run_time_budget_seconds must be positive")
        return float(v)

    @field_validator("run_spend_ceiling_usd", mode="before")
    @classmethod
    def validate_run_spend_ceiling(cls, v):
        if isinstance(v, str) and not v.strip():
            raise ValueError("run_spend_ceiling_usd must be a positive number")
        if float(v) <= 0:
            raise ValueError("run_spend_ceiling_usd must be positive")
        return float(v)

    @field_validator("max_concurrent_runs", mode="before")
    @classmethod
    def validate_max_concurrent_runs(cls, v):
        if int(v) < 1:
            raise ValueError("max_concurrent_runs must be at least 1")
        return int(v)

    @field_validator("max_iterations")
    @classmethod
    def validate_max_iterations(cls, v: int) -> int:
        if not 1 <= v <= 20:
            raise ValueError("max_iterations must be between 1 and 20")
        return v

    @field_validator(
        "model_triage", "model_engineering", "model_architecture",
        "model_escalation", "model_research", "model_ranker", "model_search",
        "model_judge", "model_reader", "model_check",
    )
    @classmethod
    def validate_model_id(cls, v: str) -> str:
        if v and "/" not in v:
            raise ValueError(f"Model ID must contain '/' (got '{v}')")
        return v

    @field_validator("model_premium")
    @classmethod
    def validate_premium_model(cls, v: str) -> str:
        if v and "/" not in v:
            raise ValueError(f"Premium model ID must contain '/' (got '{v}')")
        return v

    @field_validator("model_recompute")
    @classmethod
    def validate_recompute_model(cls, v: str) -> str:
        if v and "/" not in v:
            raise ValueError(f"Recompute model ID must contain '/' (got '{v}')")
        return v

    @field_validator("model_progress")
    @classmethod
    def validate_progress_model(cls, v: str) -> str:
        if v and "/" not in v:
            raise ValueError(f"Progress model ID must contain '/' (got '{v}')")
        return v

    @field_validator("model_decision")
    @classmethod
    def validate_decision_model(cls, v: str) -> str:
        if v and "/" not in v:
            raise ValueError(f"Decision model ID must contain '/' (got '{v}')")
        return v

    @field_validator("profile_models")
    @classmethod
    def validate_profile_models(cls, v: str) -> str:
        parse_profile_models(v)
        return v

    # The serving policy's settings are refused at start when malformed: a value
    # OpenRouter does not know would leave a seat with no provider at its first
    # call, mid-run, with fallbacks off.
    @field_validator("openrouter_quantizations")
    @classmethod
    def validate_quantizations(cls, v: str) -> str:
        wanted = setting_list(v)
        unknown = [q for q in wanted if q not in QUANTIZATIONS]
        if unknown:
            raise ValueError(
                f"'{unknown[0]}' is not a precision OpenRouter lists. The precisions "
                f"are {', '.join(QUANTIZATIONS)}.")
        return ",".join(wanted)

    @field_validator("openrouter_quantizations_skip")
    @classmethod
    def validate_quantizations_skip(cls, v: str) -> str:
        tiers = setting_list(v)
        unknown = [t for t in tiers if t not in PINNABLE_TIERS]
        if unknown:
            raise ValueError(
                f"'{unknown[0]}' is not a tier. The tiers are {', '.join(PINNABLE_TIERS)}.")
        return ",".join(tiers)

    @field_validator("openrouter_require_parameters", mode="before")
    @classmethod
    def validate_require_parameters(cls, v):
        if isinstance(v, bool):
            return v
        text = str(v if v is not None else "").strip().lower()
        if text in ("", "0", "false", "no", "off"):
            return False
        if text in ("1", "true", "yes", "on"):
            return True
        raise ValueError(f"'{v}' is not on or off. Write 1 to turn it on, or leave it empty.")

    @field_validator("openrouter_data_collection")
    @classmethod
    def validate_data_collection(cls, v: str) -> str:
        text = (v or "").strip().lower()
        if text not in ("", "allow", "deny"):
            raise ValueError(f"'{v}' is not allow or deny. Write deny, allow, or leave it empty.")
        return text

    @field_validator("openrouter_zdr")
    @classmethod
    def validate_zdr(cls, v: str) -> str:
        tiers = setting_list(v)
        unknown = [t for t in tiers if t != "all" and t not in PINNABLE_TIERS]
        if unknown:
            raise ValueError(
                f"'{unknown[0]}' is not a tier. Write all, or tiers from "
                f"{', '.join(PINNABLE_TIERS)}.")
        return ",".join(tiers)

    @field_validator("openrouter_policy_exempt")
    @classmethod
    def validate_policy_exempt(cls, v: str) -> str:
        models = setting_list(v)
        bad = [m for m in models if "/" not in m or any(ch.isspace() for ch in m)]
        if bad:
            raise ValueError(
                f"'{bad[0]}' is not a model id: it must look like vendor/name, with a "
                f"'/' and no spaces.")
        return ",".join(models)

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if v.upper() not in valid:
            raise ValueError(f"log_level must be one of {valid}")
        return v.upper()

    @field_validator("autornd_workflow")
    @classmethod
    def validate_workflow(cls, v: str) -> str:
        # Ruling D55 (7): a setting that would resolve to an old name inside
        # workflows/ is refused at startup with the new one, instead of
        # failing at the first run on a missing file. An existing file named
        # by its path is the owner's own and is used as it is.
        path = Path(v)
        renamed = RENAMED_WORKFLOWS.get(path.stem)
        if renamed and not (path.suffix and path.exists()):
            raise ValueError(
                f"AUTORND_WORKFLOW names '{path.stem}', which is now named "
                f"'{renamed}'. Set AUTORND_WORKFLOW={renamed}, or leave it "
                f"unset.")
        return v


# Tiers that run on every workflow. AutoRnD will not start without them.
_TIER_HELP = {
    "model_triage": "classification and routing — cheapest tier",
    "model_engineering": "implement, validate, review, feasibility — mid tier",
    "model_architecture": "planning and critical review — heavyweight tier",
    "model_escalation": "failure autopsy and recovery — reasoning tier",
    "model_research": "grounds the request in documentation and briefs every phase",
    "model_search": "looks up facts the documentation does not cover, with sources",
}

# Genuine enhancements. Unset means the feature is off, and nothing breaks.
_OPTIONAL_TIERS = {
    "model_ranker": "ranks retrieved documentation by usefulness",
    "model_premium": "independent Double Check review",
    "model_judge": "heterogeneous judge for domain_review/validate/review — "
                   "falls back to the engineering tier when unset",
    "model_recompute": "blind recompute samples for the recompute vote "
                       "— the node skips when unset",
    "model_progress": "judges whether exhaustive_deep's answer is still improving "
                      "— the recompute tier judges when unset",
    "model_reader": "fast readers of a lookup's long pages, in parallel, copying "
                    "back the words that bear on the question — off when unset",
    "model_check": "writes a program that tests a mathematics answer's claims, run "
                   "with no network when COMPUTE_CHECK_ENABLED is set — the node skips when unset",
    "model_decision": "a decision model's narrow notes on a finished answer "
                      "— recorded, never routed on; the node skips when unset",
}


def _config_help(problem: str, lines: list[str]) -> str:
    return "\n".join([
        f"AutoRnD is not configured — {problem}.",
        "",
        "AutoRnD ships no default models. You choose what runs at each tier:",
        "",
        *lines,
        "",
        "Set these in .env (copy .env.example) or as environment variables.",
        "Any model your provider serves will do — AutoRnD does not recommend one.",
        "See the README section 'Model Tiers'.",
    ])


def _profile_models_help(problems: list[str]) -> str:
    return "\n".join([
        "AutoRnD is not configured — PROFILE_MODELS is malformed.",
        "",
        *[f"  {problem}" for problem in problems],
        "",
        "PROFILE_MODELS gives one profile its own model for one tier:",
        "  PROFILE_MODELS=<profile>:<tier>=<model-id>[@<provider>][,<profile>:<tier>=...]",
        "",
        "Fix the line in .env, or leave it empty so every profile uses the tiers.",
        "See the README section 'Choosing Models'.",
    ])


def _serving_policy_help(problems: list[tuple[str, str]]) -> str:
    return "\n".join([
        "AutoRnD is not configured — the serving policy is malformed.",
        "",
        *[f"  {name.upper()}: {problem}" for name, problem in problems],
        "",
        "Fix the line in .env, or leave it empty to send no such rule.",
    ])


def _build_settings() -> "Settings":
    try:
        cfg = Settings()
    except ValidationError as exc:
        bad = [
            (str(e["loc"][0]), e.get("msg", ""))
            for e in exc.errors()
            if str(e["loc"][0]) in _TIER_HELP or str(e["loc"][0]) in _OPTIONAL_TIERS
        ]
        pins_bad = [
            str(e.get("msg", "")).removeprefix("Value error, ")
            for e in exc.errors()
            if str(e["loc"][0]) == "profile_models"
        ]
        if not bad and pins_bad:
            raise SystemExit(_profile_models_help(pins_bad)) from exc
        policy_bad = [
            (str(e["loc"][0]), str(e.get("msg", "")).removeprefix("Value error, "))
            for e in exc.errors()
            if str(e["loc"][0]) in SERVING_POLICY_SETTINGS
        ]
        if not bad and policy_bad:
            raise SystemExit(_serving_policy_help(policy_bad)) from exc
        if not bad:
            raise
        raise SystemExit(_config_help(
            f"{len(bad)} model id(s) are malformed",
            [f"  {name.upper():<20} {msg}" for name, msg in bad],
        )) from exc

    unset = [name for name in _TIER_HELP if not getattr(cfg, name).strip()]
    if unset:
        raise SystemExit(_config_help(
            f"no model is set for {len(unset)} of {len(_TIER_HELP)} tiers",
            [f"  {name.upper():<20} {_TIER_HELP[name]}" for name in unset],
        ))
    return cfg


settings = _build_settings()


# Ruling D39: the loop bounds a workflow names by setting, read from this one
# place by every path that runs a workflow. The API path (engine/workflow.py)
# and the eval CLI (evals/cli.py) each kept a hand-written map, and they
# drifted: the API path's had no review_rework_attempts, so any blocking review
# there ended BLOCKED with a ConditionError instead of running the rework loop
# (reproduced in ARCH-20260930-095's response). tests/test_settings_map.py
# loads every workflows/*.yaml and fails if one names a bound missing here.
# Token ceilings are not in this map: adapter._max_tokens reads them straight
# from `settings`, and the executor reads its lookup only for loop bounds.
LOOP_BOUND_SETTINGS = (
    "max_iterations", "escalation_recovery_attempts", "review_rework_attempts",
)


def settings_lookup() -> dict[str, int]:
    """The graph executor's settings_lookup: each loop bound by its name.

    Read when called, so a runtime settings change (RUNTIME_MUTABLE) reaches
    the next run on every path alike.
    """
    return {name: getattr(settings, name) for name in LOOP_BOUND_SETTINGS}
