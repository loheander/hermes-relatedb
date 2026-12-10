# ADR-0016: Dream Mode strict route mode

- Status: Accepted
- Date: 2026-12-10
- Amends: ADR-0010
- Relates to: #76, #33, ADR-0009

## Context

ADR-0010 lets Hermes fall back when the Dream Mode model fails, and shows and records the fallback instead of preventing it. The requester prefers that excerpts reach only the chosen model. ADR-0010 deferred that stricter rule to an opt-in mode (#76), because Hermes had no way to exclude the implicit fallback from an explicit auxiliary slot to the main chat model.

The installed Hermes v1.0.0 (commit 2e0157dd) still has no per-task opt-out: `allow_main_fallback` (NousResearch/hermes-agent#40565, proposed in NousResearch/hermes-agent#40664) does not exist. It does offer two plugin hooks that make an interim guarantee possible:

- `transform_api_error_classification` runs before the built-in classifier on every failed API call, for the main chat loop as well as auxiliary calls. The first valid plugin verdict wins and replaces the built-in one. A verdict with `should_fallback: false` sets `hook_declines_fallback`, and `fallback_label` then returns None, so the auxiliary client skips every fallback rung, the task's `fallback_chain` and the implicit chat-model fallback. Same-model transient retries still happen. The payload carries no task name and no base URL, and the hook runs synchronously on the calling thread.
- `pre_auxiliary_call` fires once per physical auxiliary request with `aux_task`, `provider`, `model` and `base_url`. It is an observer: fail-open, time-bounded, run in a copied context on a worker thread, fired only for relayed calls and skipped in safe-worker mode.

`PluginLlmStructuredResult` names the answering `provider` and `model`, not the base URL.

The requester clarified in follow-up comments on #76 that the underlying goal is to stay within one provider subscription. A user can reach that goal without this ADR by configuring the main model and every fallback model within that provider. Strict mode is for users who need more than that: excerpts must reach only the chosen model.

## Decision

- **Opt-in setting.** `dream_fallback` (`RELATEDB_DREAM_FALLBACK`) is `allow` or `refuse` and defaults to `allow`. Plugin setup and the dashboard offer it. With `allow` every rule of ADR-0010 holds unchanged, and the plugin registers no hook.
- **Refuse a configured fallback.** With `refuse`, a run, a dry run and the scheduled task refuse before any call while `auxiliary.relatedb_consolidation.fallback_chain` is not empty. The run is recorded as `refused` with `reason: fallback_configured`. This replaces, for strict mode only, the ADR-0010 rule that a configured fallback does not stop a run.
- **Prevent the implicit fallback, in order of preference.**
  1. The Hermes per-task opt-out, once Hermes offers `allow_main_fallback` and the slot sets it to false (guarantee `upstream_opt_out`).
  2. Otherwise a `transform_api_error_classification` guard in `relatedb_memory.strict` (guarantee `guard`). `relatedb_memory.dream` runs the model call inside a scope held in a `ContextVar`. Inside that scope the guard returns the built-in classification with `should_fallback: false`; it obtains it by calling the built-in classifier while a second `ContextVar` makes the nested hook call decline. Outside the scope it returns None, so the main chat loop and every other plugin call are untouched. It never raises.
  3. Otherwise the guarantee is `none` and the run refuses with `reason: no_guarantee` and a message naming the slot and the cause.
- **Self-test before each strict run.** The guard counts only when Hermes reports the hook as registered, safe-worker mode is off, and Hermes, asked to classify a synthetic 503 inside a Dream scope, returns a verdict with `should_fallback: false`. This catches another plugin whose verdict wins over the guard. The self-test sends nothing.
- **Registration.** The plugin registers the guard and a `pre_auxiliary_call` observer once per plugin context at load when `dream_fallback` is `refuse`, whatever `dream` says, and again on demand before a strict run or a strict `--status`.
- **Verify the route after the call.** The observer appends each Dream request to a list held by the scope; it mutates that list and never sets the `ContextVar`, because it runs in a copied context. After the call the run compares `result.provider` and `result.model` (with the canonical-id tolerance of ADR-0010) and every recorded request's provider, model and, when the slot sets one, base URL with the slot. On any difference the result is discarded, nothing is applied, the checkpoint does not move, the run is recorded as `failed` with `reason: route_violated`, and the message and run report call it a possible leak. A failed call whose recorded requests show such a difference is recorded the same way.
- **A failing slot model fails the run.** With the guard in place, a slot model that still fails after the same-model retries fails the run as in ADR-0010: outcome `failed`, nothing applied, checkpoint unchanged.
- **Status.** `dream --status` shows `fallback_mode` and, with `refuse`, `guarantee` (`upstream_opt_out`, `guard` or `none`) with the reason for `none`. `last_run.reason` shows `route_violated`, `fallback_configured` or `no_guarantee` when set. `(:DreamRun)` gains the optional `reason` property.

## Consequences

- The promise is best effort. The plugin does what it can to ensure zero fallback and claims no more than it checks. A failing self-test means strict runs refuse; it is an accepted outcome, not a defect to work around.
- `allow` stays the default because most installs prefer that a Dream run completes over failing on a transient model error. Users who value the model choice over availability opt in to `refuse`; that trade is theirs to make.
- The self-test probes one error class, a synthetic 503. Another plugin registered on the same hook could still win for other errors. This is accepted for now and tracked in a follow-up issue together with retiring the guard once Hermes ships `allow_main_fallback`.

- A user who needs excerpts to reach only the chosen model can have that on Hermes v1.0.0 without an upstream change, and can check with `--status` whether it is in place before any excerpt leaves the machine.
- The guard relies on hook behaviour that Hermes does not document as an API, checked against v1.0.0 and the synchronous `complete_structured` path that Dream Mode uses. A Hermes upgrade can break it; the self-test then fails and strict runs refuse instead of leaking. When Hermes ships `allow_main_fallback`, the plugin prefers it, and the guard can be retired in a later ADR.
- Route verification is evidence, not proof. Hermes fires `pre_auxiliary_call` only for relayed calls, so an empty request record does not show that no other model was called, and the base URL is compared only when the slot sets one.
- In strict mode a transient outage of the chosen model fails the run instead of costing excerpts and money on another model. The next scheduled run retries from the same checkpoint.
- The default stays `allow`, so existing installs see no change. ADR-0010 stays in force for `allow` and for everything strict mode does not change.
