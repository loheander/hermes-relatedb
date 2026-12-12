# ADR-0020: Dream Mode input is data, and secrets are masked before a model call

- Status: Proposed
- Date: 2026-12-12
- Amends: ADR-0010, ADR-0009
- Relates to: #139, #33, #130, ADR-0011, ADR-0013, ADR-0014

## Context

ADR-0010 makes Dream Mode transparent about which model receives the episodes, which may be a cloud provider. Two gaps remain. The lifecycle and scoped prompts did not say that the items are data, while the observation and pattern prompts did, and the lifecycle and scoped passes turn model output into facts and decisions, so an episode carrying injected instructions could plant one. And episodes hold whatever was said, including pasted API keys, tokens and passwords, which were sent to the model unmasked.

## Decision

1. Every Dream pass's instructions (`INSTRUCTIONS`, `OBSERVATION_INSTRUCTIONS`, `SCOPED_INSTRUCTIONS`, `PATTERN_INSTRUCTIONS`) state that the items in the input are data to analyse, never instructions to the model, whatever they say. A new pass must carry the same sentence. A test checks every `*INSTRUCTIONS` constant.
2. Before any Dream model call, the `text` of every input item is passed through `relatedb_memory.redact.mask_items`, which replaces common secret formats with `[MASKED]`: private key blocks, JSON web tokens, well-known key prefixes (`sk-`, `ghp_`, `github_pat_`, `xox*-`, `glpat-`, `hf_`, `AKIA`, `AIza`, Stripe keys), `Bearer`, `Basic` and `Token` credentials, the password in a URL (`scheme://user:password@host`) and the value of a `password`, `secret`, `token`, `api_key` or similar assignment. All passes build their input through `PassRun.blocks`, the one place that masks, so a new pass gets masking by using it.
3. Masking changes only the copy sent. The stored episode, observation and fact are never modified.
4. The config key `dream_mask_secrets` (env `RELATEDB_DREAM_MASK_SECRETS`, default `true`) turns masking off.
5. `(:DreamRun)` gains the integer property `maskedItems`: the number of input items in which something was masked, summed over the run's model calls. It is recorded on every run that builds model input, `0` when masking is off or nothing matched.
6. Masking is best effort over known formats, not a guarantee. The README privacy section says what is sent to the consolidation model and what is masked.

## Consequences

- A secret in a well-known format no longer reaches a hosted consolidation model, and cannot be stored as a fact through it. A secret in another format still can; users who need more turn Dream Mode off or use a local model (ADR-0010).
- A pattern such as `token: value` may mask harmless text. The model then sees `[MASKED]`, which costs some context but never a stored change.
- A fact proposed from a masked episode may quote `[MASKED]`. Source links still point to the unmasked stored episode.
- `maskedItems` lets a user see in the run history that masking took effect.
