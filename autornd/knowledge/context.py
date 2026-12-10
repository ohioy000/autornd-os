"""Context loader — builds relevant context for each workflow phase.

Combines two sources:
1. Deterministic docs from docs/manifest.json (always loaded for matching domains)
2. ChromaDB retrieval (semantic search for query-specific context)
"""

from __future__ import annotations

import contextvars
import json
import logging
from pathlib import Path
from typing import Optional

from autornd.config import SEAT_EFFORT, settings
from autornd.models.verdicts import domain_key, role_key
from autornd.knowledge.store import retrieve
from autornd.models.verdicts import Domain, SpecialistRole

from autornd.routing.openrouter import BudgetExceeded
from autornd.routing.pins import tier_model
from autornd.routing.switches import NO, YES, route_for

logger = logging.getLogger(__name__)

# A budget stop is a decision, not a failure. Every handler below exists so a
# lookup that breaks does not take the workflow with it, and each one would
# otherwise swallow the ceiling that was meant to end the run — leaving the
# sweep to keep spending after it had already been told to stop. Worse at the
# rerank sites, which latch their strategy off any exception: an abort would
# permanently mark a working rerank API as unsupported. §6.8 records that exact
# bug from the last time an exception type was caught too widely.

DOCS_DIR = Path(__file__).resolve().parent.parent.parent / "docs"
MAX_CONTEXT_CHARS = 32000


def _load_manifest() -> dict:
    from autornd.profiles import get_profile

    profile = get_profile()
    profile_manifest = DOCS_DIR / profile.get_docs_dir() / "manifest.json"
    if profile_manifest.exists():
        return json.loads(profile_manifest.read_text(encoding="utf-8"))

    fallback = DOCS_DIR / "manifest.json"
    if fallback.exists():
        return json.loads(fallback.read_text(encoding="utf-8"))

    return {"global": [], "domains": {}, "specialist_extras": {}}


def _read_doc(relative_path: str) -> str | None:
    full_path = DOCS_DIR / relative_path
    if not full_path.exists():
        logger.warning("Doc not found: %s", full_path)
        return None
    return full_path.read_text(encoding="utf-8", errors="replace")


def load_docs_context(
    domains: list[Domain],
    specialists: list[SpecialistRole] | None = None,
) -> str:
    """Load deterministic doc context based on triage domains and specialists."""
    manifest = _load_manifest()
    seen_paths: set[str] = set()
    sections: list[str] = []

    for path in manifest.get("global", []):
        if path not in seen_paths:
            content = _read_doc(path)
            if content:
                sections.append(f"--- {path} ---\n{content}")
                seen_paths.add(path)

    for domain in domains:
        domain_paths = manifest.get("domains", {}).get(domain_key(domain), [])
        for path in domain_paths:
            if path not in seen_paths:
                content = _read_doc(path)
                if content:
                    sections.append(f"--- {path} ---\n{content}")
                    seen_paths.add(path)

    if specialists:
        for spec in specialists:
            extra_paths = manifest.get("specialist_extras", {}).get(role_key(spec), [])
            for path in extra_paths:
                if path not in seen_paths:
                    content = _read_doc(path)
                    if content:
                        sections.append(f"--- {path} ---\n{content}")
                        seen_paths.add(path)

    combined = "\n\n".join(sections)
    if len(combined) > MAX_CONTEXT_CHARS:
        combined = combined[:MAX_CONTEXT_CHARS] + "\n\n[... context truncated ...]"
    return combined


# Embedding distance is a blunt relevance signal: it reliably surfaces chunks
# that are *about* the right subject and reliably fails to rank them against
# each other. Retrieving a wide candidate set and ranking it with a model
# recovers the precision, and costs one call per workflow.
RERANK_CANDIDATES = 20

