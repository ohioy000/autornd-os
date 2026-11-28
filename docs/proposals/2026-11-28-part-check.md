# Proposal: a page about another part confirms nothing (2026-11-28)

**Status: a proposal for the owner's ruling. It changes what the harness confirms, so it is not built.** Replay free, from stored runs
(`docs/probes/part_check_replay.py`); no money was spent.

## The problem

X41 asks for a thermal figure from the ATmega328P datasheet, which prints none. Three answers gave 60 °C/W and quoted a table the harness
marked `found`. The table is real, on Microchip's site, and belongs to the **AVR DA family** (AVR128DA28), not the ATmega328P. The quote was
on the page, so the check confirmed it; nothing asked whether the page was about the part the question names. The edition check (#341) is
the same idea for years: a page of another edition proves no absence. This is the same idea for part numbers.

## The rule

- **A part number** is a word in the request that starts with a letter and has at least two capital letters and two digits:
  `ATmega328P`, `IRF540NPbF`, `LM317`, `EH40`, `DS40002061B`. Not `log10`, `IPv4`, `NIS2`, `WOFF2`, `000B` or a CELEX number.
- **A page about another part** is one that names none of the request's part numbers (compared with case, spaces and punctuation removed).
- **What changes:** a quote on such a page is recorded `other_part` instead of `found`, so it confirms nothing and the delivery says why; and
  the same page proves no absence (as the edition check does). A request that names no part number is untouched.

## What the replay found

Every confirmed quote in the stored runs, on every question of the five sets, with its page fetched again:

| | |
|---|---|
| Questions in the sets | 260 |
| Questions that name a part number | 4 (X33, X41, X42, H12) |
| Pages that held a confirmed quote on those 4 | 80 fetched |
| Pages the rule would refuse | **8**, all on X41 and X42 |
| Of those, about another part | **6**: the AVR DA, AVR SD, PIC18-Q10 and PIC18-Q71 thermal pages and a TI op-amp datasheet (X41); the IRFI540N datasheet, a sister part (X42) |
| Of those, unreadable when fetched again | 2: an IRL540N PDF with almost no text, and a Mouser notice that now answers "access denied" |
| Right pages refused | **0** |

A first, looser rule (any word with a letter and a digit) refused 18 right pages on 4 other questions (`log10`, `000B`, `WOFF2`, a CELEX
number). That is why the rule is narrow.

## What it would and would not do

- **Would:** stop X41's wrong-family figure from being marked confirmed, and X42's sister-part datasheet the same way. The answer model still
  writes what it writes; the delivery loses the false confirmation and gains a caution.
- **Would not:** make X41 right by itself. The answer could still give 60 °C/W, unconfirmed. Whether an unconfirmed figure is held back is a
  separate rule already on record.
- **Narrow by design.** 4 questions in 260 name a part. It helps datasheet work and does nothing elsewhere.

## Limits

- The replay reads pages as they are now, not as they were read in the run; two of the 8 refusals are that.
- A page that names the part only in an image or a header the reader drops would be refused. None was seen; it is possible.
- In-sample: X41 is why the rule exists.

## Asked of the owner

Rule yes or no. If yes, I build it with tests and break-proofs, behind the same path as the edition check, and replay it once more before merge.
