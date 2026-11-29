# Preregistration: 40 hold-out 2 questions asked again of the harness as it is now (2026-11-28)

Pushed alone, before any spend of this run. No answer of this run exists.

## The question

Since hold-out 2 was asked (2026-11-22, `docs/reviews/2026-11-22-holdout2-run.md`), the harness gained the reader-tier
routes, the page-quality and DSpace frame rules, the edition check, IPv4-first fetching, wider 504 and 429 retries and the part
check. None of them came from a hold-out 2 question. **Did they break anything on questions nobody tuned for?** The owner
chose this over a fresh set because the account holds '$1.0051' (read 2026-11-28) and a fresh set cannot be written for that.

## What is run

* **The tree:** main at `d868120` (the part check merged), in a clean worktree, the owner's `.env` unchanged (no pins, the
  answer seat's provider order as it stands, fallbacks off), profile `engineering`, workflow `answer-and-recompute`.
* **The questions:** 40 of the 118 hold-out 2 questions in groups 1 to 9 (Y1 to Y126 less the withheld), drawn by
  `random.Random('holdout2-sample-20261128').sample(ids, 40)`: Y1 Y7 Y17 Y18 Y22 Y31 Y34 Y36 Y44 Y46 Y56 Y61 Y62 Y64 Y65 Y68
  Y74 Y75 Y76 Y77 Y81 Y83 Y85 Y86 Y88 Y91 Y92 Y95 Y98 Y99 Y104 Y105 Y106 Y108 Y115 Y116 Y119 Y120 Y125 Y126.
* **One draw each, 40 answers,** in two shards of `docs/probes/short_workflows_measurement.py`, `MEASURE_SET=professional-holdout-2`.
* **The comparison:** the same 40 questions' answers in arms N1 and N2 of 2026-11-22 (same profile, same answer model, one
  draw). There, 39 of the 40 were right; Y68 was wrong (a trap).

## Money

Stated before the spend: expected **'$0.64'** (40 answers at N1/N2's '$0.0127' to '$0.0161'); each shard capped at **'$0.40'**;
**ceiling for the run '$0.88'**, under the '$1.0051' the account holds. Stops: any 402 or out-of-credit message, a
`spend_guard_blind` entry, a pinned model, the run's spend past '$0.88' (read from the account between units; the processes
are stopped there). On a stop the work halts and is reported as read.

## How it is read

As hold-out 2 was (D50): every answer read against the signed keys, **right when every key item is right**, a trap right only
if it says so. Blind readers given only the question, the key and the answers under codes; I read every answer that is not
right and a seeded sample of right ones before looking at the old labels. The scorer is not used.

## Predictions (before any answer is read)

* **Right: 37 to 40 of 40.** The old figure on these 40 was 39.
* **Undelivered: 0 to 2.** A 504 or 429 in the log is reported with whether the wider retry carried the unit.
* **The part check** fires on none of these 40 (none names a part number by its rule); any `other_part` entry is a finding.

## What decides

* **No regression** when right answers are **at least 37 of 40** and **no question right on 2026-11-22 is wrong now for a reason
  a change of this week causes** (each not-right answer is traced to its cause).
* **A regression** otherwise; it is named and traced, and nothing new is added until it is understood.
* Reported as it reads. A rule changed after the reading is reported as changed after.

## Limits

* **40 answers are few:** at 39 of 40 the 95 percent interval runs from about 87 to 100 percent. This is a check for breakage,
  not a new accuracy figure.
* **One draw on each side.** The old run's draw and this one are single draws; a miss on either can be chance.
* **The provider's condition** differs between the two days and cannot be held fixed.
