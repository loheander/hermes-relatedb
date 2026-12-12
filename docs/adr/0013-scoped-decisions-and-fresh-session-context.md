# ADR-0013: Scoped decisions and fresh-session context for Dream Mode

- Status: Accepted
- Date: 2026-12-11
- Amends: ADR-0001
- Related: #33 (Dream Mode), #42 (USER.md and MEMORY.md mirroring), #59

## Context

Dream Mode consolidates what happened in past sessions. A fresh session should pick up the latest confirmed decision in the right project, without the user repeating it, without a stale summary, and without one project's choices leaking into another. `USER.md` is already the compact always-present profile, so Dream Mode must not keep a second profile: it proposes updates through the existing Hermes memory approval flow.

The scenarios in `tests/e2e/features/dream_scoped_context.feature` (tagged `@pending_59`, strict xfail) define the observable behaviour. This ADR proposes the mechanism they bind to and lists what they cannot settle. Nothing here is implemented.

## Decision

**Scope representation.** A scope is a short string such as `project-a`. Decisions are facts in the slot `dream/<scope>/<topic>`, so the existing bitemporal supersession (ADR-0001) gives "latest wins within a scope" and keeps the earlier decision readable through `relatedb_as_of`. Durable personal preferences have no scope and are never stored under `dream/`.

**Scope detection.** The session declares its scope through metadata: `provider.initialize(..., project="<scope>")`. There is no automatic project detection in v1: the plugin uses only project context Hermes already provides reliably. During a Dream Mode pass the model proposes a scope per observation (`null` for a personal preference), and the proposal is trusted in this phase: the model's scope is used as given. Version 1 trusts the scope the model names. A `decision` observation whose scope is null or missing is rejected: it is not stored, never recalled in any session (scoped or unscoped), never proposed for `USER.md`, and never treated as a global fact. The rejection is recorded in the run history: the `rejected` list of the pass's `(:DreamRun)` record (ADR-0009) holds the proposal with the reason `scope_missing`. A `preference` with a null scope stays valid, because personal preferences are unscoped by design. Validating the model's scope against trusted episode metadata, holding back decisions whose metadata is missing or conflicts, and review and approval of held-back decisions are deferred to the strict provenance mode in #68.

**Bitemporal stamps.** Dream Mode derives `valid_from` and `recorded_at` of a decision from the source episode that the observation cites (here the newest episode not yet consolidated), never from the wall clock. A later decision in the same slot therefore closes the earlier one at its own `valid_from`, and `relatedb_as_of` answers "what held on 3 March". Re-reading an already consolidated episode produces no new fact.

**Scope selection at recall.** `prefetch` for a session with a scope returns facts in that scope plus unscoped facts, and no facts from another scope. A session with no clear project scope sees only unscoped facts (decided with the requester in #33): project-specific decisions are left out of automatic recall. Dream Mode off leaves recall unchanged. A superseded decision must not appear in the recalled text: for facts in a `dream/` slot, `prefetch` omits the `replaces=<old text>` annotation that Phase 1 appends to a superseding fact (the earlier decision stays readable through `relatedb_as_of`). Facts outside `dream/` keep the Phase 1 format, so recall with Dream Mode off is unchanged.

**Pass.** `dream.register(ctx, provider)` registers one idle task, `relatedb-dream`, which reads recent episodes, calls `ctx.llm.complete_structured` once and receives `{"observations": [{"scope", "kind", "topic", "text"}]}` with `kind` one of `decision` or `preference`. Decisions are written as scoped facts. Preferences become proposals.

**USER.md proposals.** `provider.dream_proposals()` lists `{"id", "target": "USER.md", "text", "status"}`; `provider.approve_dream_proposal(id)` is the only path that writes `USER.md`, so an unapproved proposal leaves the file unchanged. On approval the text is also mirrored as an unscoped fact through the `on_memory_write` path (#42), which is how an approved preference reaches `prefetch` in every scope; `prefetch` itself does not read `USER.md`. A project decision is never turned into a proposal.

**Context size budget.** The maintained context per scope (`provider.dream_context()`) is capped at `dream_context_chars` (`RELATEDB_DREAM_CONTEXT_CHARS`, default 2000). Over budget, the oldest and least recently recalled entries are dropped from the context; the facts themselves stay in the store. A new session receives this context through `provider.system_prompt_block()`, the hook Hermes reads at session start, appended to the fixed tool guidance. Only with Dream Mode on and a project scope; otherwise, or when the context is empty, the block is the fixed text (#135).

**Scope source.** Hermes v1.0.0 passes no `project` to `initialize`. It passes `agent_workspace`, whose meaning is not documented. The plugin therefore takes the session scope only from explicit configuration: the `project=` argument when a caller supplies it, otherwise `RELATEDB_PROJECT` (also settable per profile). `agent_workspace` is not used to choose a scope. With no configured scope the session is unscoped. The lookup order is one function, so a later source (for example a project inferred from the workspace and confirmed by the user) can be added without changing the rest of the design. A more intuitive source is a recognised follow-up; it needs the trusted metadata that #68 depends on.

**Moving a decision.** A user can correct a decision's scope with a CLI command, not an agent tool, so the model cannot re-scope its own proposals. The command closes the decision in its old slot and writes the same text in the new slot as a user-originated fact. The earlier slot stays readable through `relatedb_as_of`. The command is a follow-up and is not part of the first implementation.

**Budget unit.** `dream_context_chars` counts Unicode characters (code points) of the context text.

**`USER.md` deduplication.** A proposal is a duplicate of an existing `USER.md` entry only when the two texts are equal after Unicode normalisation (NFC), case folding and whitespace collapsing. Near-duplicates are shown to the user, who approves or rejects them.

**Config.** `dream` (`RELATEDB_DREAM`) turns the feature on or off. Off means no idle task, no model call, and recall identical to Phase 1.

## Open questions

- Which more intuitive scope source should follow `RELATEDB_PROJECT`, for example one inferred from the workspace and confirmed by the user? It depends on the trusted metadata of #68.
- Validating the model's scope against trusted episode metadata, with held-back decisions and review, is tracked in #68 (strict provenance mode for project scope).

## Consequences

- Reuses bitemporal slots instead of a new schema, so history and audit come for free.
- The scenarios pin seam names (`dream.register`, `dream_proposals`, `approve_dream_proposal`, `dream_context`, `project=`); if review changes them, the step module changes with them.
- Recall formatting changes only for `dream/` facts (no `replaces=` annotation); the scenarios 'latest decision' and 'fresh session' assert the superseded text is absent from the whole recalled block.
- Because v1 trusts the model's scope, a decision filed under a wrong project is recalled in that wrong project until #68 lands; a decision with no project is rejected and recorded rather than guessed.
- Unresolved scope detection means early implementations may need an explicit `project=` and fall back to unscoped recall.