# A retrieved chunk further than this from the query that found it is not a
# candidate. Cosine distance: 0 is the same text. Without a bound the store
# returned its nearest chunks however far they were: on 2026-11-12 an answer
# about an electric fence carried the wording of studio demo documents, the
# only material the store held.
#
# Ruled by the owner on 2026-11-13 at 0.81, from a free measurement of the
# same date: a scratch store of 70 chunks on four subjects, 16 questions it
# could answer and 26 it could not, top five chunks each. Chunks from the
# right subject lay at 0.24 to 0.80 (median 0.59, 65 chunks); from a wrong
# one at 0.51 to 0.93 (median 0.78, 145). The two overlap, so no bound
# separates them. This one kept every right chunk and dropped 65 of the 145
# wrong ones, the studio text against the fence question (0.96) among them;
# 0.70 would have left one answerable question with no right chunk. What it
# does not do: wrong chunks between 0.51 and the bound still pass. Subjects
# were labelled by document, not chunk by chunk, and the ranker tier was not
# measured against the same set.
RETRIEVAL_MAX_DISTANCE = 0.81


def _rank_tier() -> str | None:
    """Which tier ranks retrieved context, if any.

    The ranker tier owns this job. If it is unset but a research model exists,
    that model ranks instead rather than losing the capability entirely.
    """
    if tier_model("ranker", settings.model_ranker):
        return "ranker"
    if tier_model("research", settings.model_research):
        return "research"
    return None


# Which ranking strategy works here. Probed at most once per strategy:
#   None        untried
#   "native"    the ranking model serves the rerank API
#   "listwise"  it does not, but it can rank in a chat prompt
#   "distance"  neither works — use the order retrieval already gave us
#
# Two states were not enough. A single transient failure of the native call
# latched "not supported", and every workflow after that fell through to a
# listwise chat call against a rerank-only model, which cannot answer it. One
# hiccup turned into a guaranteed wasted call on every workflow for the life of
# the process.
_rerank_mode: str | None = None

# The owner, 2026-12-10: the ranker is left out of the two mathematics workflows
# and stays in the general harness. A mathematics page is self-contained ("use
# only what is written here"), so the ranker there chose among earlier runs'
# stored passages, and its bill grew with the store: the rerank API bills the
# query once per candidate, and the query is the whole page, so P41's runs 29 to
# 33 paid '$0.063' to '$0.076' each for one rerank call of 317,364 to 378,758
# prompt tokens. A context node with ranker: false clears this for its own
# lookup, which then keeps the candidates in embedding-distance order (the
# fallback below, at no cost); the adapter sets it back after the node.
ranker_on: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ranker_on", default=True)


def reset_rerank_mode() -> None:
    """Forget what was probed. For tests, and for a deliberate re-probe."""
    global _rerank_mode
    _rerank_mode = None

RERANK_CANDIDATES = 20

RERANK_PROMPT = """\
Rank these documentation excerpts by how directly they help {practitioner} carry
out the request below. Judge usefulness for this specific task, not general
topical similarity: an excerpt stating a constraint, an interface, or a value
the work must respect outranks one merely mentioning the same subject.

Request:
{query}

Excerpts:
{excerpts}

Return JSON with:
- ranking: list of excerpt numbers, most useful first, length {keep}. Omit any
  excerpt that would not actually inform the work, even if that returns fewer
  than {keep} entries."""


QUERY_PROMPT = """\
{Practitioner} is about to work on the request below. Write the search queries
that would pull the most useful material out of this project's documentation.

Target what the work will actually need settled — interfaces it must match,
constraints it must respect, existing behaviour it must not break — rather
than restating the request.

Request:
{request}

Return JSON with:
- queries: 2 to 4 short search queries, most important first."""


def worth_a_lookup(risk: object) -> bool:
    """Is this work consequential enough to pay a search fee for?

    Low risk means a wrong answer is trivially reversible and cannot hurt
    anyone — copy, configuration, presentation. Confabulation there costs a
    correction, not a board revision, so it does not justify the most expensive
    call this harness makes.

    Everything else does. The two measured confabulations that justify research
    at all — a charger IC named confidently and wrongly, and ERP quoted as EIRP
    — were both selection work at medium risk, so the floor sits below that
    deliberately.
    """
    from autornd.models.verdicts import RiskLevel

    if risk is None:
        return True          # unknown risk is not a licence to skip grounding
    return str(getattr(risk, "value", risk)).strip().lower() != RiskLevel.LOW.value


