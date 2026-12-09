# ADR-0010: Dream Mode model routing and transparency

- Status: Proposed
- Date: 2026-11-22
- Relates to: #33 (Dream Mode), #56, #76, ADR-0009

## Context

Dream Mode sends conversation excerpts to a language model to propose consolidations. Inference goes through Hermes (`ctx.llm.complete_structured`); the plugin owns no client and no keys. The requester's constraints are an explicit Dream Mode model choice and visibility of which provider and model receives the excerpts. A cloud provider already configured in Hermes is acceptable once chosen explicitly. Local-only is an option, not a requirement.

A spike against the installed Hermes v0.23.6 (commit a6d60eda), using mock endpoints and no paid calls, established the host behaviour that this decision rests on:

- **Unset means auto means the chat model.** A slot registered without defaults is stored as `provider: auto`, and an auto slot is answered by the main chat model. A provider without a model sends the chat model's name to that provider. `custom` and `openrouter` without a base URL or credential silently use the chat model. A plugin that registers a slot and never checks it therefore reaches the chat model.
- **Fallback exists and cannot be turned off.** The per-slot `auxiliary.<key>.fallback_chain` is tried first. For an explicit slot Hermes then falls back to the main chat model, an implicit step with no opt-out in v0.23.6; for an auto slot it uses the top-level `fallback_providers`. A timeout, a 429, or a 5xx triggers it. A 400 or 401 never does. With nothing configured, a failing slot model is answered silently by the chat model.
- **The route is readable without a call only through private helpers or raw config.** `ctx.get_config` reads plugin settings only. The route is available from `_get_auxiliary_task_config` and `_resolve_task_provider_model` in `agent.auxiliary_client`, or from the raw `auxiliary` block of the Hermes config. Neither is a public API.
- **The answering model is visible only afterwards.** `result.provider` and `result.model` name the route that answered, so a fallback is visible after the excerpts were sent.
- **Retries.** Hermes retries a timeout, a 5xx, or a connection error on the same model `auxiliary.transient_retries` times (global, default 2). It does not retry a 429. `timeout` applies per attempt, not per call.

## Decision

- **Dedicated slot.** The plugin registers one auxiliary task, key `relatedb_consolidation` (config path `auxiliary.relatedb_consolidation`), through `register_auxiliary_task` at registration time. Every Dream call passes `task="relatedb_consolidation"`. The plugin never calls the chat model directly.
- **Refuse when the slot is not fully chosen.** Before any call, `dream` reads the effective `auxiliary.relatedb_consolidation` block and refuses, exits non-zero, and names the slot and how to set it, when any of these holds: the provider is `""` or `auto`; the model is `""` or `auto`; the provider is `custom` or `openrouter` and there is neither a `base_url` nor a credential source (`api_key` or `key_env`). The last case matters because Hermes would then use the chat model silently. A refusal makes zero model calls and is recorded as a `DreamRun` with outcome `refused`. It applies to the scheduled idle task, the manual command, and `--dry-run`.
- **A fallback does not stop the run, and it is shown.** The plugin does not refuse because a fallback is configured or cannot be excluded. It reads `auxiliary.relatedb_consolidation.fallback_chain` and shows it. `--status`, `--dry-run`, and the run report name the slot, its provider and model, each configured `fallback_chain` entry (provider and model), and a warning that on errors Hermes may fall back to these entries or to the main chat model, which can receive excerpts and incur cost. Resolving this reads configuration only and sends nothing.
- **A fallback is recorded when it happens.** If the slot model fails and Hermes falls back, the run completes. The `DreamRun` records the provider and model that answered (`result.provider`, `result.model`), `fellBack: true`, and the intended slot model, and the output warns that a fallback model was used. If no fallback succeeds, or the error is a 400 or 401, the run fails, is recorded with outcome `failed`, and active memory and the checkpoint stay unchanged.
- **Reading the route.** `--status` and the pre-call check read the route through a small adapter that wraps `_get_auxiliary_task_config` and `_resolve_task_provider_model`, falling back to the raw config. If resolution fails, for example after a Hermes upgrade moves the helpers, the plugin reports that it cannot resolve the route and refuses. The adapter never prints `api_key`, and it records the Hermes version it was checked against (v0.23.6, a6d60eda).
- **Visibility.** `dream --status` prints the slot key, the resolved provider and model, and the fallback chain, and sends nothing. When the slot is unset it says that no model is chosen. `dream --dry-run` and a real run print the same lines in their report. A dry run does call the model, as in ADR-0009: it records proposals and applies nothing, and its output warns that the call can incur charges.
- **Failures and refusals are audit records, not memory changes.** As in ADR-0009, every run is recorded as a `(:DreamRun)` node in the graph, including failed and refused ones. A failed run has outcome `failed` and a refused run has outcome `refused`, which extends the outcome values of ADR-0009. Both carry the error text, the provider, the model, and the time. A run that completed through a fallback carries `fellBack` and `intendedModel` in addition. `dream --status` shows the last failure from that record. Active memory, meaning facts, profile proposals, and the apply checkpoint, stays unchanged, and a dry run changes nothing in it either. The `DreamRun` is the only thing a failed, refused, or dry run adds to the graph, so tests assert the audit record and the unchanged active memory separately.
- **Timeout and retry.** Each call carries the configured timeout (`--timeout`, seconds), which Hermes applies per attempt. Hermes already retries transient errors on the same model, so the plugin adds no retries of its own by default: `--retries` defaults to 0. A call makes at most `(1 + retries) x (1 + transient_retries)` requests to the slot model, plus any fallback requests. Hermes does not retry a 429. Tests count physical requests.
- **Local and cloud are equal.** The plugin does not branch on the provider. A slot that resolves to a local model passes the same scenarios as a cloud one.
- **Excerpts only.** The batch is the oldest `--limit` unprocessed episodes. They go in `input` as mappings with `id` and `text`, never interpolated into `instructions` or `system_prompt`. No stored facts, entities, or other episodes are sent beyond what the proposal schema needs.
- **Out of scope by decision.** Logging the exact data sent and received, and cost or usage accounting. Hermes core, OpenTelemetry, a logging proxy, or a separate Hermes plugin cover those.

