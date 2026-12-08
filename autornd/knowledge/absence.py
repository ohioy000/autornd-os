"""Proofs of absence: words that are not in the full text of a document read in full.

The owner's ruling of 2026-11-21, option C of the "none stated" question. A run that cannot answer an
ask must name it in blocked_on, and any blocked ask ends the run with no answer. That is right when the
pages read did not hold the answer by chance, and wrong when the document states none: on the ATmega328P
datasheet, whose key says "a search of its full text for 'junction', 'thermal resistance', 'dissipation'
and degC/W finds none", the hold-out run blocked twice and gave an invented figure once (X41, three
draws), because a model cannot tell "I did not find it" from "it is not there". Allowing "none stated"
on the model's word would turn every thin lookup into a confident wrong answer, so only a proof allows it,
and the proof is made here, by code, not by a model.

The proof is a search. A model names, for each ask, the words a document prints where it states the
answer (a typed list, `name_terms`); the harness looks for every one of them in the text of each page the
lookup read in FULL (a `Source` is `fetched` only when every page of a PDF was read, or the whole page of
anything else, so a page that timed out or was refused proves nothing) and, for each page where none of
them is, hands on a line saying so (`Proof`). The answer step may then say "none stated" for that ask,
naming that page, and only then: the check in `graph/checks.py` ends the run blocked on a claim with no
proof, as a block ends it today.

What a proof does not say: it is a fact about one page, as fetched, and not about a document the lookup
did not read or about every document. Whether the page is the one the ask is about is the answer step's
judgement, which is why the line names the page, its size and its hash. And it is only as wide as the
words: a document that names the thing in words the model did not list passes as "absent". So all the words
must be absent (any one present is a veto), at least `MIN_TERMS` of them are needed, they are printed in
the line, and the search ignores what a page's layout does to a word (case, spaces, hyphens, a line break
in the middle of "resis-tance", ligatures).
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, field_validator

from autornd.routing.openrouter import BudgetExceeded

logger = logging.getLogger(__name__)

# The fewest words a proof is made from. A document that states the answer prints at least one of the
# words a model lists, but one word is one guess at what the document calls it. Not measured: the key of
# X41, the case that set this ruling, searched four ('junction', 'thermal resistance', 'dissipation',
# degC/W), and three is the least that is not a single guess.
MIN_TERMS = 3
# Words past this are not kept, and a word longer than MAX_TERM_CHARS is a sentence, not a word. More
# words only make a proof harder to form, so the caps bound the line a reader has to read, not the safety.
MAX_TERMS = 16
MAX_TERM_CHARS = 60
# A word of at least this many letters and digits is looked for with every space, hyphen, break and mark
# inside it ignored ("thermal resistance" is found in "Thermal Resis-\ntance" and in "thermal-resistance").
# A shorter one (a symbol, a unit: "K/W", "°C/W") is looked for as written with only whitespace ignored,
# because with the marks dropped it would be a pair of letters found inside any text. A short word is
# found inside longer words, which only makes a proof harder to form, never easier.
SQUASH_FROM = 6

# The asks that can be answered "the document states none": a figure, a name or a verdict. A step, a
# constraint or a format is something to do, not something a document states. The fallback ask (the whole
# request, when nothing anchored) has no kind and is every kind at once.
PROVABLE_KINDS = ("value", "verdict", "")

# The words call's ceiling. 2,000 while its reasoning was off (below). Owner's ruling of 2026-12-08
# (the serving plan): reasoning at xhigh; the triage tier's model spent all 2,000 thinking at its default,
# and a budget of 6,000 still returned nothing, so the ceiling is raised with the effort, to the 65,536 the
# plan gives the asks call on the same model. Billed only when used. Run 22 (CAL1, 2026-12-08) then spent
# all 65,536 thinking at xhigh, and reasoning is off again (below); the ceiling stays, as the asks call's did.
TERMS_MAX_TOKENS = 65536
# A page with fewer characters than this is an empty extraction, not a document, and proves nothing: a search
# of a page with no text finds no word, so "none stated" would be proved on nothing. Measured on the first
# hold-out asked again (2026-11-24): a PDF that extracted as 33 characters was read "in full", proved both
# asks of X3 absent, and the answer went out saying the figures the page holds were not stated, wrong. Cut at
# 200 and not higher on purpose: the proofs on pages of 1,770 to 2,079 characters (X31's) stood beside right
# answers in every draw that carries one, so only an empty extraction is excluded, and the cut is not tuned
# to a page that was wrong at a larger size. Whether this turns the X3 answer right is not claimed: with no
# proof the lookup hands on the blocked note, as it does for any ask it cannot prove.
MIN_PROOF_PAGE_CHARS = 200

TERMS_PROMPT = """\
Below is a request and its asks, numbered. For each ask that wants a figure, a name, a date or a rule, \
give the words a document prints where it states the answer: the name of the thing asked for and its \
other names, its usual symbols and abbreviations, and its unit. A document that states the answer \
prints at least one of them. Give 3 to 8 for each ask, copied the way a document prints them, and \
prefer a name to a common word. For an ask that no document would state (a step to take, a form to \
follow), give an empty list.

