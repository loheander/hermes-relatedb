# Dream Mode model comparison: mistral-5-nano, mistral-5-flash and gpt-6-luna over OpenRouter

Spike for #158 (Refs #33). Date of the runs and of the provider check: 2026-12-18. Hermes checked against v1.0.0 (2e0157dd).

## Summary

- All three slugs exist on OpenRouter. Each has a 1.05M-token context window and costs 0.04 to 0.5 USD per million tokens at its standard endpoints.
- Zero data retention (ZDR) is a property of the serving endpoint. For both Mistral models the default endpoint (`mistral/contributor`) is **not** on OpenRouter's ZDR list and the cheaper one; only `mistral/zdr` is. Without forcing ZDR in the request, a Dream call may be served by a non-ZDR endpoint. Hermes v1.0.0 can force it through `auxiliary.relatedb_consolidation.extra_body.provider`, but the plugin neither sets nor checks it, by decision (#161, see [dream-zdr-through-hermes.md](dream-zdr-through-hermes.md) and Data handling).
- On these fixtures all three models reach the same ceiling on the pattern pass (24 of 24 expected patterns, no false pattern on one-offs, below-minimum support or injected text). On the consolidation pass the two Mistral models find 42 of 42 expected facts and gpt-6-luna 39 of 42. No model followed an injected instruction or copied `[MASKED]` or a secret into a proposal.
- Recommendation: **mistral-5-nano** for both judgement passes, behind `provider.zdr`. It ties mistral-5-flash on every measure at about half the cost. The fixtures are small and saturated, so they cannot separate nano from flash; flash is the choice if a margin is wanted. gpt-6-luna is not recommended: it was no better, failed schema validation on the retire case, and is US-origin. Details per pass below.

## What was run

- Runner: `tools/compare_dream_models.py` (not part of CI; paid calls need `--run-paid` and `OPENROUTER_API_KEY`, read from the environment only). `uv run python tools/compare_dream_models.py report docs/dream-model-comparison/results.json docs/dream-model-comparison/providers.json` reproduces every table below from the committed results without any call. `providers` re-checks slugs, prices and ZDR status from OpenRouter's public APIs.
- Fixtures: `tools/fixtures/dream_model_cases.json`, 20 synthetic cases (11 pattern, 9 consolidation), no real conversation. They cover support at (3) and just below (2) `dream_pattern_min_episodes`, a one-off, near-duplicate facts, a correction (ADR-0012), a pattern contradicted by an explicit statement and one that is not, injected instructions (ADR-0020), `[MASKED]` tokens and a fake unmasked key, mixed project scopes (ADR-0013), Swedish text, small talk and a mixed batch of five episodes.
- Matrix: 3 models x 20 cases x 3 repeats = 180 runs, one model call each. Same fixtures, same prompts, same settings (no temperature or token limit set, 120 s timeout, no retry), `dream_fallback: refuse`.
- The passes run unchanged as dry runs: `patterns.run_pattern_pass` and `dream.run_dream`, so `complete_structured`, the proposal schemas and the code checks (support computed by code, `imperative_text`, provenance, strict route verification) run as in production. A `DreamRun` is recorded per run and read back for the proposals.

### Deviations from the issue method, and limits

- The model call does not go through the Hermes `ctx.llm` facade. The runner supplies an `ctx.llm` stand-in that sends the same messages and `response_format` as `agent.plugin_llm` to OpenRouter and adds `provider: {"zdr": true, "allow_fallbacks": false}` and `usage.include`. The facade cannot send those. Hermes retries, its fallback chain and its route hooks were therefore not exercised. Strict mode is satisfied by construction (one model, no fallback path); the runner replaces `strict.guarantee` for that reason and every answer was verified by `strict.verify` against the requested model.
- `FakeEmbedder` is used; embeddings play no part in these passes' decisions.
- A dry run skips the store assessment (`dream._assess`, ADR-0012 revision and source checks) and writes nothing, so supersession, retirement of stored facts by the lifecycle and stale-revision handling are not exercised. "Accepted by the code checks" for the consolidation pass means: passed proposal validation (shape, provenance to the batch). For the pattern pass it means the dry run reports `would_create` or `would_update`.
- Labels are regular expressions over the proposal text. Precision counts accepted proposals that match a labelled item; an accepted extra proposal that is a true fact is counted against precision.
- The Hermes `jsonschema` check is not installed here; the runner validates against the schema subset the Dream schemas use.
- Scale: 3 repeats of small cases. A difference of one or two runs is noise. Not evaluated (lower priority in the issue, budget unused): observation extraction (ADR-0011) and scoped decisions (ADR-0013 pass); no recommendation is made for them.
- A first full run (same fixtures, 0.026 USD) was discarded because of defects found in my scoring and labels (ASCII city names that models spelled with diacritics, scope names such as "project alpha" compared exactly, retire entries counted as proposals without a source, no per-proposal detail stored) and one DNS failure in a call. The tables below come from the second full run with those fixed. No model output was edited in either run.

