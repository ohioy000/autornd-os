# AutoRnD 1.0 — release notes (DRAFT, not released)

**Status: a draft for the owner. Nothing is tagged.** 1.0 waits for three things on record (`docs/release-notes.md`, "Why 0.2.0
and not 1.0"): a person, not an agent, starting the project from the README (`docs/first-try-note.md`); the owner's word on the held
bar 2 (`docs/reviews/2026-12-01-bar-2-evidence.md`); and the owner's approval of how the accuracy is described below.

## What it is

A harness that answers an engineering, regulatory or technical question by reading the documents itself: it triages the request,
looks the answer up, fetches and reads the pages, writes an answer that cites the passages it found, re-computes figures when a
calculation is involved, and tells you in the delivery which figures stand in a passage found on its page and where to be careful.
It runs on any OpenAI-compatible endpoint with inexpensive models; it names and recommends none.

## How accurate it is (wording for the owner to approve)

- **About 93 to 95 percent of answers are right** on expert questions whose answers are written in public documents. Measured on
  two hold-out sets written after the harness was tuned, every answer read against signed keys by two readers: 104 of 109 and 118 of
  125 answers made on the first set asked again (2026-11-24), 169 of 174 on the second (2026-11-22, 97 percent), and 39 of 40 when 40
  of those were asked again after the last changes (2026-11-28).
- **Per answer made.** When the model provider fails, an answer can be undelivered; on one bad hour 17 of 126 were. The harness now
  waits minutes, not seconds, before giving up on a provider timeout, but that is not yet measured live.
- **A frontier model asked directly did better on new questions** (42 of 42 against 113 of 126, 2026-11-18), at about nine times the
  cost an answer. AutoRnD is a way to get grounded, cited answers cheaply and to see what they rest on; it is not a way to beat a
  frontier model on accuracy.
- **What moved accuracy was reading the right page,** not more models, tiers or pins. Added machinery has not been shown to raise it.

## What a confirmation means, and does not

"The figures this answer gives for ask N stand in a passage found on its page" means those words were found on a page the harness
fetched. It does not mean the page is the current version or the right document. A superseded instrument's page that is still
online is confirmed like any other: in about 900 answers on untuned questions this happened once (and 3 times in 81 answers to
questions picked because they had failed). A page about another part than the one the question names is no longer counted.

## Known limits

- **A wrong figure printed on a real page is not caught** (above).
- **It can say "not stated" about something the sources do state,** when a page was read empty or in part. The delivery carries a
  caution; it is a flag, not a stop.
- **A right figure can come with a wrong claim beside it.** The checks read the figures a question asks for, not the prose around them.
- **Some sites refuse to be read** (logins, challenges, scanned PDFs); the delivery says so.
- **Answers scatter:** the same question can be right on one run and wrong on the next.

## Changed since 0.2.0

- Script-built page frames and DSpace repository frames are followed to the document they stand for, not read as empty pages.
- A host is reached on its IPv4 address first (a dual-stack host hung every fetch on a machine with no IPv6 route).
- A proof that something is not stated counts only on a page of the edition the question names, and not on a page about another part.
- A passage on a page about another part than the question names backs nothing.
- Provider timeouts and rate limits are retried over minutes instead of seconds.
- A call refused for want of a provider key books no cost.

## How to run it

See the README's Quick Start. With Python 3.11 or later, a provider key and six model ids in `.env`:
`pip install -e .`, `python -m autornd.preflight`, `uvicorn autornd.main:app --port 8100`.
