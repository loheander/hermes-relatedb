# ADR-0014: Pattern inference as labelled inference

- Status: Accepted
- Date: 2026-12-11
- Amends: ADR-0001
- Related: #33 (Dream Mode), #60, ADR-0011 (typed observations), ADR-0012 (corrections), ADR-0013 (scoped decisions)

## Context

Across conversations, the same tendency can recur without the user ever stating it ("wants the migration plan before the code"). Surfacing it helps recall, but a pattern is a guess. It must not be mistaken for a fact, must not turn into an instruction through repetition, and must lose to anything the user says explicitly.

ADR-0011, ADR-0012 and ADR-0013 are Accepted. ADR-0011 is implemented (typed observations); ADR-0012 and ADR-0013 are not yet. This ADR assumes only that a typed observation is a fact whose source episode it cites. Pattern inference is not implemented. The scenarios in `tests/e2e/features/dream_pattern_inference.feature` (tagged `@pending_60`, strict xfail) define the observable behaviour.

## Decision

**Node shape.** A pattern is a `:Fact` with `kind = 'pattern'` in the slot `pattern/<topic>`. Observations (ADR-0011, as implemented) are `:Fact:Observation` nodes with `kind`, `speaker` and `support`, identified by an observation id, with no slot of their own. A pattern cites them by that id in `evidence`. Reusing `:Fact` keeps embeddings, the vector index and bitemporal supersession (ADR-0001), so history and audit come for free. A pattern never shares a slot with a statement or decision, and its `kind` is set at creation and never rewritten, so repetition cannot promote it.

**Sources.** Each pattern has `DERIVED_FROM` edges to its supporting observation facts and to the episodes those observations cite.

**Support.** Support is computed by the code, never taken from the model: the number of distinct source episodes of the open (not superseded) observations the model cites. Support counts distinct original source episodes. Several observations from one episode count once. A summary observation stored in the same episode as its evidence adds nothing. A summary stored as a new episode carries provenance links to the episodes it summarises, `(:Episode)-[:SUMMARISES]->(:Episode)`, and support resolves through them to the original episodes, so a summary episode never adds support. If every cited observation resolves to only two original episodes, no pattern is proposed, however many summaries cite them. A pattern is proposed only when support reaches `dream_pattern_min_episodes` (`RELATEDB_DREAM_PATTERN_MIN_EPISODES`, default 3). A later pass that finds more episodes raises `support` on the open pattern in place, without a version row; the scenarios only look at open rows.

**Uncertainty.** Uncertainty is the source count shown with an explicit label, not a score the model invents. Recall renders `Inference (not confirmed, N sources): <text>`. The label sits in front of the text and uses no imperative wording. A pattern is only ever shown as an unconfirmed inference, never as an instruction and never as a `USER.md` entry.

**Scope.** A pattern derived from observations in a project (ADR-0013) stays in that project. The pass names the scope of each pattern (null for personal), and the pattern sits in the slot `pattern/<scope>/<topic>`. It is recalled in a session for that project, labelled as above, and is not recalled in a session for another project or in a session with no project. A scoped pattern is never mirrored to `USER.md` and never appears in the system prompt. Version 1 trusts the scope the model names; strict provenance checking of that scope is deferred to #68.

**Pass.** `dream.register(ctx, provider)` registers a second idle task, `relatedb-dream-patterns`, only when pattern inference is on. It calls `ctx.llm.complete_structured` once and receives `{"patterns": [{"topic", "text", "evidence": [observation ids]}], "retire": [{"pattern", "statement"}]}`.

**Read seam.** `provider.dream_proposals()` is the `USER.md` proposal list defined in ADR-0013 (Accepted, not yet implemented); a pattern never appears in it.

**Pattern list.** `provider.dream_patterns(include_closed=False)` lists `{"id", "topic", "text", "type": "pattern", "status", "support", "sources"}`.