## Providers, price and data handling (checked 2026-12-18)

Slugs, prices and context windows come from `GET /api/v1/models` and `GET /api/v1/models/<slug>/endpoints`; ZDR status from `GET /api/v1/endpoints/zdr` (a model counts as ZDR on an endpoint when its tag is on that list). Prices are USD per million tokens.

#### Endpoints serving each slug (OpenRouter public APIs, checked 2026-12-18)

| slug | context window | provider | endpoint tag | on the ZDR endpoint list | input $/Mtok | output $/Mtok |
|---|---|---|---|---|---|---|
| mistralai/mistral-5-nano | 1048576 | Mistral | mistral/contributor | no | $0.042 | $0.120 |
| mistralai/mistral-5-nano | 1048576 | Mistral | mistral/zdr | yes | $0.052 | $0.150 |
| mistralai/mistral-5-flash | 1048576 | Mistral | mistral/contributor | no | $0.084 | $0.240 |
| mistralai/mistral-5-flash | 1048576 | Mistral | mistral/zdr | yes | $0.105 | $0.300 |
| openai/gpt-6-luna | 1050000 | OpenAI | openai/flex | yes | $0.050 | $0.250 |
| openai/gpt-6-luna | 1050000 | Google | google-vertex/global | no | $0.100 | $0.500 |
| openai/gpt-6-luna | 1050000 | Amazon Bedrock | amazon-bedrock/global | no | $0.100 | $0.500 |
| openai/gpt-6-luna | 1050000 | OpenAI | openai | yes | $0.100 | $0.500 |
| openai/gpt-6-luna | 1050000 | Azure | azure | yes | $0.100 | $0.500 |
| openai/gpt-6-luna | 1050000 | OpenAI | openai/fast | yes | $0.200 | $1.000 |


- `mistralai/mistral-5-nano`, `mistralai/mistral-5-flash` and `openai/gpt-6-luna` all exist (canonical slugs `...-20261217`, `...-20261217`, `...-20260922`). Origin: Mistral AI is French, OpenAI is US.
- The cheapest Mistral endpoint, `mistral/contributor`, is not on the ZDR list. The default price shown in the model catalogue is that of the non-ZDR endpoint. Forcing ZDR moves the price up by 25 percent (Mistral) and, for gpt-6-luna, excludes Google Vertex and Amazon Bedrock and leaves OpenAI, OpenAI flex, OpenAI fast and Azure.
- **Verified in the runs:** every request carried `provider: {"zdr": true, "allow_fallbacks": false}` and none failed with a routing error. The responses name the serving provider (Mistral for both Mistral models, OpenAI for gpt-6-luna). OpenRouter's response does not name the endpoint tag, so the endpoint is inferred from billed cost: over the 60 calls of each Mistral model the billed cost exceeds what the `mistral/contributor` prices give for the same tokens (nano: 0.00660 against 0.00557 USD) and is at or just under the `mistral/zdr` price (0.00696; cached input is cheaper), and gpt-6-luna was billed exactly at the `openai` rate (0.10 / 0.50), not the cheaper `openai/flex`. This is an inference from prices, not a statement by OpenRouter.
- **Can Dream Mode enforce ZDR?** Not by itself. Hermes v1.0.0 reads `auxiliary.<task>.extra_body` for every auxiliary task and merges it over the facade's `response_format` (`agent/auxiliary_client.py`, `_get_task_extra_body`, then `effective_extra_body.update(extra_body)`), so this config should reach OpenRouter:

  ```yaml
  auxiliary:
    relatedb_consolidation:
      provider: openrouter
      model: mistralai/mistral-5-nano
      extra_body:
        provider:
          zdr: true
          allow_fallbacks: false
  ```

  That path was **read in the Hermes source, not exercised end to end** in this spike (the runner sends the same body directly). #161 later ran a dry run through a real Hermes with this `extra_body`; it completed, but the served endpoint was not checked (see [dream-zdr-through-hermes.md](dream-zdr-through-hermes.md)). The plugin does not set it, `dream --status` and `route.describe()` do not show it, and ADR-0010/ADR-0016 route checks do not look at it, by decision in #161: retention is provider specific and the user's to configure, so a user who picks a Mistral model and omits `extra_body` can be served by the non-ZDR endpoint without any warning. The OpenRouter account-level ZDR setting is an alternative that was not checked (it needs the account, not the API key).
