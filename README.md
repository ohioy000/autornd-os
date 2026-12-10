# AutoRnD

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-3165%20passing-brightgreen.svg)](#testing)

**A harness that lets low-cost models answer precise expert questions, shows what each answer rested on, and says honestly what it checked.**

You send a request in prose. A workflow defined in a YAML file triages it, grounds it in sources, writes one answer and checks that answer with free deterministic code. The answer comes back with what was checked against a source and what was not.

It is built for precise professional questions that name their rule or standard. It talks to any OpenAI-compatible endpoint.

**Who it is for.** People who ask many precise questions and need to see what each answer rested on: a team checking regulations, standards and datasheets, for example. It is built to cost far less an answer than asking a frontier model directly. The trade, as measured: it is slower, and on questions written after it was fixed it was less often right than a frontier model asked directly with web search. For a handful of questions, asking a frontier model with search is the simpler way. The figures are in [`docs/MODELS.md`](docs/MODELS.md) and the [release notes](docs/release-notes.md); this README does not restate them. **You choose every model:** AutoRnD ships no defaults and recommends none, and the choice is as much of the harness as the code is. See [Choosing Models](#choosing-models).

## What It Does

A request that names no workflow runs the default, [`workflows/answer-and-recompute.yaml`](workflows/answer-and-recompute.yaml):

1. **Triage.** One call on the triage tier classifies the request: its domains, its risk and its specialists.
2. **Asks.** One call on the triage tier quotes what the request asks for. A free check keeps only the quotes that really occur in the request. When none do, the whole request is the one ask.
3. **Grounding.** The harness retrieves from the documents you ingested and, when a lookup is wanted, reads outside sources itself. See [Research](#research).
4. **One answer.** One call on the engineering tier, from the request, the asks and the grounding. It states its results as typed values, one for each ask that wants a value or a verdict.
5. **The gates.** The answer names the asks it answers with a proof or a reproducible computation (`answered`), the asks it cannot meet (`blocked_on`) and the lemmas it proves (`proved`). A run that answers at least one ask goes on, with the rest listed as open. One that answers none ends `partial` if it proved something and `blocked` if not. The run also ends `blocked` if the answer is still cut off mid-sentence after it has been written again three times, and, after the recompute, if the vote disagrees with an ask the answer claims (owner's ruling, 2026-12-05).
6. **Free checks.** Does the answer address each ask? Does it contradict a figure the request states? These are notes. They never block.
7. **Recompute vote, optional.** For a request judged to need a calculation, three blind samples recompute the typed results and a free check votes. A disagreement on an ask the answer leaves open, or one the same-meaning switch clears as worded differently, is a note. A disagreement on an ask the answer claims ends the run `blocked` (owner's ruling, 2026-12-05). It is off unless two optional tiers are set, see [Model Tiers](#model-tiers).
8. **Decision switches, optional.** Small yes/no questions on the decision tier, asked before and after the answer.

This workflow has no plan, no judge and no loop. Those belong to the other workflows, see [Workflows Are Files](#workflows-are-files).

What comes back is the answer, the lines that were confirmed against a source, the cautions, and the sources read. See [Ask a Question and Read the Answer](#ask-a-question-and-read-the-answer).

AutoRnD produces text. It does not run code, edit files or deploy anything.

## Status

AutoRnD is a research harness as much as a product. It measures itself, and the records say what it does and what it does not do. Read them before you rely on a workflow:

- [`docs/HOW-WE-GOT-HERE.md`](docs/HOW-WE-GOT-HERE.md) tells how the harness came to its present shape, why it has so many tests, and why its rules describe an architect and a coder.
- [`docs/MODELS.md`](docs/MODELS.md) names the models we ran for each tier and argues why inexpensive ones are the right choice for this work.
- [`docs/README.md`](docs/README.md) is a map of the record.
- [`docs/reviews/`](docs/reviews/) holds one dated report for each measurement.
- [`docs/traces/`](docs/traces/) holds the run records those reports cite.
- [`docs/carryover-2026-11-16.md`](docs/carryover-2026-11-16.md) says where the harness stands and what is planned.
- `HANDOVER.md` section 6 keeps the older measured facts.

What the records say, in short:

- **The lookup that reads the documents is the default.** It was compared with the older lookup on the professional question sets: [`2026-11-15-lookup-reads-documents.md`](docs/reviews/2026-11-15-lookup-reads-documents.md), [`2026-11-15-professional-baseline.md`](docs/reviews/2026-11-15-professional-baseline.md), [`2026-11-15-professional-hard-run.md`](docs/reviews/2026-11-15-professional-hard-run.md).
- **The cautions were rebuilt around the text the harness hands on:** [`2026-11-15-cautions-on-handed-on-text.md`](docs/reviews/2026-11-15-cautions-on-handed-on-text.md).
- **The recompute vote is off by default and kept for calculations.** It was proven on calculations ([`2026-10-18-d53-the-recompute-vote.md`](docs/reviews/2026-10-18-d53-the-recompute-vote.md)). On questions a document answers it was measured not to help ([`2026-11-16-recompute-samplers.md`](docs/reviews/2026-11-16-recompute-samplers.md), and the comment on `needs_calculation` in `switches/default.yaml`).
- **The default workflow runs no judges.** The reason is in the comment on `autornd_workflow` in `autornd/config.py`.
- **What is not caught** is under [Limitations](#limitations).

This README describes mechanisms and points to the records. It does not restate their figures, so it cannot fall behind them.

## Quick Start

You need Python 3.11 or later and an API key for an OpenAI-compatible provider. Docker is optional.

```bash
git clone https://github.com/ohioy000/autornd-os.git
cd autornd-os
python3 -m venv .venv && . .venv/bin/activate
cp .env.example .env          # then edit .env, see below
pip install -e .
python -m autornd.preflight   # checks the configuration, bills nothing
uvicorn autornd.main:app --port 8100
```

`python3 --version` must print 3.11 or later. If it prints an older version, make the virtual environment with `python3.11` or `python3.12` instead; `pip` refuses an older Python and says so. AutoRnD keeps its database (`autornd.db`) and its knowledge store (`chromadb_data/`) in the directory you start it from, so start it from the same place each time.

In `.env`:

- Set `OPENROUTER_API_KEY`. Set `OPENROUTER_BASE_URL` to use another OpenAI-compatible endpoint.
- Set a model for each of the six required tiers: `MODEL_TRIAGE`, `MODEL_ENGINEERING`, `MODEL_ARCHITECTURE`, `MODEL_ESCALATION`, `MODEL_RESEARCH`, `MODEL_SEARCH`. All six must be set to start, although the default workflow calls only four of them. See [Choosing Models](#choosing-models) and [Model Tiers](#model-tiers).
- Set `API_KEY` or `JWT_SECRET` if anything other than this machine will call the server. See [Auth, Limits and Deployment](#auth-limits-and-deployment).

[`.env.example`](.env.example) documents every setting and its default. It is the single source of truth for settings.

If a required tier is unset, AutoRnD refuses to start and names the tiers that are missing. `python -m autornd.preflight` asks the provider's catalogue whether each configured model and provider pin is real. It makes no model call, and it needs the network but not your key, because the catalogue is public. It prints one `[ok]` or `[FAIL]` line for each check and exits with status 1 if any failed. A `[FAIL] ... not in the provider catalogue` line means that model id is not one your provider serves; correct it in `.env`. At startup the server makes the same kind of check, and `GET /api/health` reports `ok` or `degraded` and names the tiers it could not verify.

The dashboard is at `http://localhost:8100/`. The server binds to loopback by default.

**What you should see on the first start.** With the key left empty, the server still starts and `GET /api/health` answers 200 with `"provider_key_configured": false`. Its `status` is about the model ids, not the key: `"ok"` when every tier id is in the provider's catalogue, `"degraded"` with each tier it could not verify under `unverified_models` (`"available": false`) when one is not. So read `provider_key_configured` to tell whether a key is set. That is the honest report, not a crash. A run submitted in that state ends `blocked` at once, bills nothing, and says why in `error`: `MissingProviderKey: No provider key is set. Put OPENROUTER_API_KEY in .env and restart the server.` Set the key, restart, and `/api/health` reports `ok`.

### Docker

```bash
docker build -t autornd .
docker run -p 8100:8100 --env-file .env \
  -v autornd-data:/data \
  -e DATABASE_URL=sqlite+aiosqlite:////data/autornd.db \
  -e CHROMADB_PATH=/data/chromadb \
  autornd
```

- **The image does not carry your `.env`.** [`.dockerignore`](.dockerignore) keeps every `.env*` file except `.env.example` out of the build, so a key never lands in an image you might push or share. The key reaches the container only through `--env-file` when it runs. If you build an image of your own from this tree, keep that file.
- **Keep the volume.** By default the image writes its SQLite file and its ChromaDB store inside the container, and both are lost when the container is removed. The `-v` and `-e` lines above put them on a named volume.
- **Set `API_KEY` or `JWT_SECRET` first.** A request that reaches the container through the published port is not a loopback caller, your own host included. With neither set it is refused with 403 and a sentence naming the fix. Only `/api/health` answers.

## Ask a Question and Read the Answer

Submit and wait for the result:

```bash
curl -X POST http://localhost:8100/api/workflows/sync \
  -H "Content-Type: application/json" \
  -d '{"request": "Under 14 CFR § 91.151, how much fuel beyond the first point of intended landing must an airplane carry to begin a flight under VFR conditions, by day and by night? Give each as a time at normal cruising speed."}'
```

Or submit, get an id back at once, and poll:

```bash
curl -X POST http://localhost:8100/api/workflows \
  -H "Content-Type: application/json" \
  -d '{"request": "..."}'            # 202, the id is in data.id
curl http://localhost:8100/api/workflows/<id>
```

Poll until `status` is `completed`, `partial`, `blocked` or `escalated`. With authentication on, add `-H "Authorization: Bearer <your API key or token>"`. A request may name its workflow: `{"request": "...", "workflow": "verify-first"}`.

**The premium model needs a spend limit.** When a premium model is set and triage sends a request to a role on the premium tier (in the engineering profile, the Applied Mathematician), the run stops after triage and asks. Its `error` says so, and `premium_limit_needed` gives the model, its price per output token and what a 65,536-token reply costs. Submit again with `premium_limit_usd`, the most you will spend on it (above 0, at most 100): `{"request": "...", "premium_limit_usd": 2}`. It is added to the run's spend ceiling, and the premium run is given more to work with, paid from it, 60 percent for the reply and 40 for what it reads: a premium reply gets as many tokens as 60 percent of what is left of the limit buys, up to 524,288, and waits for it as long as the run's time budget; the run's lookups read twice the pages and hand on as many characters as 40 percent of the limit buys at the premium model's prompt rate (four characters a token), kept to half the smallest context window among the seats that read them; and the premium role is asked to check its reading of each definition on small cases before it answers.

Both paths return the same record under `data`:

| Field | What it holds |
|---|---|
| `status` | `completed`, `partial`, `blocked` or `escalated` when the run has ended |
| `answer` | the answer, when the run completed or ended `partial` |
| `outcome` | beside the answer: the asks it `answered`, the asks left `open`, and what it `proved` |
| `candidate` | the last answer written, when the run did not complete. Nothing endorsed it |
| `confirmations` | what was checked against a source, in plain sentences |
| `cautions` | what a reader should know before relying on the answer, in plain sentences |
| `sources` | for each lookup: the documents named, each passage handed on, its page, whether it was `found` there, and the time and sha256 of the version read |
| `recompute_vote` | the vote's record. `skipped` is true when the samples did not run |
| `decisions` | every decision switch asked: its probability, choice, mode and route. Empty with no decision tier |
| `total_cost` | what the run spent. `unreconciled_liability` is the worst case of calls that failed after they were sent |
| `error` | `null` on a healthy run, otherwise why it stopped |
| `phases` | every step's typed record, the workflow file's name and sha256 first |

`confirmations` and `cautions` are written only for a completed run. Nothing routes on them. They are for the reader.

**A confirmation** names the asks whose figures stand in a passage that was found on its page. Found on its page means the words are there. It does not mean the answer is right, or that the page is the right rule.

**The cautions**, and what to do about each:

| The caution says | What it means | What to do |
|---|---|---|
| A figure is in none of the passages found on their pages | the answer states a number that no text the harness read contains | check that figure against the source yourself |
| Two pages give different figures for the same thing | the pages read disagree, for example an old edition beside the current one | open both pages in `sources` and see which one governs |
| A lookup ran, but nothing was checked against a source | it quoted no passage, or no page it named could be read, or no passage was found on its page | treat the answer as the model's memory. Ingest the document, or ask again naming a page that can be read |
| No lookup ran | figures and citations come from the model's memory. Not said beside a request judged to need a calculation | ask for sources in the request ("cite the source"), which always runs a lookup |
| The recompute vote disagrees with this answer | a majority of the blind samples computed another value for the ask named | recompute that ask by hand. `recompute_vote.disagreements` has both values |
| The recompute vote compared nothing, or did not run | said only when nothing else checked the answer either | as for the first rows: the answer is unchecked |
| The vote worded an ask differently, reached no majority, or could not compare an ask | that part of the answer was not compared, or differs only in wording | read that ask with more care |

## Choosing Models

Which model sits in each seat matters as much as the code around it. The harness is built to get precise answers from inexpensive models, and it does that only when every seat has a model that can do that seat's work. AutoRnD ships no defaults and recommends none, so the choice is yours. It is worth making on evidence.

**What each seat asks of a model.** A seat is a [tier](#model-tiers). Each asks for something different, and a model that cannot give it fails in a way that can look like a bad answer.

| Seat | What it must do | What goes wrong without it |
|---|---|---|
| Triage and the asks | Return a typed JSON verdict, fast and cheap, on every request | A reply in the wrong shape is rejected and asked for again, and every retry is a paid call. The risk that triage reads also sets how much checking the run does |
| Engineering, the answer | Write the whole answer as typed JSON, inside a long output ceiling | An answer cut off at the ceiling is written again, up to three more times. A model that cannot hold the shape fails the run |
| Research and search | Read pages and search the web. The search tier needs a model that can search | The lookup finds less, and the delivery says what it could not check |
| Judge, premium, escalation | Grade or direct work that a different model wrote | The check is only independent if the model is a different one |
| Decision | Return typed answers with probabilities, on the provider's decisions route | No switch is asked |

**Check before you pay.** `python -m autornd.preflight` reads the provider's public catalogue. For each tier and each pin it says whether the model exists, whether the provider you pinned serves it, and whether that provider's endpoint accepts what the harness sends: a typed reply and a token ceiling. It bills nothing. Run it after every change to `.env`.

**Pin the serving as well as the model.** One model id can be served by several providers, at different precision, and they differ in the length of their replies, their price and their answers. `OPENROUTER_PROVIDER_ORDER` pins a provider for each tier. With fallbacks off, a pin that names a provider which does not serve the model fails with a 404 and does not fall back quietly. [`.env.example`](.env.example) explains the form.

**Set rules for every serving.** Six settings, all empty by default, put the same rules on every call. `OPENROUTER_QUANTIZATIONS` lists the precisions a call may be served at, and `OPENROUTER_QUANTIZATIONS_SKIP` names the tiers left out of that rule, for a model only its maker serves. `OPENROUTER_REQUIRE_PARAMETERS` allows only providers that take every parameter the call sends, reasoning included. `OPENROUTER_DATA_COLLECTION=deny` refuses providers that keep or train on the data, and `OPENROUTER_ZDR` asks for zero data retention on the tiers it names, or `all`. `OPENROUTER_POLICY_EXEMPT` names models taken out of the data rules and the provider order while they are under test, and the server warns about each one at every start. While all six are empty, every request is exactly what it was without them. Preflight ends each tier with how many endpoints pass the rules, or which rule removed the last one, and `GET /api/health` names the rules in force. [`.env.example`](.env.example) explains each setting.

**Keep the check independent.** A model should not be the only check on its own answer. The judge, premium and architecture tiers exist so that a second opinion can come from a different model, and the independent pass is derived from the models you set.

**A model for one profile.** A profile can name its own model for a tier. This is for work where a model built for the field is worth having, a legal model for a legal team for example, while every other run stays on the model you already chose.

```
PROFILE_MODELS=<profile>:<tier>=<model-id>[@<provider>],<profile>:<tier>=...
PROFILE_MODELS=legal:engineering=vendor/legal-model@vendor
```

- `<profile>` is the profile's file name without `.yaml`. `<tier>` is any tier except `independent`, which is derived. The model id has a `/` in it.
- A pin changes that tier for that profile and for no other. It does not carry through `base:`, so a profile built on another one keeps the other's model. The setting ships empty, and while it is empty every profile runs on the tiers you set.
- A pin brings its own serving. With `@provider`, that provider serves it. Without one, the router chooses, and `OPENROUTER_PROVIDER_ORDER` is not applied to that tier, because that order was written for the tier's other model.
- `python -m autornd.preflight` and `GET /api/health` check the pins of every profile, so switching profile while the server runs never meets a model nobody checked. A pin for a profile that has no file fails preflight.
- The record of every eval run names the profile, the pins, and the model each reply came from, tier by tier.

**Which tier answers.** The answer is written by the lead that triage picks, on that role's tier. A profile that declares subjects has the subject's lead write it. A profile that declares none, as `general` does, has its system-view role write it, and that role is on the architecture tier. So pin the tier the lead of your profile is on. The four field profiles put every role that can lead on the engineering tier. The engineering profile's leads are on it too, except its systems architect, which is on the architecture tier.

**Measure the choice.** Run the same questions with each candidate and read the answers by hand. `python -m autornd.evals.cli` runs scenarios and writes a record that names the provider and the model that served each tier, the cost, and every reply rejected for its shape. Keep a candidate only if its replies hold the shape and its answers survive your own reading. [`docs/MODELS.md`](docs/MODELS.md) says what we measured and what we did not.

## Model Tiers

Each step is routed to a tier named by its job. You set one model per tier.

**Required** at startup, all six, whichever workflow you run:

| Tier | Job | Which workflows call it |
|---|---|---|
| **Triage** | triage and the asks | every workflow |
| **Engineering** | the answer. In `lean` also validate and review, in `full-team` also feasibility | every workflow that writes an answer |
| **Architecture** | the plan | `full-team`, `lean` and two probes. Not the default |
| **Escalation** | the autopsy after a build loop gives up | `full-team` only |
| **Research** | grounding: the retrieval queries and the briefing | every workflow but `triage-classify` |
| **Search** | outward lookups | every workflow but `triage-classify`, when a lookup is wanted |

**Optional**, each one turns its feature off when empty:

| Tier | Job |
|---|---|
| **Ranker** | orders retrieved documentation by usefulness. Empty, the research model ranks |
| **Premium** | the Double Check review a user can ask for after a run, and `full-team`'s independent pass on work that cannot be recalled. Empty, the Double Check endpoints answer 404 and the pass uses the architecture tier |
| **Judge** | validate, domain review and review in `full-team`, and validate in `verify-first`, on a different model from the one that wrote the answer. Empty, they run on the engineering tier. The default workflow does not use it |
| **Recompute** | the three blind samples of the recompute vote, and in `exhaustive_deep` the progress check that stops the solving loop when the answer stops improving, unless the progress tier is set. The samples run only when the decision tier is set as well and the `needs_calculation` switch routes yes. Otherwise the step records a skip, and the vote reads a skip as skipped, never as passed |
| **Progress** | the progress check in `exhaustive_deep`, on a model of its own, so the recompute samples keep theirs. Empty, the check runs on the recompute tier |
| **Reader** | small, fast models that read the long pages a lookup fetched, many stretches at once, and copy back the words that bear on the question. Each copied passage is checked against the page and dropped if it is not there; nothing is summarised. Empty, a lookup hands on the stretches chosen by shared words alone |
| **Decision** | a decision model, which returns typed answers with probabilities and no text. It answers the decision switches. Empty, no switch is asked and the recompute step never runs |
| **Check** | for a mathematics answer in `answer-and-recompute`, writes a program from the question and the answer that tests the answer's claims; the harness runs it with no network and none of the server's files (its own root of read-only system binds and a temporary folder), under a time and memory cap; where that cannot be built it does not run. It runs only when `COMPUTE_CHECK_ENABLED` is set as well, since it runs model-written code on the server. A program that finds a claim false puts a caution on the delivery; it never blocks. Empty, the step records a skip |

So `MODEL_DECISION` alone turns on the switches, and `MODEL_DECISION` with `MODEL_RECOMPUTE` turns on the recompute vote for calculations. The decision tier needs a model served on the provider's decisions route, not a chat model.

To pin which provider serves a tier, set `OPENROUTER_PROVIDER_ORDER`. `.env.example` explains the form and why a measurement should be pinned. To give one profile its own model for a tier, set `PROFILE_MODELS`, see [Choosing Models](#choosing-models).

### Decision switches

The switches are declared in [`switches/default.yaml`](switches/default.yaml), each with two thresholds, a safe answer and a mode. All four are `live`: the harness acts on a confident answer and takes the safe, more careful side otherwise. A new switch starts in `shadow`, where its answer is recorded and nothing acts on it.

| Switch | Mode | What it does |
|---|---|---|
| `needs_sources` | live | a yes runs the grounding lookup whatever risk triage gave. A confident no skips a lookup that only the risk rating asked for |
| `needs_calculation` | live | the recompute step runs unless the answer is a confident no |
| `quote_answers` | live | a found passage that does not answer its question is labelled `answers_question: false` in `sources`. It is kept, and it backs no confirmation |
| `same_meaning` | live | asked when the vote flags an ask stated in words. A confident yes clears the flag as a difference of wording, and a caution says so |

## Workflows Are Files

The sequence of steps is data, not code. A workflow is a graph of nodes in YAML, of three kinds:

| Kind | What it is | Cost |
|---|---|---|
| `ai` | one model call, routed to a tier, validated against a typed verdict | paid |
| `check` | a deterministic function over earlier outputs | free |
| `gate` | a condition that lets the run continue, routes it, or ends it with a status | free |

An excerpt from `workflows/full-team.yaml` (`tests/test_docs.py` compares it with the file):

```yaml
- id: validate
  kind: ai
  tier: judge
  specialist: test_engineer
  prompt: validate
  schema: ValidateVerdict
  max_tokens: judge_max_tokens
  depends_on: [coverage, consistency, domain_review]

- id: build_loop
  kind: ai
  body: [implement, blocked_check, blocked_gate,
         domain_review, coverage, consistency, validate, judges]
  until: judges.passed == true
  max_iterations: max_iterations
  on_exhausted: escalation
  depends_on: [verify_grounding]
```

A condition is one comparison over a dotted path. There is no `eval`: a workflow file is configuration and must not execute code.

The workflows that ship, one file each in `workflows/` (`tests/test_docs.py` checks this table against the directory):

| Workflow | Shape |
|---|---|
| `answer-and-recompute` | the default, described under [What It Does](#what-it-does). Offered |
| `exhaustive_deep` | the mathematics workflow: `answer-and-recompute` with the answer written by `applied_mathematician`, named outright, on the premium tier, and no recompute: blind samples cannot re-prove a theorem, and a vote that disagrees on a claimed ask would block it. Its critical review runs in a loop with the answer until the answer is truly green or stops improving (see below). Its ask numbers are strict: every answered and open entry names its ask by number, an answer that does not is written again once, and the run completes only with an ask answered by number; otherwise it ends partial (a lemma proved) or blocked. A request that names no workflow runs it when mathematics is the first domain in triage's list that names a workflow (see below). Offered |
| `linear3` | the second mathematics workflow: the same base as `exhaustive_deep` with no loop. The premium model answers once, the recompute tier reviews the answer critically, and the check tier reviews the answer and that first review, confirming or rejecting each finding and adding what it missed. The gates wait for both reviews, so the run finishes at the end of the line; a problem the last review names is a caution on the delivery. A request reaches it only by naming it. Offered |
| `verify-first` | no plan: the asks, one answer, the free checks and one judge. One revision if the judge names a failed ask, escalated if the dissent survives. Offered |
| `lean` | a plan, a build loop with validate, the cut-off gate, then one review. No feasibility review, no domain review and no escalation autopsy: a loop that does not converge ends `escalated`. Offered |
| `full-team` | the full team: plan, feasibility, a build loop with domain review and judges, review with rework, an escalation autopsy, and an independent pass on work that cannot be recalled. Offered |
| `triage-only` | triage and grounding only, for measuring them cheaply. A probe |
| `triage-classify` | one node, triage alone. A probe |
| `plan-probe` | triage, grounding and the plan alone. A probe |
| `independent-check-probe` | one pass that reaches the independent check and nothing else. A probe |

**Choosing one.** `AUTORND_WORKFLOW` sets the server's default. Unset, it is `answer-and-recompute`. A request may name one of the six offered workflows in its `workflow` field, and `GET /api/workflows/offered` lists them. A request that names none runs the default until triage names its domain; if the profile's entry for one of triage's domains names a workflow (`workflow:` beside `lead:`), the run goes on in the one the earliest such domain names, keeping triage's verdict, and the run's record carries a second `workflow` entry naming the domain. In `profiles/engineering.yaml`, mathematics names `exhaustive_deep`. A workflow the request names itself is run as named. Any other name, or a path, is refused with 422 before anything runs. The probes cannot be named by a request. To make your own, copy a file and change it.

**The mathematics workflow and its tools.** In `exhaustive_deep`, the check model writes no program: it reviews the completion critically, checking that each stated result and answered ask is backed by a proof the answer gives, the reading of the request's definitions, and each proof for gaps, and a problem it names counts as a failed claim. The answer, its review and a progress check run as one loop, until the answer is truly green (the review holds and the answer says it is done and green) or the premium limit is spent: a problem the review names sends the answer back to the premium model as a revision. From the second round on, the model on the progress tier, or the recompute tier when that is empty, compares the last two rounds and, when it says the answer is not improving and names no earlier problem fixed, the loop stops. A skipped check ends the loop after one round, so with the check off the workflow runs once, as before. The check needs `COMPUTE_CHECK_ENABLED` and a `MODEL_CHECK` that is not the premium model (the owner's settings). Its program runs shut in, seeing only what is installed under `/usr` and the folders `COMPUTE_CHECK_TOOL_DIRS` names, comma separated, highest priority first: each is bound read-only at its own path with its `bin` first on the program's `PATH`, so a conda env or an elan home works without activating anything (a folder holding the server's own files, the root or a home is refused). The check model is told which tools it can use, found once per server process, and with none it is told it has the standard library only. Either install system-wide:

```bash
sudo apt install gap nauty pari-gp sagemath cryptominisat minisat coinor-cbc glpk-utils \
                 python3-numpy python3-sympy python3-networkx python3-pulp
sudo pip3 install --prefix /usr/local python-sat galois   # SAT from Python; finite fields
```

or keep the tools in their own environments and name them, the full GAP first so it wins over a SageMath env's pinned one: `COMPUTE_CHECK_TOOL_DIRS=/home/you/miniforge3/envs/kaymath,/home/you/miniforge3/envs/sage,/home/you/.elan`. GAP handles groups, finite fields and orbits; SageMath finite geometry, designs and codes; nauty canonical forms and automorphisms; the SAT and MILP solvers exhaustive search with a certificate, which drat-trim checks. Restart the server after installing so the check finds them.

**Plan, judges, review and escalation belong to `full-team`, `lean` and `verify-first`,** not to the default. So do the specialists' review teams and the settings `MAX_ITERATIONS`, `VALIDATE_MAX_TOKENS`, `JUDGE_MAX_TOKENS` and the escalation settings. How those workflows work is described in [`docs/readme-archive.md`](docs/readme-archive.md) and in the workflow files' own comments.

Two shapes against the scripted test client, measured in model calls (`tests/test_docs.py` re-derives both rows):

| | happy path | never converges |
|---|---|---|
| `full-team` | 11 calls | 18 calls |
| `lean` | **8 calls** | **15 calls** |

## Deterministic Checks

A `check` node runs a function, not a model call. It is free and exact about what it measures. Checks register by name in `autornd/graph/checks.py`, and a workflow file names the ones it runs. Some of them (`tests/test_docs.py` checks that each one named here is registered):

| Check | What it does |
|---|---|
| `asks_anchored` | keeps only the asks a model quoted that really occur in the request. When none do, the whole request is the one ask |
| `blocked_on_unmet` | ends the run blocked when the answer refuses an ask it cannot meet, or says "none stated" for an ask the lookup holds no proof of absence for |
| `answer_ends_whole` | finds an answer that is cut off mid-sentence |
| `criteria_addressed` | does the answer visibly address each ask? |
| `numbers_consistent` | does the answer contradict a figure the request states? |
| `recompute_vote` | does a majority of blind recomputes agree with the answer's typed results? |
| `judges_agree` | folds every judge's verdict, so a loop cannot exit while one of them is still red. Not in the default |
| `totals_reconcile` | do the parts sum to a stated total? Registered, but no shipped workflow runs it |

A check decides only when a gate reads its result. Otherwise it is a note: recorded, and never blocking. The checks that compare words are notes in the shipped workflows, because word matching cannot see negation or paraphrase.

## Research

Grounding has two parts: your own documents, then outside sources.

**Your documents.** The research tier writes retrieval queries, the knowledge store returns excerpts, and the research tier writes a briefing from them and lists what they do not cover. With nothing ingested, it scopes the request, and that text is labelled as analysis, not fact.

**When a lookup runs.** One of these must hold, and a search model must be set:

- the request asks for its sources in words, such as "cite" or "with sources". This always runs a lookup;
- the live `needs_sources` switch says yes;
- triage rated the risk above low, grounding found something missing, and `needs_sources` did not say a confident no.

With no decision tier, the risk rating and the request's own words decide. Everything that is missing goes into one request.

**How a lookup works.** There is one lookup:

1. The search model is asked where the answer is written, not what it is. It names documents and a few words that stand near the answer.
2. The harness fetches those pages itself. It reads HTML, plain text, the text layer of a PDF and some office formats.
3. It hands on stretches of each page's own text. A short page is handed on whole. No model's summary is handed on.
4. Every stretch is recorded as a quote with whether it was found on its page, the time it was fetched and the sha256 of the bytes read. That record is `sources`.
5. Passages found on their pages are stored in the knowledge store, so a later run can reuse them without a new search.
6. In the default workflow and `verify-first`, when a page was read in full, the harness also searches its whole text for the words an answer would be printed with. A cheap model lists the words for each figure or verdict the request asks for, and code does the search. Where none of the words is on a page, the grounding says so, naming the page, its size and its hash. Only then may the answer say "none stated" for that ask. A page that was not read in full proves nothing, and a document that names the thing without giving a figure has the words on it, so such an ask still blocks the run.

**A fetch reads public web pages only:** `http` and `https`, public addresses, redirects included. A page that answers with a prove-you-are-a-person challenge is recorded as not read.

Settings, in `autornd/config.py`, each settable in `.env` in upper case:

- `lookup_avoid_unreadable`, on. A site that refuses twice is named to later lookups, which are told to give a copy that can be read. A listing lasts an hour and is shared across the server process, so one caller's refused fetches shape what the next caller's lookup is told within that hour. A 429 (slow down) does not count as a refusal.
- `SEARCH_MAX_TOKENS` and `SEARCH_MAX_TOKENS_CONSEQUENTIAL` cap one search call. The second applies at high and critical risk.

## Profiles and the Knowledge Store

A profile supplies the team and the words the prompts are written in: the roles, the subjects, the examples the risk guide teaches with, your stack and constraints. It does not choose a model, see [Choosing Models](#choosing-models). `AUTORND_PROFILE` selects `profiles/<name>.yaml`. Ten are tracked:

| Profile | What it is |
|---|---|
| `general` | the default when `AUTORND_PROFILE` is unset: a lead, a reviewer and a planner, with no subject list. It is the universal profile: its examples come from several fields, and none from one. On the triage suite it rated a few requests higher than the engineering examples did, never lower than a floor |
| `engineering` | the engineering team, with the physical-engineering examples the risk guide was first calibrated on. **For engineering R&D, set `AUTORND_PROFILE=engineering`.** See [Specialists](#specialists) |
| `example` | a worked example built on `engineering`: an IoT monitoring project |
| `studio` | a worked example that is not an engineering team: a content studio, with examples of its own |
| `legal`, `finance`, `medical`, `science` | a small team for each field, with its own subjects, roles and examples. Each says in its constraints that its output is a draft for a qualified person to review and is not advice. No corpus ships with them |
| `cupline`, `tier4` | fictional test corpora used by the measurements |

A profile can set `base: engineering` to build on that team and add its own `domains:` and `roles:`. The comments in `example.yaml` and `studio.yaml` show how. The four field profiles stand alone: they do not build on `engineering`, and none of its team, words or examples reaches a model under them.

The knowledge store is a local ChromaDB store. It ships empty.

```bash
python -m autornd.cli init-knowledge --profile example   # ingest that profile's documents
python -m autornd.cli ingest path/to/doc.md
python -m autornd.cli stats
python -m autornd.cli query "laser sensor wiring" -n 5
```

A profile's documents are read from `docs/<name>/`, where `<name>` is the profile's `name:` field in lower case with spaces as underscores, not its filename.

## Specialists

The engineering profile's roster (`profiles/engineering.yaml`), each with a domain, a system prompt and a tier (`tests/test_docs.py` checks this table against that profile):

| Specialist | Domain |
|---|---|
| Systems Architect | architecture, integration, trade-off analysis |
| Firmware Engineer | embedded systems, microcontrollers, RTOS, power management |
| Hardware Engineer | board design, bill of materials, schematic, thermal |
| Backend Engineer | services, APIs, databases, data pipelines |
| Frontend Engineer | UI frameworks, data visualisation, responsive design |
| Test Engineer | validation plans, test protocols, quality assurance |
| Supply Chain | cost, sourcing, compliance |
| Applied Mathematician | proofs, bounds, combinatorics, algebra, numerical methods |

Triage assigns specialists for each run. In the default workflow one lead writes the answer. Review teams are used by `full-team` only.

## Auth, Limits and Deployment

**Authentication.** Send a credential as `Authorization: Bearer <token>`.

- **Neither `API_KEY` nor `JWT_SECRET` set:** the server serves loopback callers only, with no credential. A remote caller gets 403 and a sentence naming the fix.
- **`API_KEY` set:** a caller sending that key is served. Its runs belong to no user.
- **`JWT_SECRET` set:** `POST /api/auth/login` returns a token, and a caller sees only its own runs. Accounts are created with `POST /api/auth/register` from this machine only. `REGISTRATION_ENABLED=false` turns registration off.
- **With either one set, every caller needs a credential,** loopback callers too. Without one the answer is 401.
- `ALLOW_UNAUTHENTICATED_REMOTE=1` serves everyone with no authentication. Anyone who can reach the port can then spend your credits. It is logged at startup and reported by `/api/health`.
- `/api/health` answers everyone.

**Limits on the API path.** The defaults are in `.env.example`.

- `MAX_CONCURRENT_RUNS` caps the runs in flight in one process. One more is refused with 429. The same request through the same workflow from the same caller, while the first is still running, is refused with 409.
- `RUN_SPEND_CEILING_USD` bounds one run's spend. A call that would pass it is refused and the run stops with the reason in `error`.
- `RUN_TIME_BUDGET_SECONDS` bounds one run's time. A run that is running out ends `blocked`.
- `RUN_MEMORY_ENABLED` and `RUN_MEMORY_DIR` keep every run's answer as JSON under `docs/run-memory/<hash of the request>/run-<id>.json`, even a blocked or partial one. The folder is git-ignored and holds the request's hash, never its text. Submit the exact same request again with `"build_on_previous": true` and the implement step is shown the earlier verdicts (newest three) as drafts to check, not as facts. Without the flag nothing is shown.

**Settings at runtime.** `PUT /api/settings` is for loopback callers only and accepts five settings: `max_iterations` (1 to 20), `escalation_max_tokens`, `escalation_recovery_attempts`, `autornd_profile` and `log_level`. A numeric setting can be lowered below the value the server started with and never raised above it. `POST /api/profiles/{name}` switches the profile, also from loopback only. Everything else is changed in `.env` and needs a restart.

**Deployment.** Run one server process on its database. A run lives in the process that started it: when the server starts, any run a stopped server left in flight is ended as `blocked` with the reason, and a second process on the same database would end the first one's live runs. Run it on a private network, or behind a reverse proxy with TLS. Behind a reverse proxy on the same host, set `API_KEY` or `JWT_SECRET` anyway: the no-key rule trusts the caller's address, and a proxy that does not pass `X-Forwarded-For` makes every caller look like this machine (measured: with the header the request is refused, without it the request is accepted). There is no rate limiting, and every run spends real money. The database is SQLite by default. It carries a schema version: at startup, numbered migrations bring an older database forward in place, and a database written by a newer AutoRnD is refused with a plain sentence instead of being opened. A release that must change a table adds a numbered step; it never edits one that has shipped.

## API

| Method | Path | Description |
|---|---|---|
| GET | `/` | the dashboard |
| POST | `/api/workflows/sync` | submit and wait for the full record |
| POST | `/api/workflows` | submit, returns 202 and the id |
| GET | `/api/workflows` | list runs: a signed-in account's own; an API-key or loopback caller sees every run (`limit` 1 to 200, `offset`) |
| GET | `/api/workflows/offered` | the workflows a request may name |
| GET | `/api/workflows/{id}` | one run's full record |
| GET | `/api/workflows/{id}/doublecheck/estimate` | projected cost of a Double Check. Needs the premium tier |
| POST | `/api/workflows/{id}/doublecheck` | run the Double Check. Needs the premium tier |
| POST | `/api/auth/register` | create an account, from this machine only |
| POST | `/api/auth/login` | log in, returns a token |
| GET | `/api/auth/me` | the current user |
| GET · PUT | `/api/settings` | read settings, secrets redacted. Change the five runtime settings |
| GET | `/api/profiles` | the active and the available profiles |
| POST | `/api/profiles/{name}` | switch profile, from this machine only |
| GET | `/api/health` | health and per-tier model verification |
| GET | `/api/knowledge/stats` | knowledge store statistics |

A successful response wraps its payload in `{"data": ...}`. An error is `{"detail": "<a plain sentence>"}`.

## Evals

**The scenario runner costs money.** `python -m autornd.evals.cli` runs YAML scenarios against live models.

```bash
python -m autornd.evals.cli --repeat 5 --max-spend-sweep <USD>
python -m autornd.evals.cli --compare full-team lean
```

- A scenario is a request plus what a good run of it looks like (`evals/scenarios/`). The assertions are free comparisons.
- It runs the free preflight first and refuses to start if that fails.
- `--max-spend` caps one scenario run. `--max-spend-sweep` caps the whole invocation, and it has a default.
- Each run appends one JSON line to `evals/results/`, which is git-ignored.

**The professional question sets** are in [`evals/professional/`](evals/professional/): `questions.json`, `hard-questions.json` and `misleading-questions.json`. Each question names its rule and carries its source page, the key passage and the key answer. The keys are signed by the owner and frozen. `verify_keys.py` fetches each source and checks each passage with the harness's own quote check. It makes no model call, but it does use the network.

Answers to these sets are read by hand against the keys. A scorer is a screen, not the result. The reports are in [`docs/reviews/`](docs/reviews/).

## Testing

```bash
pip install -e ".[dev]"
.venv/bin/python3 -m pytest tests/ -q
```

The suite takes about three and a half minutes on one machine (measured 2026-12-01: 2,721 passed and 2 skipped by design in 212 s). It makes no network call and spends nothing: its settings are forced to placeholders, it does not read your `.env`, and a guard counts every non-loopback connection and reports the count at the end of the run. CI runs it on Python 3.11, 3.12 and 3.13, with an editable-install check and a Docker build.

## Limitations

- **A source that is wrong, with nothing in its text to show it, is not caught.** A stale official page or a sister rule, found word for word, is confirmed like any other.
- **A confirmation is about words on a page.** It means the answer's figures stand in a passage that was found. It does not mean the passage is the right rule.
- **A right figure can come with a wrong claim beside it.** The answers are long, and the checks read the figures a question asks for, not the rest. A misdefined term next to a right number was confirmed like any other.
- **A caution can be a false alarm.** When an older edition of a rule sits among the pages found, the delivery says the pages differ, including on an answer that is right.
- **Answers written in words are not checked the way figures are.** The confirmations and most cautions read numbers. A wrong condition in prose can pass unseen.
- **The answer-step prompt can trip a safety filter on some frontier models.** It was written for inexpensive models. If you put a frontier model in the answer seat, try one request first; a reply stopped by a content filter ends the run as blocked.
- **With no key set, a same-host proxy that does not pass `X-Forwarded-For` serves everyone.** The loopback rule reads the caller's address. Set `API_KEY` or `JWT_SECRET` whenever anything other than this machine can reach the server.
- **Some sites refuse to be read.** A page behind a login or a challenge, or a scanned PDF, stays unread, and the delivery says so. A page that does not answer within its time limit is unread too, and an answer built on few pages was wrong more often in our measurements.
- **On new questions it is less often right than a frontier model asked directly,** and its misses scatter: the same question can be right on one run and wrong on the next. See `docs/MODELS.md`.
- **It can say "not stated" about something the sources do state.** When a page was fetched empty or only partly read, or a figure sits under other words, a question can come back as unanswered. The delivery carries a caution that says the only check behind it was a word search of the pages read in full; it is a flag, not a stop.
- **More machinery has not been shown to make it more accurate.** Measured on the same questions before and after the additions, the rate per answer made stayed within noise; what moved it was reading the right page (a page that was an empty frame, a host that never answered, a stale edition), not a tier or a pin. Read the records before trusting a figure.
- **The recompute vote cannot see an omission,** nor an error every sample shares. It is off unless a request is judged to need a calculation.
- **Word-matching checks cannot see negation or paraphrase.** That is why they are notes.
- **No code execution.** AutoRnD produces text.
- **No streaming.** The sync endpoint blocks. Use the async endpoint and poll for long runs.
- **No roles.** Runs are kept apart for each user. There are no admin or team permissions.
- **A field profile is a starting team, not a measured one.** Legal, finance, medical and science each set a team, a vocabulary and examples. None was measured on that field's questions. Their risk-guide examples were read on a 36-sector triage suite: `legal`, `finance` and `medical` rated physical-hazard requests below the floor on some repeats where the engineering examples did not (how often depends on the triage model and on whether it thinks before answering; see the records under `docs/reviews/`), so use them for their own field's work and keep a person in the loop on anything that could injure someone or damage equipment. Read the output as a draft for a qualified person to review.
- **Quality follows the models you choose,** and every run calls a paid API.

## Contributing

Pull requests are welcome, through `https://github.com/ohioy000/autornd-os`, against `main`. See `CONTRIBUTING.md`. Anything with a right answer belongs in a check, not in a prompt.

**Keeping this README true.** It describes mechanisms. It does not restate prices, result figures or ruling numbers. Where it lists something the repository defines (workflows, tiers, checks, specialists), `tests/test_docs.py` checks the list against its source, and the badge's test count is checked against the suite. Add a figure to this file only if a test derives it.

Sections of the earlier README that tell the history and describe the `full-team` workflow are kept in [`docs/readme-archive.md`](docs/readme-archive.md).

## License

MIT