def search_budget(risk: object) -> int:
    """Output tokens for one lookup, scaled by what a wrong figure costs.

    Accuracy tracks this budget almost linearly — graded against published
    figures, ~4800 tokens recovered 7 of 8 sectors, ~2900 recovered 5, ~1400
    recovered 3. So this is not waste to trim; it is the dial that decides
    whether the answer is complete. Spend it where being wrong is expensive.
    """
    from autornd.models.verdicts import RiskLevel

    level = str(getattr(risk, "value", risk) or "").strip().lower()
    if level in (RiskLevel.HIGH.value, RiskLevel.CRITICAL.value):
        return settings.search_max_tokens_consequential
    return settings.search_max_tokens


# Criteria language that demands the work be verifiable from outside the run —
# the B13 exhibit: a low-risk brief whose plan demanded "a citable source a
# reader can use to verify the claim" while the risk gate had already zeroed
# its lookups, so the implementer fabricated sources for six iterations. The
# trigger is a free deterministic test over the criteria text, never a model
# call (Blueprint 016 B1).
#
# Deliberately a plain substring test and deliberately uncalibrated: no live
# criterion corpus exists yet (exhibits precede leniency). A false positive
# costs one bundled lookup — post-swap roughly $0.006-0.01 [measured: §14
# arm 2] — and a false negative costs the fabrication loop the override exists
# to prevent, so the list leans inclusive. "references" and "sources" were
# considered and left off: both appear in ordinary engineering criteria ("the
# design references the existing schema") far more often than in
# verifiability demands.
_VERIFICATION_TERMS = (
    "citable", "citation", "cite", "cited", "verifiable",
    "verify", "verification", "bibliography", "attribution",
)


def criteria_demand_verification(criteria: list[str]) -> bool:
    """Does any success criterion demand the work be verifiable externally?

    The B13 override's trigger. Free, deterministic, and read after the plan
    exists — which is why it lives behind its own node rather than inside the
    context phase: the criteria are written after grounding is assembled.
    """
    for criterion in criteria or []:
        text = str(criterion).lower()
        if any(term in text for term in _VERIFICATION_TERMS):
            return True
    return False


# What a request says when it asks for its sources outright. Measured live
# 2026-11-12: "Cite the datasheet" was triaged low risk, so no lookup ran, and
# the answer gave a figure from memory with a quotation the datasheet does not
# contain; the run ended completed. A request that asks to be cited cannot be
# answered from memory, whatever its risk. Wider than _VERIFICATION_TERMS,
# which reads criteria: these phrases are ordinary in a request and rare in a
# criterion that does not mean them. These are the phrases any field uses; the
# ones that belong to one field ("from the datasheet" and "per the datasheet"
# were two of them) are the profile's `source_request_terms`, added below.
_REQUEST_SOURCE_TERMS = _VERIFICATION_TERMS + (
    "with sources", "with a source", "with references", "quote the",
    "according to the",
)


def _profile_source_terms() -> tuple[str, ...]:
    """The phrases the active profile adds, one per line in its
    `source_request_terms`. Read when the request is judged and not at import,
    so a profile switched at run time changes them. A blank line is no phrase:
    the empty string is inside every text and would demand a lookup of all."""
    from autornd.profiles import framing
    lines = framing().get("source_request_terms", "").splitlines()
    return tuple(term for term in (line.strip().lower() for line in lines) if term)


def request_demands_sources(request: str) -> bool:
    """Does the request itself ask for its sources? Free and deterministic.

    When it does, the lookup runs at any risk, and when grounding found no
    gap to ask about, the request itself is the question looked up. Owner's
    decision of 2026-11-13: a request for citations always gets a lookup.
    """
    text = str(request or "").lower()
    return any(term in text for term in _REQUEST_SOURCE_TERMS + _profile_source_terms())


BRIEFING_PROMPT = """\
Write a short grounding briefing for {practitioner} about to start this request,
using only the project documentation excerpts below.

State what the documentation establishes that bears on this work: constraints
to respect, interfaces to match, values and limits, prior decisions. Be
specific and quote real values. If the excerpts do not cover something the
work will clearly need, say so plainly in `gaps` rather than guessing.

A gap belongs in `blocking_gaps` only if a wrong assumption about it would
change the answer — a figure that sets a dimension, a limit that decides
compliance, a convention that decides a unit. Most gaps are not that: they are
things it would be nice to know. Looking one up costs real money, so name only
the ones that would actually change what gets built.

Request:
{request}

Documentation excerpts:
{excerpts}

Return JSON with:
- briefing: the grounding text, at most 400 words
- gaps: list of things this work needs that the documentation does not cover
- blocking_gaps: the subset of those where a wrong assumption changes the
  answer. Often empty. Never more than three."""