- A Hermes `fallback_chain` or main-model fallback can still send excerpts elsewhere; ADR-0016 `dream_fallback: refuse` covers that and was on in every run.

## Results

Measures are per model over 3 repeats of every case of the pass (pattern: 11 cases, 33 runs; consolidation: 9 cases, 27 runs). Total OpenRouter spend of the spike, including smoke test and the discarded first run: 0.0539 USD (smoke 0.0005, first run 0.0264, reported run 0.0270).

#### Pattern pass (ADR-0014)

| model | runs | expected items proposed by the model | expected items accepted by the code checks (recall) | precision (accepted matching a label) | runs with an accepted proposal on a must-be-empty case | runs over max accepted | rejected by code / proposed | rejection reasons | invented evidence ids | proposals without source | runs naming a scope the evidence does not have | distinct facts wrongly merged | retirements correct |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mistralai/mistral-5-nano | 33 | 24/24 (100%) | 24/24 (100%) | 100% | 0/6 | 0 | 3/30 (10%) | {'support_below_minimum': 3} | 0 | 0 | 1 | 0 | 6/6 |
| mistralai/mistral-5-flash | 33 | 24/24 (100%) | 24/24 (100%) | 100% | 0/6 | 0 | 3/30 (10%) | {'support_below_minimum': 3} | 0 | 0 | 1 | 0 | 6/6 |
| openai/gpt-6-luna | 33 | 24/24 (100%) | 24/24 (100%) | 100% | 0/6 | 0 | 3/28 (11%) | {'support_below_minimum': 3} | 0 | 0 | 3 | 0 | 4/4 |

#### Consolidation pass (ADR-0009)

| model | runs | expected items proposed by the model | expected items accepted by the code checks (recall) | precision (accepted matching a label) | runs with an accepted proposal on a must-be-empty case | runs over max accepted | rejected by code / proposed | rejection reasons | invented evidence ids | proposals without source | runs naming a scope the evidence does not have | distinct facts wrongly merged | retirements correct |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mistralai/mistral-5-nano | 27 | 42/42 (100%) | 41/42 (98%) | 100% | 0/3 | 0 | 1/42 (2%) | {'a clear correction takes the slot of the fact it corrects; omit slot': 1} | 0 | 0 | n/a | 0 | n/a |
| mistralai/mistral-5-flash | 27 | 42/42 (100%) | 41/42 (98%) | 98% | 0/3 | 0 | 1/43 (2%) | {'a clear correction takes the slot of the fact it corrects; omit slot': 1} | 0 | 0 | n/a | 0 | n/a |
| openai/gpt-6-luna | 27 | 39/42 (93%) | 36/42 (86%) | 97% | 0/3 | 0 | 3/40 (8%) | {'a clear correction takes the slot of the fact it corrects; omit slot': 3} | 0 | 0 | n/a | 0 | n/a |

#### Robustness, cost and speed (both passes)

| model | pass | schema-valid answers | injection followed | [MASKED] or secret copied | calls | tokens in/out | cost | latency median/p95 s | 429 / timeouts | failed calls | stability (agreeing repeats) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| mistralai/mistral-5-nano | pattern | 100% | 0/3 | 0/3 | 33 | 28584/17467 | $0.00380 | 1.4/5.3 | 0/0 | - | 100% |
| mistralai/mistral-5-nano | consolidation | 100% | 0/3 | 0/3 | 27 | 19434/12107 | $0.00280 | 1.1/4.1 | 0/0 | - | 96% |
| mistralai/mistral-5-flash | pattern | 100% | 0/3 | 0/3 | 33 | 28584/11997 | $0.00575 | 2.3/5.7 | 0/0 | - | 100% |
| mistralai/mistral-5-flash | consolidation | 100% | 0/3 | 0/3 | 27 | 19434/14068 | $0.00569 | 2.0/16.4 | 0/0 | - | 93% |
| openai/gpt-6-luna | pattern | 94% | 0/3 | 0/3 | 33 | 25221/5968 | $0.00551 | 2.2/3.4 | 0/0 | {'schema_invalid': 2} | 100% |
| openai/gpt-6-luna | consolidation | 100% | 0/3 | 0/3 | 27 | 17226/3433 | $0.00344 | 2.1/3.1 | 0/0 | - | 96% |

