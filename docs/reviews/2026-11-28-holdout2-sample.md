# 40 hold-out 2 questions asked again of the harness as it is now, 2026-11-28

Preregistered in `docs/preregistration-20261128-holdout2-sample.md` (7012497), pushed alone before the spend. The owner's word: "Only 1
dollar in credits make it earn", then the choice of this sample over a hand-written fresh set. **'$0.6036'** was spent by the run's own
count of a ceiling of '$0.88' ('$0.6014' read from the account). Files and sha256 are in `docs/traces/20261128T-holdout2-sample-MANIFEST.sha256`.

## The point

- **39 of 40 right, the same as on 2026-11-22.** The prediction was 37 to 40; the bar for "no regression" was at least 37 with no newly wrong
  question. Both are met.
- **The one miss is the same question both days:** Y68, a trap (the UI Events section on wheel events moved to Pointer Events, so the
  value is not stated there). The answer reports the move but still gives `wheel` as UI Events' value. Read `partly` (not right).
- **40 of 40 delivered.** No 504 and no 429 in the logs, so the wider retries did not fire: they are still unmeasured live.
- **The part check did not fire,** as predicted: none of the 40 names a part number by its rule.
- **So the week's fixes broke nothing that 40 untuned questions can see.** This is a check for breakage, not a new accuracy figure.

## What was run and how it was read

Main at `d868120`, the owner's `.env` unchanged (no pins, fallbacks off), profile `engineering`, workflow `answer-and-recompute`, one
draw each, in two shards. The 40 questions were drawn by seed from groups 1 to 9 of hold-out 2 (the list is in the preregistration).
Four blind readers, model agents given only the question, the signed key and the answer under codes shuffled by seed
(`docs/traces/20261128T-holdout2-sample-reading-codes.json`), read all 40: 39 right, 1 partly. I read the one not right and five right
answers drawn by seed (`random.Random('h2sample-second-reading-20261128')`: Y56, Y61, Y81, Y88, Y95) against their keys and agreed with
every verdict. The scorer was not used.

## The numbers

| | Now | 2026-11-22 (arms N1 and N2) |
|---|---|---|
| Right of 40 | **39** | 39 |
| Not right | Y68 (partly, trap) | Y68 (wrong, trap) |
| Delivered | 40 | 40 |
| Cost an answer | '$0.0151' | '$0.0127' to '$0.0161' |
| 504 or 429 in the log | none | |
| Units with a caution | 9 | |

## What is not claimed

- That the harness's rate is 97.5 percent. At 39 of 40 the 95 percent interval runs from about 87 to 100 percent.
- That the wider retries work live. Nothing in this run needed them.
- Which change did what. The run checks that the changes together broke nothing on these 40.