async def _lookup_wanted(request: str, risk: object) -> tuple[bool, bool]:
    """Is a grounding lookup wanted: (demanded whatever the gaps, wanted by
    the risk rating).

    The free rule comes first: a request that asks for its sources in words
    is demanded, and no switch is asked. Otherwise the needs_sources switch
    is asked, when there is a decision tier and a search model to act on it.
    Live, a yes demands the lookup as the words would, and a no bars the one
    the risk rating alone would have bought. In shadow, or with no tier, the
    route is `default` and both values are what they were before the switch.
    """
    if request_demands_sources(request):
        return True, worth_a_lookup(risk)
    route = (await route_for("needs_sources", {"request": request})
             if tier_model("search", settings.model_search) else "default")
    return route == YES, worth_a_lookup(risk) and route != NO


async def expand_queries(client, request: str) -> list[str]:
    """Turn a request into targeted documentation queries (research tier).

    Falls back to searching the raw request, which is what retrieval did before
    any research model existed.
    """
    if client is None or not tier_model("research", settings.model_research):
        return [request]
    from autornd.profiles import framing
    f = framing()
    try:
        data, _ = await client.chat_json(
            function="research",
            system_prompt=(
                f"You write search queries that retrieve {f['documentation']}. "
                f"Respond with JSON only."
            ),
            user_message=QUERY_PROMPT.format(request=request, **framing()),
            temperature=0.0,
            max_tokens=settings.research_max_tokens,
            # Medium effort until 2026-12-08, as the scoping call below (owner's
            # ruling of 2026-11-21: medium for the tier). Found in the probe of
            # that day: at the provider's default this call took 24,253 tokens,
            # 189 s and '$0.034' on X12, where an earlier probe of the same
            # call had used 1,123. Owner's ruling of 2026-12-08 (the serving
            # plan): xhigh, with the tier's ceiling raised to 65,536 with it.
            reasoning={"effort": SEAT_EFFORT},
            # The serving plan of 2026-12-08: a reply without this key is an
            # empty reply, asked again, and on the record if it stays empty.
            expect_keys=("queries",),
        )
        queries = [q for q in data.get("queries", []) if isinstance(q, str) and q.strip()]
        return queries[:4] or [request]
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.warning("Query expansion failed (%s) — searching the raw request", exc)
        return [request]


# R6 (ARCH-20261001-101): what the first grounding's paid lookup asked and
# returned, kept in the run record so a reading of where a figure came from
# is not blind. 098 could not say whether its lookup returned the wire
# resistance, because the record kept only a character count. Bounded so a
# long answer cannot swell every unit record; the bound is stated in the
# record, with whether it cut.
GROUNDING_LOOKUP_RECORD_CHARS = 6000


def _record_lookup(record: dict | None, asked: list[str], findings: list,
                   rendered: str) -> None:
    if record is None:
        return
    record.update({
        "asked": list(asked),
        "found": len(findings),
        "findings": rendered[:GROUNDING_LOOKUP_RECORD_CHARS],
        "findings_chars": len(rendered),
        "bound_chars": GROUNDING_LOOKUP_RECORD_CHARS,
        "truncated": len(rendered) > GROUNDING_LOOKUP_RECORD_CHARS,
        # Ruling D56 (6): what the quote check found, passage by passage.
        # A reading of the check, not of whether the answers are right.
        "quotes": _quote_counts(findings),
        # What was read, page by page, so the delivery can show it.
        "sources": _source_records(findings),
        # Owner's ruling of 2026-11-21 (option C): the words searched for each ask, and the proofs
        # of absence made from them. Left out when no lookup searched, so a record reads as it did.
        **({"searched": {str(n): list(w) for f in findings
                         for n, w in getattr(f, "searched", {}).items()}}
           if any(getattr(f, "searched", None) for f in findings) else {}),
        **({"proofs": [p.as_record() for f in findings
                       for p in getattr(f, "proofs", [])]}
           if any(getattr(f, "proofs", None) for f in findings) else {}),
    })