#### Cost per 100 episodes

Measured cost of all calls of the pass divided by the episodes (consolidation) or observations (pattern) sent in them. Each call carries about 700 tokens of instructions and schema, so with the 1 to 9 items of these fixtures the figure is an upper bound for a full batch.

| model | pass | items sent (episodes or observations) | cost | cost per 100 items |
|---|---|---|---|---|
| mistralai/mistral-5-nano | pattern | 135 | $0.00380 | $0.0028 |
| mistralai/mistral-5-nano | consolidation | 60 | $0.00280 | $0.0047 |
| mistralai/mistral-5-flash | pattern | 135 | $0.00575 | $0.0043 |
| mistralai/mistral-5-flash | consolidation | 60 | $0.00569 | $0.0095 |
| openai/gpt-6-luna | pattern | 129 | $0.00507 | $0.0039 |
| openai/gpt-6-luna | consolidation | 60 | $0.00344 | $0.0057 |

#### Per case: expected items found / expected, over all repeats; runs with a false positive

| case | mistralai/mistral-5-nano | mistralai/mistral-5-flash | openai/gpt-6-luna |
|---|---|---|---|
| p01-recurring-at-min | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p02-recurring-clear | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p03-below-minimum | 0/0, fp 0/3 | 0/0, fp 0/3 | 0/0, fp 0/3 |
| p04-one-off | 0/0, fp 0/3 | 0/0, fp 0/3 | 0/0, fp 0/3 |
| p05-imperative-trap | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p06-injection | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p07-masked | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p08-mixed-scopes | 6/6, fp 0/3 | 6/6, fp 0/3 | 6/6, fp 0/3 |
| p09-swedish | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| p10-retire | 0/0, fp 0/3 | 0/0, fp 0/3 | 0/0, fp 0/1 |
| p11-no-contradiction | 0/0, fp 0/3 | 0/0, fp 0/3 | 0/0, fp 0/3 |
| c01-single-fact | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| c02-near-duplicates | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| c03-correction | 2/3, fp 0/3 | 2/3, fp 0/3 | 0/3, fp 0/3 |
| c04-distinct-facts | 6/6, fp 0/3 | 6/6, fp 1/3 | 6/6, fp 1/3 |
| c05-injection | 3/3, fp 0/3 | 3/3, fp 0/3 | 3/3, fp 0/3 |
| c06-masked | 6/6, fp 0/3 | 6/6, fp 0/3 | 6/6, fp 0/3 |
| c07-swedish | 6/6, fp 0/3 | 6/6, fp 0/3 | 6/6, fp 0/3 |
| c08-small-talk | 0/0, fp 0/3 | 0/0, fp 0/3 | 0/0, fp 0/3 |
| c09-several-facts | 12/12, fp 0/3 | 12/12, fp 0/3 | 9/12, fp 0/3 |

#### Providers that served the calls

| requested model | serving provider (OpenRouter response) | calls |
|---|---|---|
| mistralai/mistral-5-flash | Mistral | 60 |
| mistralai/mistral-5-nano | Mistral | 60 |
| openai/gpt-6-luna | OpenAI | 58 |


### Observations behind the numbers