### Relation to the requester's stricter preference

The requester prefers that Dream Mode refuse any fallback, so that excerpts reach only the chosen model. The repo owner decided to relax the rule as above, because Hermes v0.23.6 cannot exclude the implicit main-model fallback and a strict rule would block every install that has a chat model. The stricter behaviour is tracked as an opt-in strict route mode in #76. It depends on upstream NousResearch/hermes-agent#40565, a per-task `allow_main_fallback: false` (proposed in NousResearch/hermes-agent#40664), or, as an interim measure, a plugin guard on the `transform_api_error_classification` hook that declines fallback for Dream calls. This ADR does not implement that mode.

## Open questions the scenarios cannot settle

1. **Slot name and registration.** Is `relatedb_consolidation` the final key, and is registration in `register(ctx)` or lazily at first `dream`?
2. **Fallback chain (answered).** The plugin reads `auxiliary.relatedb_consolidation.fallback_chain` and shows it. It does not refuse because of it, and the implicit main-model fallback cannot be disabled in v0.23.6. The strict alternative is #76.
3. **How the resolved model is read (answered).** Through a small adapter over the private helpers `_get_auxiliary_task_config` and `_resolve_task_provider_model`, or the raw config. Neither sends anything. The plugin refuses when resolution fails.
4. **Batch selection.** The scenarios use "the `--limit` oldest episodes". The real rule belongs with the proposal and review design (#55) and may replace this.
5. **Retry classification (partly answered).** Hermes treats a timeout, a 5xx, and a connection error as transient and retries them on the same model; a 429 goes straight to fallback, and a 400 or 401 never falls back. Still open is whether the plugin ever adds its own retries or backoff beyond the `--retries` default of 0.
6. **CLI seam.** The scenarios call `cli.main(argv, ctx=ctx)`. The real CLI may receive the context differently.

## Consequences

- Dream Mode cannot start by accident on the chat model through an unset or incomplete slot, and the user can inspect the target and the configured fallbacks with `--status` before any excerpt leaves the machine.
- When the slot model fails, excerpts and cost may reach a fallback model, a configured one or the main chat model. This is visible beforehand in `--status`, `--dry-run`, and the run report, and afterwards in the `DreamRun` record (`fellBack`, answering provider and model, intended model). It is not prevented.
- A user who needs a guarantee that excerpts reach only the chosen model has no option until the strict route mode of #76 exists.
- The plugin depends on private Hermes helpers for reading the route. The adapter isolates that dependency, and a failed resolution refuses rather than guessing.
- Data-sent auditing and cost accounting are left to other layers.