Reply with JSON only: {{"terms": [{{"ask": 1, "any_of": ["...", "..."]}}]}}

Request:
{request}

Asks:
{asks}"""


# The words a page prints and a model writes differently without changing the word: the degree sign is
# printed as a masculine ordinal or a ring above, and NFKC would turn the ordinal into the letter o.
_DEGREE = str.maketrans({"\u00ba": "°", "\u02da": "°", "\u1d52": "°"})
# After NFKC (the non-breaking hyphen is already the hyphen then): every dash is the hyphen, and
# the characters that take no room in a word are gone. A short word keeps its punctuation, so
# both matter.
_SAME_CHARACTER = str.maketrans({
    "\u2010": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u00ad": None, "\u200b": None, "\u200c": None, "\u200d": None, "\u2060": None, "\ufeff": None,
})


def _fold(text: str) -> str:
    """One form for each character, and no case. Greek theta in all its forms becomes one letter."""
    return unicodedata.normalize("NFKC", text.translate(_DEGREE)).translate(_SAME_CHARACTER).casefold()


def _letters(text: str) -> str:
    """Only the letters and digits, folded."""
    return "".join(ch for ch in _fold(text) if ch.isalnum())


def _flat(text: str) -> str:
    """Folded, with no whitespace at all."""
    return "".join(_fold(text).split())


class Searchable:
    """One document's text, folded the two ways a word is looked for in it. Built once per page."""

    def __init__(self, text: str) -> None:
        folded = _fold(text)
        self.letters = "".join(ch for ch in folded if ch.isalnum())
        self.flat = "".join(folded.split())

    def has(self, term: str) -> bool:
        """Is this word in the text, under the rules at SQUASH_FROM?"""
        letters = _letters(term)
        if len(letters) >= SQUASH_FROM:
            return letters in self.letters
        flat = _flat(term)
        return bool(flat) and flat in self.flat


def clean_terms(raw: object) -> list[str]:
    """The words a model listed, kept as typed data: strings only, one space between words, no word of
    fewer than two letters or digits (it says nothing about what a document calls a thing), none longer
    than MAX_TERM_CHARS, none twice, at most MAX_TERMS."""
    if not isinstance(raw, list):
        return []
    kept: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        term = " ".join(item.split())
        letters = _letters(term)
        if len(letters) < 2 or len(term) > MAX_TERM_CHARS:
            continue
        key = letters if len(letters) >= SQUASH_FROM else _flat(term)
        if key in seen:
            continue
        seen.add(key)
        kept.append(term)
    return kept[:MAX_TERMS]


class AskTerms(BaseModel):
    ask: int
    # Any type inside the list: a stray number among the words is dropped by `clean_terms`, not a
    # reason to ask the model again.
    any_of: list[Any] = Field(default_factory=list)

    @field_validator("any_of", mode="before")
    @classmethod
    def _a_null_list_is_none_listed(cls, value: Any) -> Any:
        return [] if value is None else value


class TermsVerdict(BaseModel):
    """The words a document prints, by ask. An ask left out, or given none, is one nothing is proven for."""

    terms: list[AskTerms] = Field(default_factory=list)

    @field_validator("terms", mode="before")
    @classmethod
    def _a_null_list_is_none_listed(cls, value: Any) -> Any:
        return [] if value is None else value


def _field(ask: Any, key: str) -> Any:
    return ask.get(key) if isinstance(ask, dict) else getattr(ask, key, None)


def provable_asks(asks: list[Any] | None) -> dict[int, str]:
    """The numbered asks a document can state an answer to, by number: their quotes."""
    found: dict[int, str] = {}
    for ask in asks or []:
        number = _field(ask, "number")
        quote = str(_field(ask, "quote") or "").strip()
        kind = _field(ask, "kind")
        kind = str(getattr(kind, "value", kind) or "").strip().lower()
        if isinstance(number, int) and not isinstance(number, bool) and quote \
                and kind in PROVABLE_KINDS:
            found[number] = quote
    return found


