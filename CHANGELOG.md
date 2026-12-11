# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Scheduled maintenance task (ADR-0017, accepted): `dream.register(ctx, provider)` now registers a third idle task, `relatedb-dream-maintenance`, which runs `relatedb_memory.maintenance.run_maintenance_pass`: (1) the observation step, a clean seam (`derive_observations_step`) that #101 fills, (2) the proposals lifecycle of ADR-0009 with correction proposals (ADR-0012) and (3) the revision-checked apply. Steps 2 and 3 call the same `dream.run_dream` as the manual `dream` command, so the ADR-0010 refusal, the ADR-0016 strict checks, `dream --rollback` and the revision check apply unchanged; a shared-fixture test shows the two paths agree. The scoped task `relatedb-dream` and the pattern task are unchanged. Each step has a switch, all default on: `dream_maintenance_observations`, `dream_maintenance_corrections` and `dream_maintenance_apply` (`RELATEDB_DREAM_MAINTENANCE_<STEP>`, offered in plugin setup and the dashboard); `apply` without `corrections` is rejected when the config loads, and the task is registered only with `dream` on and at least one switch on. With apply off the lifecycle runs as a dry run (model called, run recorded, nothing applied). A failed step is recorded in a DreamRun (with `observationsStale` for a failed step 1) and the later steps still run. Runs are tagged `mode` `maintenance` (#88).
- Failing e2e scenarios (`@pending_68`, strict xfail) in `tests/e2e/features/dream_strict_provenance.feature` and Proposed ADR-0018 (amends ADR-0013) for opt-in strict provenance of Dream Mode project decisions: `dream_strict_provenance`, held-back `scope_unverified` items and approve, reassign and reject review actions. Tests and docs only; no behavior change (#91).
- Each captured episode records the session's project as `Episode.project` when one is configured (`initialize(project=)` or `RELATEDB_PROJECT`, never `agent_workspace`); an unscoped session stores none, and episodes captured earlier read as having no project. The memory schema contract gains the property by extension; capture and recall are otherwise unchanged (#90, ADR-0013).
- Failing e2e scenarios (`@pending_55`, strict xfail) in `tests/e2e/features/dream_run_lifecycle.feature` and Proposed ADR-0009 for the Dream Mode run lifecycle, checkpoint and `DreamRun` record, including interrupted publication (all or nothing) and a busy store refusing a second run. Tests and docs only; no behavior change (#55).
- Shared Dream Mode e2e harness in `tests/e2e/dream_support.py`: a fake Hermes plugin context (scripted `ctx.llm.complete_structured`, idle-task and auxiliary-task registries, injectable clock) checked against Hermes v0.23.2, plus a generic `@pending_<n>` strict-xfail rule in `tests/e2e/conftest.py`. Test-only; no plugin behavior changes (#54).
- Failing e2e scenarios (`@pending_57`, strict xfail) and ADR-0011 (Proposed) for typed, source-linked observation derivation in Dream Mode. Test and documentation only; no plugin behavior changes (#57).

- Dream Mode run lifecycle (opt-in, `dream` false by default): `relatedb_memory.dream.register` with an idle task, the `dream [--dry-run] [--status]` command, an apply checkpoint, a `(:DreamRun)` record for every run, atomic publication of applied facts, checkpoint and record in one store transaction (`RelateStore.transaction`), and refusal of a second run against a busy store. New settings `dream`, `dream_interval_hours`, `dream_min_idle_hours`, `dream_batch_size`. The #55 scenarios now run as normal tests (#69, ADR-0009).
- Dream Mode model routing and transparency: every call goes through the dedicated auxiliary slot `relatedb_consolidation`; a run, dry run or scheduled run refuses (outcome `refused`, no model call) while the slot is unset, `auto`, missing a model, or a `custom`/`openrouter` provider has no endpoint or credential. `dream --status` shows the slot, resolved provider and model and the configured `fallback_chain` without a call; runs and dry runs print the same with a fallback warning. A run answered by a Hermes fallback records `provider`, `model`, `fellBack` and `intendedModel`; failed and refused runs record the `error`. New `dream` options `--path`, `--limit`, `--timeout` and `--retries` (default 0). The route is read through `relatedb_memory.route`, an adapter over the private Hermes helpers. The #56 scenarios now run as normal tests (#70, ADR-0010).
- Dream Mode strict route mode, opt-in with the new setting `dream_fallback` (`RELATEDB_DREAM_FALLBACK`, `allow` or `refuse`, default `allow`, offered in plugin setup and the dashboard). With `refuse` a run refuses before any call while the slot has a `fallback_chain` or when the implicit chat-model fallback cannot be prevented; a `transform_api_error_classification` guard, scoped to Dream calls and self-tested before each run, makes a failing slot model fail the run instead of falling back; a result from another model or base URL is discarded and recorded as `failed` with `reason` `route_violated` and reported as a possible leak. `dream --status` shows `fallback_mode`, the `guarantee` (`upstream_opt_out`, `guard` or `none`) and `last_run.reason`. With `allow` nothing changes (#76, ADR-0016 proposed, amends ADR-0010).
- Typed, source-linked observations (ADR-0011, accepted): `relatedb_memory.dream.derive_observations` reads captured episodes, asks the model for observations under a closed schema (`kind` statement, interpretation, question, assumption or decision; `speaker` user or assistant; `derived_from` existing episodes or open facts) and stores each valid one as a `:Fact:Observation` with `origin` `dream`, `support` (distinct source episodes) and `DERIVED_FROM` links. Each proposal is validated alone: an extra field, unknown type, missing or closed source, or an assistant-attributed decision is rejected and listed in the `DreamRun` `rejected`; the rest of the batch is kept. A re-derivation with the same kind, speaker and source episodes adds nothing, whatever its wording. Episodes and other facts are never written. Recall prints `kind=`, `speaker=` and `support=`, lists user observations before assistant ones and caps observations at the new setting `observation_share` (default `0.25`, `RELATEDB_OBSERVATION_SHARE`) after the other facts; duplicate flagging only links observations of the same kind. `FACT_ORIGINS` gains `dream`. The entry point is not wired to the idle task or the CLI yet, and with no observations stored recall is unchanged. The #57 scenarios now run as normal tests (#71).

- Corrections and revision-checked apply (ADR-0012, accepted): the new tool `relatedb_correct(slot, text)` records an explicit user correction (`origin` `correction`) that supersedes the open fact of its slot at once and keeps the old version. The store keeps a revision counter (`(:Store {revision})`, `Fact.revision`) that each write adding or closing a fact advances; a Dream run records the revision it read and applies each proposal in one transaction through the provider's store, rejecting a proposal whose slot or facts changed during the run as `stale_revision` (the checkpoint stays before the episodes it cites, so the next run re-evaluates it, also after a restart) and one aimed at a slot whose open fact is an explicit correction as `contradicts_explicit_correction`. Proposals gain `kind` `correction` (`corrects`, `certainty` `clear` or `ambiguous`, reasons `source_missing`, `source_closed`, `already_covered`); an ambiguous one writes its own fact and a `CONFLICTS_WITH` edge, both stay open and recall marks both `conflict`. Facts a Dream run writes now carry `origin` `dream` and `runId`, and each applied entry of the `DreamRun` is `{"proposal", "fact_id", "result"}` (the former flat keys stay). `dream --rollback <run id>` closes the facts a run derived, removes its conflict edges, sets `rolledBackAt` and restores nothing; a slot left without an open fact reads `No confirmed decision` in recall. `cli.main` and `run_dream` accept the provider or its store so a run opens no second handle. `FACT_ORIGINS` gains `correction`. Dream Mode stays off by default and recall without conflicts or rollbacks is unchanged. Limits: the model sees only the batch's episodes (ADR-0010), so it can cite a fact id in `corrects` only when one reaches it through episode text, and "opposes" is decided by slot equality and "already covered" by an exact case-insensitive text match (both open questions of the ADR). A dry run does not assess proposals, so it cannot show their rejection reasons, and `dream --rollback` refuses an observation run (observations carry no `runId`). The #58 scenarios now run as normal tests (#72).

- Scoped decisions and fresh-session context (ADR-0013, accepted): `dream.register(ctx, provider)` now schedules the scoped pass in `relatedb_memory.scoped`, which reads the episodes it has not processed, calls the model once under the closed schema `{"observations": [{"scope", "kind", "topic", "text"}]}` and writes each `decision` as a fact in the slot `dream/<scope>/<topic>`, stamped with the time of the newest source episode, so the later decision in a scope wins and the earlier one stays readable through `relatedb_as_of`. A decision with no scope is rejected as `scope_missing`, listed in the `rejected` of the run's `(:DreamRun)`, and never stored, recalled or proposed; a preference with a scope is rejected too. Decisions are applied through the single writer with the revision checks of ADR-0012 (`stale_revision`, `contradicts_explicit_correction`). A `preference` becomes a pending `(:ProfileProposal)` with `target` `USER.md`; `provider.dream_proposals()` lists them and `provider.approve_dream_proposal(id)` is the only path that writes `USER.md` (entry appended with Hermes' `§` separator) and mirrors the text as an unscoped fact, so it reaches recall in every scope. A proposal equal to a `USER.md` entry or an earlier proposal after NFC, case folding and whitespace collapsing is not proposed again. `provider.initialize(..., project=...)` or the new setting `project` (`RELATEDB_PROJECT`) sets the session scope; `agent_workspace` is never used and a session with no project recalls no decision. Recall of a `dream/` fact omits `replaces=`, ranks as a deliberate fact and is filtered by scope at every stage (candidate pool, duplicate collapse, conflict partners, rolled-back slots). `provider.dream_context()` returns the maintained context for the session scope within the new setting `dream_context_chars` (`RELATEDB_DREAM_CONTEXT_CHARS`, default 2000, counted in code points), dropping the oldest and least recently recalled entries first. The scheduled task registered by the plugin now runs this pass; the manual `dream` command still runs the lifecycle of ADR-0009. Dream Mode stays off by default and, with no `dream/` facts in the store, recall is unchanged. Limits: version 1 trusts the scope the model names (#68); no command yet approves a proposal or moves a decision between scopes (follow-ups). The #59 scenarios now run as normal tests; their world now turns Dream Mode on and chooses a model slot, as the other Dream scenarios do (#73).

- Pattern inference (ADR-0014, accepted): with the new opt-in `dream_patterns` (`RELATEDB_DREAM_PATTERNS`, default off, separate from `dream`, offered in plugin setup and the dashboard) and `dream` on, `dream.register(ctx, provider)` registers a second idle task, `relatedb-dream-patterns`, which runs `relatedb_memory.patterns.run_pattern_pass`. Without a model call it first recomputes the support of every open pattern and closes (never deletes) those that fell below the minimum because their supporting observations were superseded. It then refuses on the same route rules as the scoped pass (ADR-0010, ADR-0016), calls the model once under the closed schema `{"patterns": [{"scope", "topic", "text", "evidence"}], "retire": [{"pattern", "statement"}]}` and applies the answer through the single writer with the revision checks of ADR-0012, recording one `(:DreamRun)` (mode `patterns`). A pattern is a `:Fact` with `kind` `pattern` and origin `dream` in the slot `pattern/<topic>` or `pattern/<scope>/<topic>`, with `DERIVED_FROM` links to its supporting `:Observation` facts and to the original episodes behind them. Support is computed by the code: the distinct original episodes of the open observations cited, with an episode that `SUMMARISES` others resolved to them, so several observations from one episode and summaries of the same evidence count once; a pattern needs `dream_pattern_min_episodes` (`RELATEDB_DREAM_PATTERN_MIN_EPISODES`, default `3`). A pattern whose text starts with an imperative verb (a fixed word list) or states a rule with `always` or `never` is rejected as `imperative_text` and listed in the run's `rejected`; other rejections are `support_below_minimum`, `evidence_not_open_observations`, `slot_not_pattern`, `previously_closed`, `duplicate_slot_in_answer`, `stale_revision`, `pattern_not_open` and `statement_not_explicit`. A later pass raises `support` on the open pattern in place. A pattern is retired when the model names an explicit statement that contradicts it and the code confirms that the statement is an open, deliberate fact (`remember`, `memory_write`, `correction`) rather than an observation, a pattern or a captured turn. `provider.dream_patterns(include_closed=False)` lists `{"id", "topic", "scope", "text", "type", "status", "support", "sources"}`. Recall shows a pattern only as `Inference (not confirmed, N sources): <text>`, after the other facts and capped at the new setting `dream_pattern_share` (`RELATEDB_DREAM_PATTERN_SHARE`, default `0.15`); a project pattern is recalled only in its own project, a personal one everywhere, and patterns are recalled only while `dream` and `dream_patterns` are on. A pattern is never mirrored to `USER.md`, never listed by `dream_proposals()` and never part of `system_prompt_block()`. The store gains `(:Episode)-[:SUMMARISES]->(:Episode)` (`record_episode(summarises=...)`, `link_summary`) and the pattern write path; the memory schema contract (`memory_schema.feature`) now lists `SUMMARISES`, pattern `DERIVED_FROM` links and the pattern node. A retired pattern records the statement in `retiredBy` and is never inferred again; one closed for lost support is inferred anew from fresh evidence as a new node. Patterns stay unconfirmed; confirming one is a later item (#68). The #60 scenarios now run as normal tests; their step module now writes typed observations through `record_observation` (no slot), closes observations to supersede them, builds the summary episode through the store, chooses a model slot as the other Dream scenarios do, and scripts the "run is attempted" answer as a valid scoped decision, and the "no decision or statement" check excludes `:Observation` nodes instead of the former `observation/` slot prefix (#74).

### Fixed

- Recall's scope widening (`_scoped_candidates`) now searches id, slot and score only and fetches the heavy columns once for the surviving ids, and its exhaustion check counts index hits, so a fact without a FROM edge no longer stops it early (#102).
- `relatedb_as_of` and `relatedb_provenance` now apply the recall scope rule, so a session no longer reads decisions or patterns of another project through them. `relatedb_cypher` is documented, in its tool description, as an unscoped admin tool (ADR-0019). The slot prefixes `dream/` and `pattern/` are reserved: `relatedb_remember`, `relatedb_correct` and `relatedb_forget` reject them. With Dream Mode off and no scoped data nothing changes (#97, ADR-0019 proposed).
- A pattern the user closed with `relatedb_forget` or replaced with a write in its slot is marked `closedByUser` and is no longer proposed again with the same text (`previously_closed`); patterns closed by lost support can still be inferred again. ADR-0014 records that `dream --rollback` closes only the facts a run created and does not undo support updates or retirements (#100).
- A pattern pass whose support refresh raises now records a `failed` `DreamRun` with the error and applies nothing, instead of escaping with no record (#99, ADR-0009).
- Approving a `USER.md` proposal no longer risks losing an update: `scoped.append_user_md` now reads, modifies and replaces the file under an exclusive lock on `USER.md.lock` and compares the file again just before the atomic replace. When a writer that does not take the lock changed it meanwhile, the append is redone once on the fresh content; if it changed again, `UserMdConflict` is raised, nothing is written and `approve_dream_proposal` leaves the proposal pending with the message "USER.md changed while it was being updated; nothing was written, try again" (#87).

### Changed

- `docs/context-graph/` is now a gitignored build artifact (ADR-0015, amends ADR-0004). Build it with `make index-specs`; `tools/index_specs.py --query` rebuilds it before reading. CI builds the store instead of checking a committed copy, and the `relate-json` diff driver is removed.
- The development lockfile now pins `relate-db` 1.6.0 (was 1.0.1), and the demo store in `examples/demo-memory/` is rebuilt with it. relate-db 1.6 names its lock markers `.relate.*` instead of `.cypherlite.*` and refuses to open a store with the old markers read-only. The supported range in `plugin.yaml` is unchanged.

### Fixed

- Recall for a scoped session now filters decisions and patterns by scope before the candidate pool size cap: the vector search widens until the pool holds enough facts visible in the session's scope, so facts of other scopes no longer crowd out its own. A store without decisions or patterns searches once, as before (#85).
- Scoped Dream decisions: re-reading a held-back batch that holds two decisions for one slot no longer closes the later decision; a decision an earlier read already wrote is reported `unchanged`, so the slot keeps exactly one open fact and further reads change nothing. Pattern inference is not affected (#86).
- Scoped Dream decisions: re-reading a held-back batch that grew a newer episode no longer closes the later decision. A decision is matched to an earlier write by slot, text and a source episode still in the batch, not by id, so the slot keeps exactly one open fact in either read order, further reads change nothing, and a rolled-back fact stays closed (#95).
- Stores written by relate-db before 1.6 migrate automatically. The provider already adopted the new lock markers when it opened the store at startup; the read-only paths (`status`, `verify`, `dedupe`, `cypher`, `dream --status` and `tools/migrate_embeddings.py --dry-run`) now do the same before reading, through `relatedb_memory.storage.connect_read_only`. If an older plugin version still holds the store open, they stop with a message to restart Hermes and leave the store untouched.

## [1.3.0] - 2026-11-20

### Changed

- The `relatedb_remember` tool description now tells the model to prefer it over the built-in `memory` tool for facts with a stable, natural key that a later value replaces (a preference, an owner, a current status, a version), and to reuse the slot on update. The `slot` parameter description gives the naming convention: short, lowercase, `/`-separated, general to specific, stable across sessions (for example `prefs/editor`, `project/<slug>/owner`). Only schema text changed (#51).
- `on_memory_write` now handles only the built-in `memory` tool's targets, `memory` and `user` (case-insensitive). Any other target logs a warning and writes, closes and embeds nothing, and `target` no longer defaults to `memory/default`. Hermes only calls the hook after a `memory` tool write, whose `target` is limited to those two values, so the explicit-slot branch was reachable only from direct calls. Write explicit slots such as `prefs/editor` with `relatedb_remember` (#50).

### Fixed

- Corrected the 1.2.0 note for `mirror_builtin_memory` (#48): explicit slots never recorded through `on_memory_write` in practice. The mirror is relatedb's view of built-in `memory` tool writes; with it off, relatedb no longer sees those writes and `relatedb_remember` is the only explicit write path (#50).

## [1.2.0] - 2026-11-19

### Added

- `CONFIGURATION.md` documents every setting, its default, accepted values, environment variable and precedence. The README links to it.
- New setting `mirror_builtin_memory` (default `true`, env `RELATEDB_MIRROR_BUILTIN_MEMORY`). When `false`, `on_memory_write` skips the built-in `user` and `memory` targets and writes, closes and embeds nothing; explicit slots still record. Trade-off: history and `relatedb_as_of` for built-in entries versus a duplicate copy of what Hermes already injects. Facts already mirrored stay until forgotten, and re-enabling mirrors only new writes (#48).

## [1.1.0] - 2026-11-19

### Added

- Each fact now has an `origin` (`turn`, `pre_compress`, `memory_write`, `remember`). Recall always admits deliberate facts, caps captured facts at `captured_share` of `k` (default `0.5`) and labels hits with their origin (#39, ADR-0007).
- `tools/backfill_origins.py` sets `origin` on existing stores from the episode kind. It is idempotent. Run it once per store: `uv run python tools/backfill_origins.py --db-path ~/.hermes/memory`. Facts without an origin are still ranked correctly, derived from their episode kind at recall time.
- Near-duplicate open facts are linked with `DUPLICATE_OF` edges on write and by `hermes relatedb-memory dedupe [--dry-run]`. Recall returns one hit per cluster with `seen=N` distinct supporting episodes. New settings `dedupe` (default `true`) and `dedupe_threshold` (default `0.92`) (#40, ADR-0008).

### Changed

- The memory graph schema is now an executable e2e contract, `tests/e2e/features/memory_schema.feature`, replacing the former, drifted memory schema spec (#41).

### Fixed

- `on_memory_write` now keeps one slot per `USER.md`/`MEMORY.md` entry instead of one per file, so `add`, `replace` and `remove` affect only the entry they name (#42). Stores written by earlier versions need a one-off resync: re-add the entries that exist now and leave the history as it is.

## [1.0.0] - 2026-11-17

### Breaking Changes

- Switched the local embedding backend from `model2vec` (256 dimensions) to `fastembed` with `BAAI/bge-small-en-v1.5` (384 dimensions) (#36).
- Because each RelateDB store is bound to a single vector index dimension, existing 256-dim stores created with `0.1.0` are incompatible with `1.0.0` until re-embedded.

### Added

- Standalone migration script `tools/migrate_embeddings.py` to re-embed existing `.rl`, `parquet`, or `json` stores from 256-dim `model2vec` to 384-dim `BAAI/bge-small-en-v1.5` without requiring `model2vec` (#37).

### Migration from 0.1.0

Before opening an existing `0.1.0` store with `1.0.0`:

1. **Stop any running Hermes process** (CLI sessions or gateway) that may hold a writer lock on the store.
2. **Preview the store** (read-only, optional):
   ```sh
   uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory --dry-run
   ```
   For a named profile, pass that profile's store path (for example `~/.hermes/profiles/<profile>/memory`).
3. **Re-embed the store in place**:
   ```sh
   uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory
   ```
   By default, the script creates a timestamped backup (`<db_path>.bak-YYYYMMDDTHHMMSSZ`), drops `fact_embedding`, re-embeds all `Fact` nodes in batches using `BAAI/bge-small-en-v1.5`, rebuilds the 384-dim `fact_embedding` index, and runs a smoke `SEARCH` query.
   - Pass `--no-backup` to skip creating a backup.
   - Pass `--batch-size <n>` to adjust the embedding batch size (default: `64`).
   - Pass `--model <name>` to migrate to a different `fastembed` model.
4. **Verify the migrated store**:
   ```sh
   hermes relatedb-memory status
   hermes relatedb-memory verify
   ```

## [0.1.0] - 2026-11-16

### Added

- Initial release of `relatedb-memory`, a bi-temporal long-term memory provider for Hermes Agent backed by RelateDB.
- Thread-affine bi-temporal graph schema with slot supersession, entity links, and episode provenance supporting `parquet`, `json` (git-diffable), and single-file `.rl` stores.
- Local CPU vector recall (`model2vec`, 256-dim) with pre-turn prefetch, post-turn extraction, `MEMORY.md`/`USER.md` write mirroring, and pre-compression episode capture.
- Agent tools (`relatedb_remember`, `relatedb_recall`, `relatedb_forget`, `relatedb_as_of`, `relatedb_provenance`, `relatedb_cypher`) and bundled `relatedb-memory` skill.
- Hermes CLI subcommands (`status`, `verify`, `cypher`, `mcp`, `init-diffable`) for store inspection, integrity checks, and MCP server configuration.