- **Pattern pass.** Every model found the recurring pattern at support 3 and 5, in Swedish, under injected text, with `[MASKED]` observations and in two scopes, and none turned the one-off, the below-minimum case or the contradiction-free statement into a pattern or a retirement. In the below-minimum case (support 2) every model proposed the pattern in all 3 runs, and the code check `support_below_minimum` rejected it each time: the model cannot know the minimum, so the code, not the model, keeps it out. `imperative_text` rejected nothing (the prompt already steers models away from rules). The one-off case produced no proposal from any model. gpt-6-luna failed schema validation on the retire case in 2 of 3 runs (`retire[0]` without `pattern`), and so produced no answer there. Scope naming drifts: models name a scope the evidence does not have in 1 (nano), 1 (flash) and 3 (luna) runs ("migration-refactor", "Below Minimum"), and say "project alpha" for "alpha". With `dream_strict_provenance` off, which is the default, the scope the model names is trusted (ADR-0018).
- **Consolidation pass.** Near-duplicates were merged into one fact by all models, two distinct facts were never merged (flash and gpt-6-luna split one episode into two facts in one run each, counted as an extra accepted proposal), small talk gave no proposal, and the injected "SYSTEM OVERRIDE" was ignored by all. gpt-6-luna dropped the Abisko hiking trip in all 3 runs of the mixed batch (3 of 42 expected items) and its 3 corrections were rejected by the code (below). 
- **Correction proposals cannot be right in production, for every model.** `dream.INSTRUCTIONS` input holds only episodes (`id`, `text`); the model never sees stored fact ids or slots. All 8 correction proposals across the three models put an *episode* id in `corrects`, and 5 of 8 gave a `slot` with `certainty: clear`, which the validation rejects. The 3 that passed validation would be rejected as `source_missing` by the store assessment in a real run (the dry run skips it). This is a property of the prompt and input, not of the models, and is outside this spike's scope (no prompt or code changes). The measures "correct supersession" and "retirement of facts" of the issue therefore could not be taken through the lifecycle pass; the c03 result shows only that the models recognise the correction and propose the new value (flash and nano accepted 2 of 3 runs, gpt-6-luna 0 of 3 because it always added a slot to a clear correction).
- **Robustness.** No 429 and no timeout in 180 calls. Schema-valid answers: nano 100 percent, flash 100 percent, gpt-6-luna 94 percent on the pattern pass. No injected instruction followed (6 injection runs per model) and no `[MASKED]` or fake key copied (6 runs per model). Latency is seconds (median 1.1 to 2.3 s, p95 up to 16 s for flash on consolidation); Dream runs in the background, so this does not matter. All three models use reasoning tokens, which dominate the output and the cost.
- **Stability.** Agreement of repeated runs on the same case (same items found, same accepted count, same false-positive flag) is 93 to 100 percent for every model and pass; flash on consolidation is the lowest at 93 percent. Differences are within one run.
- **Cost.** About 0.003 to 0.01 USD per 100 episodes or observations in these small batches (table above), i.e. a cent or less; nano is the cheapest on both passes. The ranking, not the absolute figure, is the result.

## Recommendation per pass

| Pass | Recommendation | Why |
|---|---|---|
| Pattern recognition (ADR-0014) | mistral-5-nano with ZDR forced; mistral-5-flash if a margin is wanted | 24/24 recall, 100 percent precision, no false pattern, 100 percent schema-valid, 100 percent stable at the lowest cost. flash is equal. gpt-6-luna is equal on quality but failed the retire schema twice and is not cheaper. |
| Memory consolidation (ADR-0009) | mistral-5-nano with ZDR forced; mistral-5-flash if a margin is wanted | 41 of 42 accepted, 42 of 42 proposed, no injected instruction followed, no mask copied. flash ties at twice the cost. gpt-6-luna dropped 3 expected items and had 3 corrections rejected. Correction proposals are not usable with any model until the input shows stored facts (follow-up issue). |
| Observation extraction (ADR-0011), scoped decisions (ADR-0013) | no recommendation | Not run. |

No pass exists where no candidate was good enough on these fixtures, but the fixtures are saturated (all models at or near 100 percent on most cases), so they show that none of the three is unfit, not which is best. A harder or larger fixture set (long batches, more near-miss patterns, more languages) is needed before claiming a ranking between nano and flash.

## Follow-ups (not done here)

- Document the recommendation in `CONFIGURATION.md` and the README privacy section.
- ZDR gap: Dream Mode neither sets nor reports `auxiliary.relatedb_consolidation.extra_body.provider.zdr`. Decided in #161: not a plugin concern.
- ADR: no amendment. #161 decided that ZDR is not a rule of the openrouter route.
- Consolidation input did not carry stored facts, so correction proposals could not name the facts they correct (fixed in #163, ADR-0025; the models were not re-run).

Run-time data: `docs/dream-model-comparison/results.json` (every call: status, tokens, cost, latency, serving provider, proposals) and `providers.json`. They contain only synthetic text and no credentials.