async def name_terms(client, request: str, asks: list[Any] | None) -> dict[int, list[str]]:
    """Ask a model, once, for the words a document prints where it states each ask's answer.

    The cheapest tier does it (a triage call cost about '$0.00015' in the hold-out run), after the pages
    are read and only when one was read in full, so a lookup that read nothing pays nothing. Any failure
    is no words, and so no proof: a failure here can only leave an ask blocked as it is today. A spend
    refusal is the run's, and goes up.
    """
    wanted = provable_asks(asks)
    if not wanted:
        return {}
    listing = "\n".join(f"{number}. {quote}" for number, quote in sorted(wanted.items()))
    try:
        data, _ = await client.chat_json(
            function="triage",
            system_prompt="You list the words a document uses for what a question asks. "
                          "Respond with JSON only.",
            user_message=TERMS_PROMPT.format(request=request, asks=listing),
            temperature=0.0,
            max_tokens=TERMS_MAX_TOKENS,
            schema=TermsVerdict,
            # Thinking off (owner's "do it" of 2026-11-23, probed the same day): the cheapest tier is a
            # reasoning model, and at the default it spent all 2000 tokens thinking and returned no text,
            # three tries in a row, on all three requests probed, so the words, and with them every proof,
            # were missing for 188 of the 199 eligible units of the second hold-out run (the swallowed
            # failure below is why nobody saw it). With thinking off the same three requests came back in
            # 48 to 76 tokens at about '$0.00002' each, the words being the ones the key of X41 lists.
            # Medium effort and a budget of 6000 both still returned nothing. Owner's ruling of 2026-12-08
            # (the serving plan): xhigh, with the ceiling raised with it (TERMS_MAX_TOKENS). In run 22 (CAL1,
            # 2026-12-08, kaylab) this call at xhigh spent all 65,536 tokens thinking and returned nothing,
            # the same failure, so the owner turned thinking off again the same day, as the probe had for
            # the asks call and the page reader.
            reasoning={"enabled": False},
        )
        verdict = TermsVerdict(**data)
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.warning("The words for a proof of absence were not named (%s): %s",
                       type(exc).__name__, exc)
        return {}
    terms: dict[int, list[str]] = {}
    for entry in verdict.terms:
        if entry.ask in wanted and entry.ask not in terms:
            terms[entry.ask] = clean_terms(entry.any_of)
    return terms


@dataclass(frozen=True)
class Proof:
    """None of the words of one ask is anywhere in the full text of one page."""

    ask: int
    terms: tuple[str, ...]
    url: str
    chars: int
    pages: int           # 0 when the page has no page count (it is not a PDF read in processes)
    fetched_at: str
    sha256: str

    def render(self) -> str:
        words = ", ".join(f'"{t}"' for t in self.terms)
        size = (f"{self.pages:,} pages, " if self.pages else "") + f"{self.chars:,} characters"
        return (f"- Ask {self.ask}: none of {words} is anywhere in the full text of {self.url} "
                f"({size}; fetched {self.fetched_at}, sha256 {self.sha256[:12]}).")

    def as_record(self) -> dict[str, Any]:
        return {"ask": self.ask, "terms": list(self.terms), "url": self.url, "chars": self.chars,
                "pages": self.pages, "fetched_at": self.fetched_at, "sha256": self.sha256}


# A year the request names. The owner's ruling of 2026-11-25 (the edition check): X35 asked for the CODATA 2018
# value and every page its proofs were made on was the 2022 adjustment, so the words of the 2018 value were
# truly absent from them and the answer said the value was not stated. A page that does not carry a year
# the question names is not shown to be the edition the question is about, so it proves nothing. Read over
# 453 stored proofs on 302 pages (2026-11-25, docs/proposals/2026-11-25-edition-check.md): 12 of 419 scored
# proofs dropped (10 X35, 2 X38), none of the 102 on questions whose key says none. A year in the search
# words that the request does not name is a guessed answer ("2025 to 2043"), not an identifier: not counted.
_YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")


def edition_missing(request: str, words: list[str], text: str) -> set[str]:
    """The years the request names and the ask's search words repeat that are on no part of `text`."""
    named = set(_YEAR.findall(request)) & set(_YEAR.findall(" ".join(words)))
    return named - set(_YEAR.findall(text)) if named else set()


# A part number the request names. The owner's ruling of 2026-11-28 (the part check): X41's three wrong answers
# quoted a thermal table marked found that belongs to the AVR DA family, not the ATmega328P the question names;
# the words were on the page, and nothing asked whether the page was about that part. A part number is a word
# that starts with a letter and has at least two capitals and two digits (ATmega328P, IRF540NPbF, LM317, EH40,
# DS40002061B), so log10, IPv4, NIS2, WOFF2, 000B and a CELEX number are not. Read over every confirmed quote
# of the stored runs (2026-11-28, docs/proposals/2026-11-28-part-check.md): 4 of 260 questions name one, and
# of the 80 pages that held a confirmed quote on them the rule refuses 8, six about another part and two that
# were unreadable when fetched again, and no right page. A looser first rule (any word with a letter and a
# digit) refused 18 right pages on 4 other questions, which is why it is this narrow.
_PART_WORD = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*\d[A-Za-z0-9]*(?![A-Za-z0-9])")


