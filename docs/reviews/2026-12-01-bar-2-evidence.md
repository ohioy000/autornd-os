# Bar 2: a confirmation beside a wrong figure, the evidence for the owner's ruling (2026-12-01)

**Status: evidence for a ruling the owner holds. Nothing here changes the harness.** Free: read from the reviews and the stored run
records; no money was spent.

## What the held bar is

The hold-out run of 2026-11-17 (`docs/reviews/2026-11-17-holdout-run.md`) preregistered "no confirmation beside a wrong figure" and
missed it once: **X31** named the 2015 licence as the one in force where the 2025 licence is, and the delivery's line "The figures this
answer gives ... stand in a passage found on its page" stood beside it, because a superseded instrument's page still printed it. The
preregistration held the release for the owner; 0.2.0 went out with the limit stated, and 1.0 waits for the owner's word on the bar.

## How often it has happened since

Every run since the hold-out run of 2026-11-17, as its review counted it (the count is "a confirmation beside an answer whose
confirmed figure is wrong", read by hand). Corrected by the final audit of 2026-12-02: this line first said these were runs on
questions the harness was not shaped against. They are not all: the final tally's 361 include 137 questions of the sets the harness
was built against and 56 field re-asks, and the 125 are the first hold-out set asked again, the set the week's fixes were made against.
The 874 are answers, and the same questions recur from row to row.

| Run | Answers | Confirmation beside a wrong figure | Record |
|---|---|---|---|
| Hold-out 1, 2026-11-17 | 122 made | **1** (X31); X34 arguable | `2026-11-17-holdout-run.md` |
| Hold-out 2, 2026-11-22 | 226 delivered | **0**; Y124 beside a partly-right answer, the confirmed 25 Hz figure right | `2026-11-22-holdout2-run.md` |
| Final tally, 2026-11-23 | 361 delivered | **0** of 13 not-right | `2026-11-23-final-tally.md` |
| Its re-asks, 2026-11-23 (questions chosen for having failed) | 81 delivered | **3** of 17 not-right: Y115 twice, Y124 once | same |
| Hold-out 1 asked again and its retry check, 2026-11-24 | 125 made | **0**; X39 carries one beside a right figure (42,000 gallons) with a wrong definition beside it | `2026-11-24-first-holdout-same-set.md` |
| 40 hold-out 2 questions, 2026-11-28 | 40 | **0** | `2026-11-28-holdout2-sample.md` |

For the runs of 2026-11-24 and 2026-11-28, I rebuilt each not-right answer's delivery from its stored phases with the delivery's
own functions (`_checked_figures`, `_confirmations`), since those reviews did not tabulate confirmations. The confirmation logic has
not changed since those runs (`git diff 957bc08 HEAD -- autornd/api/routes.py` adds only a caution); Y68 and two others rebuilt
with exactly the cautions they shipped.

**In short:** on the ordinary runs, 1 in 874 answers (X31; 2 counting the arguable X34), a count of answers, not of independent
questions. On questions picked *because* they had
failed, 3 in 81. It is rare, it clusters on a few questions, and it is not absent.

## Would anything built since stop it?

- **The part check (#350)** stops a confirmation from a page that names none of the request's part numbers. X31, Y115 and Y124 name
  none, so it does not apply.
- **The edition check (#341)** stops a *proof of absence* on a page of another edition. It does not touch confirmations.
- **So the class stays:** a wrong figure printed on a real page of a real document (a superseded instrument, another source's
  number) is confirmed like any other, because the confirmation means "these words are on a page found", not "this page is the right
  one". The README says so in its Limitations.

## What the owner can rule

1. **Lift the bar with the limit stated** (my recommendation): 1.0 says plainly that a confirmation means the words were found on a
   page, not that the page is current or the right document, and gives the rate above. This is how 0.2.0 went out.
2. **Hold 1.0 for a guard:** a design for checking that a confirmed page is the current instrument. Judges and second models were
   tried and caught nothing (`docs/MODELS.md`); a design would need a ruling and a measurement.
3. **Narrow the bar's words** to exclude years and names. Not recommended: X31 was a year, and that is the case that matters.