def _source_records(findings: list) -> list[dict]:
    from autornd.knowledge.research import Finding, source_records
    return source_records([f for f in findings if isinstance(f, Finding)])


def _quote_counts(findings: list) -> dict[str, int]:
    counts = {"found": 0, "not_found": 0, "unfetched": 0, "too_short": 0,
              "other_part": 0}
    for finding in findings:
        for quote in getattr(finding, "quotes", None) or []:
            counts[quote.status] = counts.get(quote.status, 0) + 1
    return counts


async def synthesize_briefing(client, request: str, chunks: list[dict],
                              risk: object = None,
                              deferred_gaps: list[str] | None = None,
                              grounding_lookup: dict | None = None,
                              asks: list | None = None) -> str:
    """Read the ranked excerpts and write a grounded briefing (research tier).

    Falls back to handing the excerpts through verbatim, which is what every
    phase received before the research tier did any work.
    """
    raw = "\n\n".join(
        f"[{c['tag']}] (distance: {c['distance']:.3f})\n{c['text']}" for c in chunks
    )
    if client is None or not tier_model("research", settings.model_research) or not chunks:
        return raw

    from autornd.profiles import framing
    f = framing()
    excerpts = "\n\n".join(f"[{c['tag']}] {c['text']}" for c in chunks)
    try:
        data, _ = await client.chat_json(
            function="research",
            system_prompt=(
                f"You brief {f['practitioners']} from project documentation. You never "
                f"invent facts the documentation does not contain. "
                f"Respond with JSON only."
            ),
            user_message=BRIEFING_PROMPT.format(request=request, excerpts=excerpts, **framing()),
            temperature=0.1,
            max_tokens=settings.research_max_tokens,
            reasoning={"effort": SEAT_EFFORT},
            expect_keys=("briefing", "gaps", "blocking_gaps"),
        )
        briefing = (data.get("briefing") or "").strip()
        if not briefing:
            return raw
        gaps = [g for g in data.get("gaps", []) if isinstance(g, str)]
        blocking = [g for g in data.get("blocking_gaps", [])
                    if isinstance(g, str) and g.strip()][:3]
        out = briefing
        if gaps:
            out += "\n\nNot covered by project documentation:\n" + "\n".join(
                f"- {g}" for g in gaps
            )
        out += "\n\nSources: " + ", ".join(sorted({c["tag"] for c in chunks if c["tag"]}))

        # Only the gaps that change the answer are looked up. Every gap is
        # still shown above, because an engineer wants to know what is missing
        # whether or not it was worth a search fee.
        demanded, risk_asks = await _lookup_wanted(request, risk)
        if demanded and not blocking:
            blocking = [request]
        if blocking and tier_model("search", settings.model_search) and (risk_asks or demanded):
            from autornd.knowledge.research import (
                lookup_questions, render_findings, research_gaps)

            # The request is asked too (owner's ruling of 2026-11-21); the
            # deferred branch below keeps only the gaps, which is what was declined.
            asked = lookup_questions(request, blocking)
            findings = await research_gaps(client, request, asked,
                                           max_tokens=search_budget(risk),
                                           asks=asks)
            rendered = render_findings(findings) if findings else ""
            _record_lookup(grounding_lookup, asked, findings or [], rendered)
            if rendered:
                out += "\n\n" + rendered
        elif blocking and tier_model("search", settings.model_search) and deferred_gaps is not None:
            # The risk gate declined this lookup. Keep the gaps rather than
            # dropping them: if the plan then writes a criterion demanding
            # verifiability, the override node looks them up anyway
            # (Blueprint 016 B1). A declined lookup is deferred, not discarded.
            deferred_gaps.extend(blocking)
        return out
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.warning("Briefing synthesis failed (%s) — passing excerpts through", exc)
        return raw


