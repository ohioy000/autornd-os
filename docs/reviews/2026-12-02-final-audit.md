# Final audit before the 1.0 freeze — 2026-12-02

Run under `docs/reviews/2026-12-02-final-audit-guidelines.md` (#354), which was merged before any auditor
started. Eight read-only auditors took one slice each. I checked every finding again by reading the line or
by a provider-free probe before it counted. One repair round: PR #356. No provider call; spend '$0'.

## The short answer

**Nothing found blocks the freeze once #356 is merged**, except what is the owner's to rule (below). The
findings that could put a wrong answer in front of a reader as right (a PDF read as junk text backing a
proof of absence; a whitespace-padded scan proving a word absent; a figure confirmed by a page with the
other sign or a decimal comma; an ask confirmed when one of its figures was on no page) are repaired, each
with a test proven by breaking its line.

## Repaired in #356 (instrument repairs)

| Slice | Finding | Severity |
|---|---|---|
| 3 web | A PDF served as `text/html` was decoded as text (234,008 characters of junk) and could back a proof of absence. The bytes now win. | blocker |
| 3 web | HTML and JSON were turned into text on the event loop (11 MB held it 9.5 s; the 60 s limit could not fire). Now off the loop. | defect |
| 3 web | A DSpace frame could loop (487 hops) and its bundle and bitstream links were followed to any host. Followed once, on its host, counting pages. | defect |
| 3 web | A charset named only in a meta tag was ignored. | defect |
| 4 grounding | A proof of absence counted raw length, so one stamp and 652 line breaks passed the 200-character floor. Runs of space now count as one. | blocker |
| 4 grounding | A table quoted from a plain or Markdown page was marked not found. The quote is looked for as written first. | defect |
| 4 grounding | The caution called a passage on a page about another part "not found". | defect |
| 5 delivery | The figure check dropped the sign (-40 backed by 40). | blocker |
| 5 delivery | A comma was always stripped (15 kW backed by "1,5 kW"). Now only as a thousands separator. | blocker |
| 5 delivery | An ask with two results was confirmed when one was on no page. | blocker |
| 5 delivery | Figures printed to six digits (1234567 became 1.23457e+06 and was never backed). | defect |
| 5 delivery | With no proof stored, the gaps line said a search had found nothing. It now says no search backs the claim. With no ask anchored, a none-stated claim got no caution; it does now. | defect |
| 5 delivery | An exponent thousands of digits long raised ValueError. | defect |
| 1 money | The no-choices re-post loop booked only its last attempt (up to six re-posts under one reservation). Each attempt now keeps its own worst case and is re-guarded. | blocker |
| 1 money | `usage: null` raised after a paid call. | defect |
| 1 money | Two guard lines (exact fit; calls in flight against the call ceiling) could be broken with no test failing. Pinned. | test |
| 2 engine | A null or string in a reviewer's list field raised TypeError after every reviewer was paid. | defect |
| 2 engine | A triage that assigned nobody raised IndexError at implement. The domain lead builds. **I chose the lead as the fallback; the owner may rule otherwise.** | defect |
| 2 engine | The loader accepted a gate with no `on_fail`, a misspelt `on_exhausted_status`, a bound below 1 or boolean, a loop that owns itself, and a non-mapping node. All refused at load. | defect |
| 6 API | `GET /api/settings` showed the database password. Hidden. | blocker |
| 6 API | A non-ASCII key, an unknown profile (also left stored), an id past 2^63 and a list limit of -1 each answered 500 or the whole table. Now 401/404/422. | defect |
| 6 API | The owner filter on the run list, the sync gate's release and the start-up's end-stranded-runs call were unguarded. Pinned. | test |
| mine | Preflight checked only the last provider a seat names. Every provider is checked. | defect |
| 7 measurement | The rate table counted skipped runs in its denominator. | defect |
| 7, 8 docs | Counts (2776 tests, 113 files), suite duration (about 3.5 min, not 9 s or 90 s), the README list-runs line, the docs map, `.env.example` (MODEL_JUDGE twice; four settings missing), model names in CHANGELOG and the guard that missed them, the 1.0 draft's stated bases (97 percent untuned on hold-out 2; 93 to 95 on hold-out 1, which the fixes were made against; 16 of 126 plus one stopped by the harness; 874 answers are not 874 independent questions), the bar-2 note's label, line cites in `.claude/context`. | doc |

Four tests that pinned wrong behaviour were corrected under rule 7 (two gaps sentences, one TLS-retry
booking, one engine-guard test fed a status the loader now refuses). Each is named in its commit.

## For the owner's ruling (behaviour changes, not made)

| # | Finding | My recommendation |
|---|---|---|
| S5-1 | The figure check ignores the unit for figures of two or more digits: 25 minutes is backed by a page's 25 hours. | Compare the unit's family when both sides name one. Highest of these. |
| S4-5 | `quote_found` is loose: case folded (mW vs MW), no token boundary ("0 V" inside "30 V"), `^` and `~` dropped. | Keep case for unit symbols and require a token boundary. |
| S4-2 | The part rule takes formulas (H2SO4) as part numbers and treats suffixed parts as the same (LM317T vs LM317, SS316L). | Exclude formulas; treat a suffix as a different part unless the page says it is a variant. |
| S6-1 | The loopback rule ignores the Host header, so a hostile web page can reach a keyless local server by DNS rebinding and start runs or change settings. | Allow only loopback Host names when no key is set. Before 1.0. |
| S1-3 | `BudgetExceeded` is swallowed in recompute samples, switches and advisory nodes, so a run can finish "completed" above its ceiling. | Let it end the run as budget-stopped. |
| S2-3 | After a routed `blocked_gate` recovery, the build loop reruns the rest of its body. | Rule which is meant; I think the rerun is not. |
| S3-6 | The refusal list (sites that refuse fetching) lasts the whole process and a passing 429 puts a site on it. | Expire entries, and do not count a 429. |
| S5-3 | The gate ignores an ask given as the string "1" while the delivery reads it. | Normalise ask numbers in the verdict. |
| S5-4 | Review severity is compared to a literal, so "Critical" is not critical. | Pass it through `normalise_key()`. |
| S5-5 | `coerce_cost_estimate` keeps the first three digits ('$1234.56' becomes 123), against D26 ("never invent"). | Parse the whole number or leave it empty. |
| S8-12 | `.env.example` carries dollar prices and provider names; rule 4 says no prices. | Remove the prices. |
| S6-2 | Secret masking shows the last four characters. | Show none. |

## Not repaired, noted

- The five `.log` files named in three manifests of 2026-11-25 (`dspace-frames` DS-A and DS-B, `edition-check`,
  `page-quality` PQ-H and PQ-T) were never committed (`*.log` is git-ignored) and exist nowhere now. Their
  results files are in `docs/traces/` and their checksums hold; the logs are lost. The manifests are left as
  they ran.
- The readers' verdicts behind the 39/40 breakage check are not in `docs/traces/`.
- Gzip peak memory, NAT64 addresses counted as global, only the first resolved address tried, no resource
  limit on the PDF worker, the Docker image runs as root with no volume, `.dockerignore` matches only at the
  root, `tests/test_absence.py:184` passes on an empty input, a ±1 s window in `test_user_path.py` can flake
  under load, a startup catalogue failure leaves the spend guard blind for the process.

## What no auditor could check

A browser, a live provider, real DNS rebinding against a running server, and the US provider order set on
2026-12-02 under load (see `2026-12-02-us-providers.md`; preflight only).
