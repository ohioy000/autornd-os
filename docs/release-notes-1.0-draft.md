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

- **About 93 to 97 percent of answers are right** on expert questions whose answers are written in public documents, every answer
  read against signed keys by two readers. On the second hold-out set, which nothing was tuned against, 169 of 174 (2026-11-22,
  97 percent, counting two blocked answers as not right). On the first hold-out set 113 of 122 answers made (2026-11-17) and 104 of
  109 when it was asked again (2026-11-24), 93 to 95 percent; the fixes since were made against that set, so it is not an untuned
  figure. 40 questions of the second set asked again after the last changes read 39 of 40 (2026-11-28), a check that nothing broke,
  not a new figure.
- **Per answer made.** When the model provider fails, an answer can be undelivered; on one bad hour 16 of 126 were, and one more was
  stopped by the harness itself. The harness now waits minutes, not seconds, before giving up on a provider timeout, and the provider
  order names two or three providers a seat; neither is yet measured live.
- **A frontier model asked directly did better on new questions** (42 of 42 against 113 of 126, 2026-11-18), at about nine times the
  cost an answer. AutoRnD is a way to get grounded, cited answers cheaply and to see what they rest on; it is not a way to beat a
  frontier model on accuracy.
- **What moved accuracy was reading the right page,** not more models, tiers or pins. Added machinery has not been shown to raise it.

## What a confirmation means, and does not

"The figures this answer gives for ask N stand in a passage found on its page" means those words were found on a page the harness
fetched. It does not mean the page is the current version or the right document. A superseded instrument's page that is still
online is confirmed like any other: in the 874 answers of the runs since 0.2.0 this happened once (and 3 times in 81 answers to
questions picked because they had failed). Some of those 874 are answers to questions the harness was built against, and the same
questions recur from run to run, so this is a count of answers, not of independent questions. A page about another part than the one the question names is no longer counted.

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