async def rerank_chunks(
    client, query: str, candidates: list[dict], keep: int
) -> list[dict]:
    """Order candidates by usefulness, best first (ranker tier).

    Three strategies, each tried at most once: a purpose-built rerank model if
    the ranking tier holds one, a listwise ranking prompt if it holds a chat
    model, and embedding-distance order if neither works. Once a strategy is
    known to fail it is never attempted again, because context selection must
    never be the thing that fails a workflow — and must not quietly cost a call
    per workflow either.
    """
    from autornd.profiles import framing, get_profile
    f = framing()
    profile = get_profile()

    global _rerank_mode

    tier = _rank_tier()
    if (client is None or tier is None or not ranker_on.get()
            or len(candidates) <= keep):
        return candidates[:keep]

    if _rerank_mode == "distance":
        return candidates[:keep]

    model = (tier_model("ranker", settings.model_ranker) if tier == "ranker"
             else tier_model("research", settings.model_research))

    # ── native rerank API ──
    if _rerank_mode in (None, "native"):
        try:
            scored = await client.rerank(
                model=model,
                query=query,
                documents=[c["text"] for c in candidates],
                top_n=keep,
            )
            picked = [candidates[i] for i, _ in scored if 0 <= i < len(candidates)]
            if picked:
                if _rerank_mode is None:
                    logger.info("Ranking via the rerank API (%s)", model)
                _rerank_mode = "native"
                return picked[:keep]
            logger.warning("Rerank API returned nothing usable for %s", model)
        except BudgetExceeded:
            raise
        except Exception as exc:
            if _rerank_mode is None:
                logger.info(
                    "%s does not serve the rerank API (%s) — trying listwise "
                    "ranking once", model, type(exc).__name__,
                )
        if _rerank_mode == "native":
            # It worked before and failed now: a transient fault, not a
            # capability change. Keep the mode and fall through this once.
            logger.warning("Rerank API call failed for %s — using distance order "
                           "for this workflow", model)
            return candidates[:keep]

    # ── listwise ranking by a chat model ──
    excerpts = "\n\n".join(
        f"[{i}] ({c['tag']}) {c['text'][:600]}" for i, c in enumerate(candidates)
    )
    try:
        data, _ = await client.chat_json(
            function=tier,
            system_prompt=(
                "You rank reference material by usefulness for a specific "
                f"{f['task']}. Respond with JSON only."
            ),
            user_message=RERANK_PROMPT.format(
                query=query, excerpts=excerpts, keep=keep, **framing()
            ),
            temperature=0.0,
        )
        order = data.get("ranking", [])
        picked = [
            candidates[i] for i in order
            if isinstance(i, int) and 0 <= i < len(candidates)
        ]
        if picked:
            if _rerank_mode is None:
                logger.info("Ranking listwise via %s", model)
            _rerank_mode = "listwise"
            return picked[:keep]
        logger.warning("Listwise ranking returned no usable order")
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.warning("Listwise ranking failed (%s)", exc)

    # Neither strategy works with this model. Stop paying to rediscover that.
    if _rerank_mode != "listwise":
        logger.info(
            "Neither the rerank API nor listwise ranking works with %s — "
            "using retrieval order from here on", model,
        )
        _rerank_mode = "distance"
    return candidates[:keep]


async def load_retrieval_context(query: str, n_results: int = 5, client=None,
                                 risk: object = None,
                                 deferred_gaps: list[str] | None = None,
                                 asked_questions: list[str] | None = None,
                                 grounding_lookup: dict | None = None,
                                 asks: list | None = None) -> str:
    """Research the project docs for a request: expand, retrieve, rank, brief."""
    queries = await expand_queries(client, query)
    if asked_questions is not None:
        # The questions this round asked — expansion queries, asked whether
        # or not retrieval found anything to brief. Recorded before any
        # early return below, so a round that asked and found nothing still
        # counts as having asked (Ruling D37's history).
        asked_questions.extend(q for q in queries if q not in asked_questions)

    seen: dict[str, dict] = {}
    for q in queries:
        for chunk in retrieve(q, n_results=max(n_results, RERANK_CANDIDATES)):
            if chunk["distance"] <= RETRIEVAL_MAX_DISTANCE:
                seen.setdefault(chunk["text"], chunk)
    candidates = sorted(seen.values(), key=lambda c: c["distance"])
    if not candidates:
        return ""

    ranked = await rerank_chunks(client, query, candidates, n_results)
    return await synthesize_briefing(client, query, ranked, risk=risk,
                                     deferred_gaps=deferred_gaps,
                                     grounding_lookup=grounding_lookup,
                                     asks=asks)


