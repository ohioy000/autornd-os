# The provider order set to US providers (2026-12-02)

**On the owner's word of 2026-12-02: "set the env with solid US providers you can verify."** A change to `.env` (G-3), recorded
here because `.env` is not tracked. Free: the public endpoints listing and `python -m autornd.preflight`; no completion call.

## What was there

`OPENROUTER_PROVIDER_ORDER` named one provider a seat, several outside the US (the triage seat on the model maker's own servers,
research on a provider whose base is not stated). With `OPENROUTER_PROVIDER_FALLBACKS=0`, a seat whose one provider failed had
nowhere to go: that is how 16 of 126 answers went undelivered on 2026-11-24.

## What is set now

Only providers headquartered in the US, chosen from the models' public endpoints listing on 2026-12-02 (each up 97 to 100 percent
over the last day there). Two or three a seat where the listing has them; fallbacks stay off, so the router fails over within the
list and never leaves it.

| Seat | Providers, in order | Model |
|---|---|---|
| triage | DeepInfra (fp4), Fireworks | tencent/hy4-flash |
| engineering (the answer) | DeepInfra (fp8), Fireworks (US), Together | deepseek/deepseek-v4.1-flash-1017 |
| architecture, independent | DeepInfra (fp8) | xiaomi/mimo-v2.6-pro |
| escalation | Google Vertex, Google AI Studio | google/gemini-4-argon |
| research | Together (US), Amazon Bedrock (us-east-1), BaseTen (fp4, US) | z-ai/glm-5.3 |
| search, decision | Perplexity | perplexity/sonar, perplexity/pplx-decider-v1.2 |
| ranker | Fireworks | qwen/qwen3-reranker-8b |
| judge | DeepInfra (fp8), Parasail (fp8) | qwen/qwen3-235b-a22b-2507 |
| recompute | Anthropic, Amazon Bedrock | anthropic/claude-haiku-5.5 |

**Verified:** preflight reads 54 ok, 0 failing: every provider serves its seat's model and accepts the parameters the harness sends.
The first draft put BaseTen third on the answer seat; preflight failed it (it does not list `response_format` for that model) and
it was replaced by Together. The old `.env` is kept beside it, git-ignored, as `.env.bak-20261202`.

## What to know

- **Two seats have only one US provider:** architecture and independent (DeepInfra is the only US host of that model), and the
  ranker (Fireworks). Search and decision are served only by their maker.
- **The reader** (`MODEL_READER`, set in `.env`) is served only by Nebius, which is not a US company. It is left unpinned. Its
  on/off test of 2026-11-21 showed no benefit; removing it from `.env` is the owner's call.
- **Triage moved from fp8 to fp4 serving,** and research and the answer seat may now be served by providers not used in the
  measured runs. The accuracy figures were measured on the old serving; the next paid run measures this one.
- **Preflight's "pin" line names only the last provider of a seat.** The parameter lines check every one. The serving of each was
  also read from the endpoints listing by hand. Logged as a finding for the final audit.
