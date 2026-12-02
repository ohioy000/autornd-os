# Final audit before the 1.0 freeze: the guidelines (2026-12-02)

**Written and merged before any auditor starts,** so the rules cannot be bent to fit what is found. The audit is free: no
provider call, no spend. The report will be `docs/reviews/2026-12-02-final-audit.md`.

## Why

The last full audit was the user-path audit of 2026-11-16 (`docs/reviews/2026-11-16-user-path-audit.md`). Since then about
twenty pull requests changed fetching, PDF reading, proofs of absence, the edition and part checks, retries, migrations and the
delivery. The owner asked for one last full audit, by subagents, before the code is frozen for 1.0.

## What counts as a finding

A finding is one of these, with file and line and a concrete failure scenario (this input or this state gives this wrong result):

- an input or state that gives a wrong result or a crash;
- money spent, reserved or booked wrongly, or a call that escapes the spend guard;
- a key, a private corpus or a traceback that can reach someone it should not;
- a claim in a document that the code or the record contradicts;
- a test that would still pass if the line it guards were broken.

Style, naming taste and "could be cleaner" are not findings. A risk with no scenario is a note, not a finding.

## Severity

- **Blocker:** a wrong answer delivered as confirmed, money lost or not counted, a key exposed, an endpoint open to a caller it
  should refuse.
- **Defect:** wrong, but caught, visible to the user, or harmless to the answer.
- **Doc:** a stated fact that is false.
- **Note:** worth knowing, nothing wrong today.

## The boundary decides who acts

Each finding is classed by the test in `CLAUDE.md`: does fixing it change **what the harness would conclude**, or only **how
reliably it reaches a conclusion**?

- **Instrument repair:** repaired in this round, one commit each, with a test proven by breaking the line it guards (rule 8).
- **Behaviour change:** not touched. Listed for the owner's ruling with a recommendation.

## How the audit runs

1. **Eight auditors, one slice each, in parallel, read-only.** They read code, tests and the record, may run the suite and
   provider-free probes, and edit nothing. None reads `.env` or makes a provider call.
2. **Every finding is checked again** by the executor, with a probe or by reading the line. A finding that cannot be reproduced is
   listed as "not confirmed", never dropped in silence.
3. **One round.** Repairs found are made once; nothing new is built. What the round does not settle goes to the owner.

| # | Slice |
|---|---|
| 1 | Money: reservation and release by identity, retries, unreconciled liability, budgets, the time watchdog |
| 2 | The graph and engine: spec, the condition grammar, loops, the executor, phases, the API entry point |
| 3 | Reading the web: fetch limits, redirects and private addresses, IPv4 first, page frames, the PDF worker |
| 4 | Grounding: quotes and their statuses, the edition and part checks, proofs of absence, context counts |
| 5 | Verdicts and the delivery: coercion, required fields, the checks, confirmations, cautions and gaps |
| 6 | API, sign-in, database and start-up: the loopback rule, owner filtering, limits, migrations, health, Docker, CI |
| 7 | Measurement integrity: frozen keys, scorer versions, the runner, trace manifests and their sha256 |
| 8 | Documents and tests: README, the hand-overs, the 1.0 draft and the stated counts against the code and record; guards that cannot fail; skipped tests |

## Out of scope

Model choice and accuracy (measured already), rewriting `CLAUDE.md` or `AGENTS.md`, and anything that needs a provider key, a
browser or money. What the audit could not check is said in the report.