**Never an instruction.** A pattern is not mirrored to `USER.md`, creates no `dream_proposals()` entry, and is excluded from `system_prompt_block()`. It reaches the model only through `prefetch`, as a labelled inference.

**Retirement.** A pattern is closed (its `closedAt` is set; it is never deleted) when (a) the pass reports that an explicit user statement contradicts it, and the code confirms the statement is a user-authored fact rather than a pattern or observation, or (b) its support, recomputed at the start of every pass without a model call, drops below the minimum because supporting observations were superseded. Closed patterns keep their `DERIVED_FROM` edges and stay readable through `relatedb_as_of`.

**Own opt-in.** `dream_patterns` (`RELATEDB_DREAM_PATTERNS`) is separate from `dream`. With it off, no pattern task is registered and no pattern call is made, while observation extraction continues. Phase 2b stays a separate, default-off opt-in; this was confirmed in review. Default: off, because a pattern is the most speculative output of Dream Mode and costs extra model usage. Once Phase 2b ships, the existing plugin setup (`get_config_schema`) offers `dream_patterns` as an explicit choice, separate from `dream` (requested in #33).

**Ranking in recall.** Patterns use the existing fact ranking and, like captured facts under ADR-0007, are capped to a share of `k` so they cannot crowd out deliberate facts. The share is `dream_pattern_share` (`RELATEDB_DREAM_PATTERN_SHARE`), configurable like `observation_share` from ADR-0011, with a default of 0.15, lower than the observation share because a pattern is the most speculative output. The scenarios do not fix the share.

**Imperative text.** Pattern text from the model is labelled, never rewritten. The code rejects a pattern whose text starts with an imperative verb or states a rule with "always" or "never", and records it in the pass's `rejected` list with the reason `imperative_text`. This is the only text check.

**Retirement judgement.** The model may report that an explicit statement contradicts a pattern, and the code checks only the statement's origin. This is accepted: a wrong retirement loses an unconfirmed guess, closed patterns stay readable through `relatedb_as_of`, and rule (b) closes patterns whose support has fallen.

**Minimum support.** The minimum stays at 3 distinct original episodes and is configurable. No minimum time span is required in version 1.

**Confirmation.** Patterns stay unconfirmed. Showing a pattern to the user for confirmation, which would turn it into an explicit statement, is out of scope here and is a later item for #68.

**User-closed patterns.** A pattern closed by `relatedb_forget` (by id or slot) or replaced by a user write in its slot is marked `closedByUser`. The `previously_closed` check treats it like a retired pattern, so the same text is not proposed again. A pattern closed by lost support (rule b) or by a rollback carries no such mark and can be inferred again when its support returns.

**Rollback.** `dream --rollback` closes the facts a run created and restores nothing else. It does not undo in-place `support` updates or retirements the run made. Decision: this is accepted, because an in-place update is not a version, `support` is recomputed from open evidence at the start of every pass, and a wrongly retired pattern can be inferred again (rolling back a retirement is not needed to keep the user's statement). Covered by a test.

## Resolved questions

- Does a pattern valid in one scope (ADR-0013) stay within that scope? Decided: yes. A pattern stays in its scope and is shown only as an unconfirmed inference.

## Open questions

None. The earlier questions are decided in the Decision section above.

## Consequences

- No new schema beyond `kind = 'pattern'` and `DERIVED_FROM` edges.
- The scenarios pin seam names (`relatedb-dream-patterns`, `dream_patterns`, `RELATEDB_DREAM_PATTERNS`, the `Inference (...)` label with `N sources`); if review changes them, the step module changes with them.
- The e2e step module models observations as facts in `observation/<id>` slots. ADR-0011 as implemented gives them no slot, so the step module must change to the `:Fact:Observation` shape when pattern inference is implemented.
- Summary episodes need `SUMMARISES` links to the episodes they summarise; support resolves through them. The edge exists only in the scenario world today and is not in the store schema, so the implementation must add it and extend the memory schema contract.
- Closing instead of deleting keeps patterns auditable at the cost of a growing history.