# A chemical formula is not a part number (owner's ruling, 2026-12-02, final audit S4-2): H2SO4 and Fe2O3 have
# two capitals and two digits, and a page about sulphuric acid that wrote "sulfuric acid" was refused as about
# another part. A word is a formula when it is wholly element symbols, each with a count of at most two digits;
# BC547 is not (C547 is no count), nor is LM317 (L is no element).
_ELEMENTS = frozenset("""H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As
Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf
Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg Bh Hs Mt Ds Rg
Cn Nh Fl Mc Lv Ts Og""".split())
_FORMULA = re.compile(r"(?:[A-Z][a-z]?\d{0,2})+")
_SYMBOL = re.compile(r"([A-Z][a-z]?)\d{0,2}")


def _formula(word: str) -> bool:
    return bool(_FORMULA.fullmatch(word)) and all(s in _ELEMENTS for s in _SYMBOL.findall(word))


def part_numbers(request: str) -> list[str]:
    """The part numbers the request names, in the order first named."""
    out: list[str] = []
    for word in _PART_WORD.findall(unicodedata.normalize("NFKC", request)):
        if (sum(c.isupper() for c in word) >= 2 and sum(c.isdigit() for c in word) >= 2
                and not _formula(word) and word not in out):
            out.append(word)
    return out


def _bare(text: str) -> str:
    """Lower case, letters and digits only: 'IRF540N PbF' and 'irf540npbf' compare equal. NFKC first, so a
    full-width or ligature form of a part reads as the part (final audit S4-2)."""
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", text).lower())


def _named(part: str, text: str) -> bool:
    """Does `text` name this part, as a whole word?

    Spacing and marks inside the part are still allowed ('IRF540N PbF'). A part runs to a letter or digit
    that is not its own (owner's ruling, 2026-12-02, final audit S4-2): a page of the LM317T, or of SS316L,
    named the LM317, or 316, because the part was a string inside a longer one.
    """
    chars = _bare(part)
    if not chars:
        return False
    pattern = "(?<![a-z0-9])" + "[^a-z0-9]{0,2}".join(map(re.escape, chars)) + "(?![a-z0-9])"
    return re.search(pattern, unicodedata.normalize("NFKC", text).lower()) is not None


def other_part(request: str, text: str) -> list[str]:
    """The request's part numbers when `text` names none of them; [] when it names one, or the request none."""
    parts = part_numbers(request)
    if not parts:
        return []
    return [] if any(_named(p, text) for p in parts) else parts


def prove(terms: dict[int, list[str]], read: dict[str, Any], request: str = "") -> list[Proof]:
    """The proofs: for each ask with at least MIN_TERMS words, each page read in full that has none.

    `read` is the pages read in full, by address (a `Source` that was fetched); a page that was not read
    in full is not in it and so proves nothing. Free and deterministic: no model reads a page here.
    `request` is the user's request: a page that carries no year the request names and the ask's words
    repeat is of another edition and proves nothing (the edition check, above); a page that names none of the
    part numbers the request names is about another part and proves nothing (the part check). Without it every
    page counts.
    """
    proofs: list[Proof] = []
    texts = {url: Searchable(page.text) for url, page in read.items()}
    for ask in sorted(terms):
        words = terms[ask]
        if len(words) < MIN_TERMS:
            continue
        for url, page in read.items():
            # Runs of space count as one: a scan whose text layer was one
            # stamp and 652 line breaks counted 664 and proved an absence
            # (final audit, 2026-12-02), the X3 case at a larger size. Prose
            # keeps its length, so the measured cut does not move.
            if len(" ".join(page.text.split())) < MIN_PROOF_PAGE_CHARS:
                continue
            if any(texts[url].has(word) for word in words):
                continue
            if edition_missing(request, words, page.text):
                continue
            if other_part(request, page.text):
                continue
            proofs.append(Proof(
                ask=ask, terms=tuple(words), url=url, chars=len(page.text),
                pages=int(getattr(page, "pages", 0) or 0), fetched_at=page.fetched_at,
                sha256=page.sha256))
    return proofs


def render_proofs(proofs: list[Proof]) -> list[str]:
    """The lines a lookup hands on for its proofs. No line, and no heading, when there are none."""
    if not proofs:
        return []
    return [
        "Proofs of absence, made by the harness (not a model) by searching the full text of pages it "
        "read in full; asks are numbered as in the request's list of asks. Each is about the page it "
        "names and no other:",
        *(proof.render() for proof in proofs)]