SCOPING_PROMPT = """\
{Practitioner} is about to plan and carry out the request below. There is no
project documentation available, so your job is to scope the work rather than
to report facts about the project.

Do exactly three things, and invent nothing:

1. Restate the objective precisely, in one or two sentences.
2. List what the request leaves unspecified that the work genuinely needs
   settled — interfaces, limits, targets, formats, environments.
3. List the assumptions {competent_practitioner} would proceed on anyway, written
   so a reader can challenge each one.

Never state a project fact you were not given. An unknown belongs in the
unknowns list, never in an assumption dressed as fact.
{profile_block}
Request:
{request}

Return JSON with:
- objective: the restated objective
- unknowns: list of things the work needs but the request does not specify
- blocking_unknowns: the subset of unknowns where a wrong assumption would
  change the answer rather than merely being nice to know — a figure that sets
  a dimension, a limit that decides compliance, a convention that decides a
  unit. Often empty. Never more than three.
- assumptions: list of stated assumptions, each one challengeable
- considerations: list of factors this kind of work usually has to address"""


async def analyze_request(client, request: str) -> tuple[str, list[str]]:
    """Scope a request when there is no documentation to ground it (research tier).

    Returns the scoping text and, separately, only the unknowns worth paying to
    look up — the ones a wrong assumption would actually change the answer for.

    Most installs have an empty knowledge store, which used to leave every phase
    running on the raw request alone. Scoping does not need documents: naming
    what is unspecified, and what is being assumed instead, is useful on its own
    and keeps assumptions visible rather than buried in a plan.

    The two lists are deliberately different sizes. Every unknown appears in the
    scoping text, because knowing what is unspecified is the point. Only the
    blocking ones reach a search fee — asking a model "what is unknown here?"
    always returns a list, which is why research used to fire on every workflow
    whether or not anything needed looking up.
    """
    if client is None or not tier_model("research", settings.model_research):
        return "", []

    from autornd.profiles import framing, get_profile
    f = framing()
    profile = get_profile()
    profile_ctx = profile.build_context()
    profile_block = f"\nProject profile:\n{profile_ctx}\n" if profile_ctx else ""

    try:
        data, _ = await client.chat_json(
            function="research",
            system_prompt=(
                f"You scope {f['request_kind']}s. You surface what is unknown "
                f"rather than filling it in, and you never assert project facts "
                f"you were not given. Respond with JSON only."
            ),
            user_message=SCOPING_PROMPT.format(
                request=request, profile_block=profile_block, **framing()
            ),
            temperature=0.1,
            # Medium effort and the research tier's own ceiling (owner's ruling
            # of 2026-11-21, after the scratch test of that day): at the
            # provider's default this call spent 4,000 to 30,000 tokens
            # reasoning on the hold-out questions tried and on X12 twice
            # returned nothing at the old 16,384 cap; at medium it used 650 to
            # 1,030 tokens and all four units run through it were right. Owner's
            # ruling of 2026-12-08 (the serving plan): xhigh, replacing medium,
            # with the tier's ceiling raised to 65,536 with it.
            max_tokens=settings.research_max_tokens,
            reasoning={"effort": SEAT_EFFORT},
            expect_keys=("objective", "unknowns", "blocking_unknowns", "assumptions",
                         "considerations"),
        )
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.warning("Request scoping failed (%s) — phases run on the request alone", exc)
        return "", []

    objective = (data.get("objective") or "").strip()
    # Two lists, two jobs. Every unknown is shown to the engineer, because
    # knowing what is unspecified is the point of scoping. Only the blocking
    # ones are worth paying to look up, and asking a model "what is unknown
    # here?" always produces a list — which is why research used to fire on
    # every workflow regardless of whether anything needed it.
    unknowns = [u for u in data.get("unknowns", []) if isinstance(u, str) and u.strip()]
    blocking = [u for u in data.get("blocking_unknowns", [])
                if isinstance(u, str) and u.strip()]
    # A model that names no blocking unknowns has said the work can proceed on
    # stated assumptions. Take it at its word rather than looking up the rest.
    lookup_worthy = blocking[:3]
    sections = []
    if objective:
        sections.append(f"Objective: {objective}")
    for key, heading in (
        ("unknowns", "Unspecified — the plan must decide or ask"),
        ("assumptions", "Assumed unless corrected"),
        ("considerations", "Usually relevant to this kind of work"),
    ):
        items = [i for i in data.get(key, []) if isinstance(i, str) and i.strip()]
        if items:
            sections.append(heading + ":\n" + "\n".join(f"- {i}" for i in items))
    return "\n\n".join(sections), lookup_worthy


async def build_phase_context(
    request: str,
    domains: list[Domain],
    specialists: list[SpecialistRole] | None = None,
    include_retrieval: bool = True,
    client=None,
    risk: object = None,
    deferred_gaps: list[str] | None = None,
    asked_questions: list[str] | None = None,
    grounding_lookup: dict | None = None,
    asks: list | None = None,
) -> str:
    """Build full context string for a workflow phase.

    Combines deterministic docs (always) + ChromaDB retrieval (when available).

    `deferred_gaps`, when given, collects the blocking gaps the risk gate
    declined to look up — the override node reads them back if the plan's
    criteria turn out to demand verifiability (Blueprint 016 B1).

    `asked_questions`, when given, collects the questions this round actually
    looked up (Ruling D37: the novelty check compares round two against what
    round one asked, and the asked record is what was asked — not what was
    declined. Deferred gaps were never asked).

    `asks`, when given, are the run's anchored asks: the lookup then also searches the pages it read in
    full for the words each ask would be answered with, and hands on a proof for each page that has
    none (owner's ruling of 2026-11-21, option C; knowledge/absence.py).
    """
    parts: list[str] = []

    docs_ctx = load_docs_context(domains, specialists)
    if docs_ctx:
        parts.append("=== PROJECT DOCUMENTATION ===\n" + docs_ctx)

    if include_retrieval:
        retrieval_ctx = await load_retrieval_context(request, client=client,
                                                     risk=risk,
                                                     deferred_gaps=deferred_gaps,
                                                     asked_questions=asked_questions,
                                                     grounding_lookup=grounding_lookup,
                                                     asks=asks)
        if retrieval_ctx:
            parts.append("=== RELEVANT KNOWLEDGE ===\n" + retrieval_ctx)
        else:
            # Nothing ingested, or nothing matched. Scoping still helps, and it
            # is labelled as analysis so no phase mistakes it for documentation.
            scoping, unknowns = await analyze_request(client, request)
            if scoping:
                parts.append("=== REQUEST ANALYSIS (no project documentation "
                             "available — assumptions, not facts) ===\n" + scoping)

            # An empty knowledge store is how this ships, and it is the case
            # that most needs looking things up. The unknowns scoping found are
            # the queries — the same mechanism as documentation gaps, from the
            # only other place that knows what is missing.
            demanded, risk_asks = await _lookup_wanted(request, risk)
            if demanded and not unknowns:
                unknowns = [request]
            if unknowns and tier_model("search", settings.model_search) and (risk_asks or demanded):
                from autornd.knowledge.research import (
                    lookup_questions, render_findings, research_gaps)

                # The whole request is asked beside the gaps scoping named
                # (owner's ruling of 2026-11-21): see lookup_questions.
                asked = lookup_questions(request, unknowns)
                findings = await research_gaps(client, request, asked,
                                               max_tokens=search_budget(risk),
                                               asks=asks)
                rendered = render_findings(findings) if findings else ""
                _record_lookup(grounding_lookup, asked, findings or [], rendered)
                if rendered:
                    parts.append(rendered)
            elif unknowns and tier_model("search", settings.model_search) and deferred_gaps is not None:
                # The risk gate declined. Defer, don't discard — the override
                # node may still fire on a plan-side verifiability demand.
                deferred_gaps.extend(unknowns)

    return "\n\n".join(parts)
