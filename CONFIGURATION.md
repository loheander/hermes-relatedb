# Configuration

Every setting of the `relatedb-memory` provider, with its default, accepted values and effect. The defaults suit most people.

## Where settings come from

Highest precedence first:

1. **Environment variable** (`RELATEDB_*`, listed per setting below). A blank value counts as unset.
2. **`config.yaml`**: the `memory.relatedb-memory` mapping in `<hermes_home>/config.yaml`.
3. **Built-in default.**

Each Hermes profile has its own `hermes_home`, so each profile has its own settings and its own store.

Edit the file by hand or run `hermes memory setup relatedb-memory`:

```yaml
memory:
  provider: relatedb-memory
  relatedb-memory:
    snapshot_format: parquet
    db_path: memory/
    embedding_model: BAAI/bge-small-en-v1.5
    prefetch_top_k: 8
    auto_extract: true
    capture_min_chars: 20
    capture_ttl_days: 30
    capture_close_on_promotion: true
    capture_max_open: 2000
    captured_share: 0.5
    observation_share: 0.25
    dedupe: true
    dedupe_threshold: 0.92
    mirror_builtin_memory: true
    dream: false
    dream_interval_hours: 24
    dream_min_idle_hours: 2
    dream_batch_size: 50
    dream_context_chars: 2000
    dream_patterns: false
    dream_strict_provenance: false
    dream_mask_secrets: true
    dream_pattern_min_episodes: 3
    dream_pattern_share: 0.15
    # project: project-a        # no default: a session has no project
```

An invalid value raises an error that names the setting, instead of silently falling back to a different store. Unknown keys in `config.yaml` are ignored.

**Booleans** accept `true`, `false`, `yes`, `no`, `on`, `off`, `1` and `0` (case-insensitive).

## Summary

| Setting | Default | Env variable | Group |
| --- | --- | --- | --- |
| [`snapshot_format`](#snapshot_format) | `parquet` | `RELATEDB_SNAPSHOT_FORMAT` | Storage |
| [`db_path`](#db_path) | `memory/` (`memory.rl` for `rl`) | `RELATEDB_DB_PATH` | Storage |
| [`embedding_model`](#embedding_model) | `BAAI/bge-small-en-v1.5` | `RELATEDB_EMBEDDING_MODEL` | Recall |
| [`prefetch_top_k`](#prefetch_top_k) | `8` | `RELATEDB_PREFETCH_TOP_K` | Recall |
| [`auto_extract`](#auto_extract) | `true` | `RELATEDB_AUTO_EXTRACT` | Recall |
| [`capture_min_chars`](#capture_min_chars) | `20` | `RELATEDB_CAPTURE_MIN_CHARS` | Capture |
| [`capture_ttl_days`](#capture_ttl_days) | `30` | `RELATEDB_CAPTURE_TTL_DAYS` | Capture |
| [`capture_close_on_promotion`](#capture_close_on_promotion) | `true` | `RELATEDB_CAPTURE_CLOSE_ON_PROMOTION` | Capture |
| [`capture_max_open`](#capture_max_open) | `2000` | `RELATEDB_CAPTURE_MAX_OPEN` | Capture |
| [`captured_share`](#captured_share) | `0.5` | `RELATEDB_CAPTURED_SHARE` | Recall |
| [`observation_share`](#observation_share) | `0.25` | `RELATEDB_OBSERVATION_SHARE` | Recall |
| [`dedupe`](#dedupe) | `true` | `RELATEDB_DEDUPE` | Recall |
| [`dedupe_threshold`](#dedupe_threshold) | `0.92` | `RELATEDB_DEDUPE_THRESHOLD` | Recall |
| [`mirror_builtin_memory`](#mirror_builtin_memory) | `true` | `RELATEDB_MIRROR_BUILTIN_MEMORY` | Memory writes |
| [`dream`](#dream) | `false` | `RELATEDB_DREAM` | Dream Mode |
| [`dream_interval_hours`](#dream_interval_hours) | `24` | `RELATEDB_DREAM_INTERVAL_HOURS` | Dream Mode |
| [`dream_min_idle_hours`](#dream_min_idle_hours) | `2` | `RELATEDB_DREAM_MIN_IDLE_HOURS` | Dream Mode |
| [`dream_batch_size`](#dream_batch_size) | `50` | `RELATEDB_DREAM_BATCH_SIZE` | Dream Mode |
| [`dream_fallback`](#dream_fallback) | `allow` | `RELATEDB_DREAM_FALLBACK` | Dream Mode |
| [`dream_context_chars`](#dream_context_chars) | `2000` | `RELATEDB_DREAM_CONTEXT_CHARS` | Dream Mode |
| [`dream_patterns`](#dream_patterns) | `false` | `RELATEDB_DREAM_PATTERNS` | Dream Mode |
| [`dream_mask_secrets`](#dream_mask_secrets) | `true` | `RELATEDB_DREAM_MASK_SECRETS` | Dream Mode |
| [`dream_strict_provenance`](#dream_strict_provenance) | `false` | `RELATEDB_DREAM_STRICT_PROVENANCE` | Dream Mode |
| [`dream_pattern_min_episodes`](#dream_pattern_min_episodes) | `3` | `RELATEDB_DREAM_PATTERN_MIN_EPISODES` | Dream Mode |
| [`dream_pattern_share`](#dream_pattern_share) | `0.15` | `RELATEDB_DREAM_PATTERN_SHARE` | Dream Mode |
| [`project`](#project) | none | `RELATEDB_PROJECT` | Dream Mode |

## Storage

### `snapshot_format`

How the store is persisted. One of:

- `parquet`: a directory of Parquet files. Compact.
- `json`: a directory of JSON files. Diffable in git (see [Keeping memory in git](README.md#keeping-memory-in-git)).
- `rl`: a single `memory.rl` file.

### `db_path`

Where the store lives. Relative paths resolve against the profile's `hermes_home`; `~` is expanded. The path must match the format:

- `parquet` and `json`: a directory. A path ending in `.rl`, or an existing file, is rejected.
- `rl`: a file ending in `.rl`. A path ending in a slash, or an existing directory, is rejected.

When unset, the store is `<hermes_home>/memory/` for `parquet` and `json`, and `<hermes_home>/memory.rl` for `rl`. Changing the format or path points the provider at a different store; it does not convert the old one.

## Recall

### `embedding_model`

The [`fastembed`](https://github.com/qdrant/fastembed) model used for local vector recall, computed on your CPU. Must not be empty. A store is bound to one vector dimension (384 for the default), so keep the same dimension for an existing store, or re-embed it with `tools/migrate_embeddings.py` (see [Upgrading and re-embedding existing stores](README.md#upgrading-and-re-embedding-existing-stores)).

### `prefetch_top_k`

How many facts are added to context before each turn. A positive integer.

### `auto_extract`

Capture conversation turns in the background: each non-trivial primary turn becomes an episode and a captured fact holding what the user said. Capture does not extract meaning; Dream Mode derives typed facts from the episodes. Set to `false` to record only what is written deliberately (`relatedb_remember`, built-in memory writes). The `capture_*` settings below filter and prune what this records (ADR-0024).

### `capture_min_chars`

A turn whose stripped user text is shorter than this many characters creates no episode and no captured fact. A whole number from 0; `0` switches the length rule off. Independent of this setting, a turn that recall treats as trivial ("ok", "thanks", "got it") and a slash command are never captured, and an exact repeat (case and whitespace ignored) of an open captured fact of the same session keeps its episode but adds no second fact. Before Hermes compresses context, each user message of the range that passes the same rules becomes a captured fact. Use `relatedb_remember` for a short statement you want kept.

### `capture_ttl_days`

Close captured facts older than this many days. A whole number from 0; `0` never closes by age. Closing sets `validTo` and `closedAt` and deletes nothing: the fact and its episode stay, and `relatedb_as_of` still returns the fact for the time before. Pruning runs when a primary session first opens its store, at most once a day, and with `hermes relatedb-memory prune`; it needs no Dream Mode. `hermes relatedb-memory prune --dry-run` prints the facts that would be closed, each with its reason (`age`, `promoted` or `cap`), through a read-only connection and writes nothing.

### `capture_close_on_promotion`

Close a captured fact once Dream Mode has derived a fact (an observation, decision or pattern) that cites its episode or the fact itself. The derived fact carries the content with better typing and provenance. Takes effect only with `dream` on and only while the derived fact is open. Default `true`.

### `capture_max_open`

Keep at most this many captured facts open, closing the oldest first, after age and promotion have been applied. A whole number from 0; `0` turns the cap off. A closed fact also leaves its near-duplicate cluster, so `seen=N` stays correct.

### `captured_share`

The largest share of the recalled facts that *captured* facts may fill. A number from 0 to 1.

Each fact has an `origin`. Captured facts come from `turn` and `pre_compress`; deliberate facts come from `remember`, `memory_write` and `correction` (an explicit user correction, ADR-0012). Deliberate facts are always eligible; captured facts fill at most `captured_share` of `prefetch_top_k`. `0` excludes captured facts from recall, `1` removes the cap.

### `observation_share`

The largest share of the recalled facts that Dream Mode *observations* may fill. A number from 0 to 1.

An observation is a typed fact derived from captured episodes (`origin` `dream`, ADR-0011). It is recalled after the other facts, within the room they leave, and fills at most `observation_share` of `prefetch_top_k` (at least one when the share is above 0). `0` excludes observations from recall. Recall prints each one with `kind=`, `speaker=` and `support=`, and lists the user's own observations ahead of the assistant's. Without observations in the store (Dream Mode off, or nothing derived yet) recall is unchanged.

### `dedupe`

Flag near-duplicate facts on write, linking them with `DUPLICATE_OF` edges, and return one hit per duplicate cluster in recall, annotated `seen=N` (the number of distinct supporting episodes). `false` restores plain recall.

To link duplicates in a store that predates this setting, run `hermes relatedb-memory dedupe`. Add `--dry-run` to list the proposed links without writing. The pass is idempotent.

### `dedupe_threshold`

The cosine similarity at or above which two facts count as duplicates. A number from 0 to 1. Lower values merge more. Facts in different explicit slots are never merged.

## Memory writes

### `mirror_builtin_memory`

Whether writes made with Hermes's built-in `memory` tool (`USER.md`, `MEMORY.md`) are mirrored into the graph, one fact per entry. The mirror is relatedb's view of what the model chose to remember with that tool. The hook handles only the tool's two targets, `memory` and `user`; it logs and ignores any other target.

**Why you might turn it off.** Hermes already injects both files into every session, so a mirrored entry mostly duplicates what the agent already sees, and the mirror is a second copy that can drift. Turn the setting off to avoid that.

**What you give up.** relatedb no longer sees `memory`-tool writes at all, so `relatedb_remember` becomes the only explicit write path. You also lose history and `relatedb_as_of` queries over built-in entries: with the mirror off, the graph does not record when an entry was added, changed or removed.

**Behaviour when `false`:**

- `add`, `replace`, `patch` and `remove` on the built-in targets (`user`, `memory`) write no fact, close no fact and do not call the embedder.
- Facts that were already mirrored stay in the store and in recall until forgotten. Switching the setting off does not delete them.
- Switching it back on mirrors only new writes. Entries written while it was off are not backfilled, so re-add any you want in the graph (for example with `relatedb_remember`).

With the default `true`, behaviour is unchanged.

## Examples

Disable the mirror for one run without editing `config.yaml`:

```sh
RELATEDB_MIRROR_BUILTIN_MEMORY=false hermes
```

A diffable store with a smaller recall budget:

```yaml
memory:
  relatedb-memory:
    snapshot_format: json
    db_path: ~/notes/agent-memory
    prefetch_top_k: 5
```

## Dashboard

The Hermes dashboard shows the same settings, defined in `config_schema.py`. A test keeps its defaults in sync with `relatedb_memory/config.py`.

## Dream Mode

Dream Mode consolidates captured episodes into reviewed facts and profile proposals with the Hermes plugin LLM (auxiliary task `relatedb_consolidation`). It is off by default; with `dream` false, capture and recall behave exactly as without it and nothing registers or calls a model. Each run is recorded as a `(:DreamRun)` node. `hermes relatedb-memory dream` runs it once, `--dry-run` calls the model and applies nothing (the call can incur charges), `--status` reads only. A run against a store that another run holds is refused with "store is busy". See ADR-0009.

Review what Dream Mode leaves for a person with `hermes relatedb-memory proposals` (`list`, `approve`, `reject`, `reassign`, `approve-episode`; ADR-0023): pending `USER.md` profile proposals and, with [`dream_strict_provenance`](#dream_strict_provenance), held-back decisions. It needs no running gateway and calls no model; `--json` gives stable output and `--show-decision` reveals a held-back item's proposed text. Nothing reaches `USER.md` until a proposal is approved; a rejected one is kept with status `rejected`, writes nothing and is not proposed again.

Corrections and safe apply (ADR-0012). The agent records an explicit correction with `relatedb_correct(slot, text)`; it takes effect at once and the old version is kept, closed. Dream proposals may be `fact`, `correction` (`corrects`: fact ids, `certainty`: `clear` or `ambiguous`) or `profile`. The store keeps a revision counter, and a run records the revision it read. A proposal whose slot or facts changed during the run is rejected as `stale_revision`, the checkpoint stays before the episodes it cites, and the next run re-evaluates it; a proposal for a slot whose open fact is an explicit correction is rejected as `contradicts_explicit_correction`. Other rejection reasons are `source_missing`, `source_closed` and `already_covered`. An ambiguous correction writes its statement in its own slot and links the two facts with a `CONFLICTS_WITH` edge; both stay open and recall marks both `conflict`. A run given a memory provider writes through that provider's store and opens no other handle. `dream --rollback <run id>` closes every open fact that run derived and removes the conflict edges it made; it reopens nothing, deletes nothing and keeps a newer explicit correction. A slot left without an open fact reads `No confirmed decision` in recall, and `relatedb_as_of` still shows the older text. The run record gets `rolledBackAt`.

Dream Mode never uses the chat model by default. Choose its model in the Hermes `config.yaml`, under the auxiliary slot it registers:

```yaml
auxiliary:
  relatedb_consolidation:
    provider: openrouter        # any Hermes provider, local or cloud
    model: some/model
    # base_url, api_key or key_env: required for `custom` and `openrouter`
    # fallback_chain: [{provider: ..., model: ...}]   # optional
```

#### Recommended model and zero data retention

The spike in [docs/dream-model-comparison.md](docs/dream-model-comparison.md) (#158) compared `mistralai/mistral-5-nano`, `mistralai/mistral-5-flash` and `openai/gpt-6-luna` over OpenRouter. Its recommendation for the `relatedb_consolidation` slot is **`mistralai/mistral-5-nano`**, with `mistralai/mistral-5-flash` as the alternative if you want a margin (it tied nano on every measure at about twice the cost). `gpt-6-luna` was not recommended.

Zero data retention (ZDR) is a property of the endpoint that serves the request, not of the model. On OpenRouter the default Mistral endpoint (`mistral/contributor`) is **not** ZDR; only `mistral/zdr` is, at about 25 percent higher price. Without forcing ZDR in the request, a Dream call may be served by a non-ZDR endpoint. To force it, pass the OpenRouter provider preferences through `extra_body`:

```yaml
auxiliary:
  relatedb_consolidation:
    provider: openrouter
    model: mistralai/mistral-5-nano
    base_url: https://openrouter.ai/api/v1
    key_env: OPENROUTER_API_KEY
    extra_body:
      provider:
        zdr: true
        allow_fallbacks: false
```

Limits of this advice:

- Data retention is yours to configure and check. The plugin works with any provider Hermes supports, so it does not set, check or report `extra_body` or retention, and neither `dream --status` nor the route checks of ADR-0010 and ADR-0016 look at it; omitting it gives no warning. A strict run (`dream_fallback: refuse`) guards against fallback to another model, not against retention. The only routing promise the plugin makes is to try not to fall back to another provider or model slot. A real Hermes v1.0.0 accepted this `extra_body` and completed a Dream dry run with it (#161, [spike](docs/dream-zdr-through-hermes.md)); which endpoint served the call was not checked, so confirm it in your provider's activity log. The OpenRouter account-level ZDR setting is an alternative that was not checked.
- A Hermes `fallback_chain` or main-model fallback can still send excerpts elsewhere; set [`dream_fallback`](#dream_fallback) to `refuse` (ADR-0016).
- What was evaluated: the pattern pass (ADR-0014) and the consolidation pass (ADR-0009), on 20 small synthetic fixtures, 3 repeats, as dry runs with the model call made outside the Hermes `ctx.llm` facade. The fixtures were saturated, so they show that none of the models is unfit, not that nano beats flash.
- What was not evaluated: observation extraction (ADR-0011) and scoped decisions (ADR-0013); no model is recommended for them. Store-level effects (supersession, retirement of stored facts, stale revisions) were skipped by the dry runs.
- The evaluation ran before the lifecycle input included open stored facts (#163, ADR-0025, Proposed), so the models were not re-run on that input. In the evaluated input the models never saw stored fact ids, so their correction proposals could not be assessed.

A run, a dry run and the scheduled task refuse before any model call, and record a `refused` `(:DreamRun)`, when the slot has no provider, no model, or is `auto`, or when a `custom` or `openrouter` provider has no `base_url` or credential (Hermes would otherwise answer with the chat model). `dream --status` shows the slot, the resolved provider and model and the configured `fallback_chain` without calling anything. On a timeout, rate limit or server error Hermes may still fall back to the `fallback_chain` or to the chat model, unless [`dream_fallback`](#dream_fallback) is `refuse`; the run report warns about that, and a run answered by a fallback records the answering `provider` and `model`, `fellBack` and the `intendedModel`. `dream` also takes `--path` (store), `--limit` (episodes per batch), `--timeout` (seconds per model attempt) and `--retries` (plugin retries of a transient failure on top of the Hermes `auxiliary.transient_retries`, default 0). See ADR-0010.

#### Dry runs, the model gate and the `custom` label (#122)

- **Manual runs.** `hermes relatedb-memory dream [--task scoped|maintenance|patterns] [--dry-run]` runs the scheduled task of that name through the code the idle task runs (`dream.run_task`); with no `--task` it runs the scoped task `relatedb-dream`, so `dream --dry-run` rehearses what the scheduler runs. A task that is switched off (`dream_patterns`, the maintenance switches) refuses with exit 1. `--task lifecycle` runs the older ADR-0009 pass. `--limit` and `--timeout` apply to every task; `--retries` only to `lifecycle`.
- **Manual dry run.** `hermes relatedb-memory dream --dry-run` works from the CLI. Hermes v1.0.0 passes the command handler only the parsed arguments, so the plugin builds the plugin context itself (`plugins.memory._ProviderCollector("relatedb-memory")._plugin_context()`), the same one that backs `ctx.llm` in a session. This needs the CLI to run in the Hermes Python environment, which `hermes` does. If the context cannot be built the command exits 1 and says so. `--dry-run` calls the model once and writes no fact, observation, proposal or checkpoint; it records a `(:DreamRun)` with `dryRun` true. It does not need a session.
- **Idle-task dry run.** Set `RELATEDB_DREAM_DRY_RUN=1` (also `true`, `yes`, `on`) in the environment of the Hermes process. The scoped task `relatedb-dream` and the maintenance task `relatedb-dream-maintenance` then call the model and record a `(:DreamRun)` with `dryRun` true, but write no fact, observation, profile proposal, held-back item or episode checkpoint, whatever `dream_maintenance_apply` says. The run report lists what would be written with `result` `would_create`. The pattern task `relatedb-dream-patterns` dry-runs as well: it calls the model, records a `(:DreamRun)` with `dryRun` true, and writes, closes and refreshes no pattern; its report lists `would_create`, `would_update` and `would_close`. The variable is read at each run. Unset it to write again; the episodes a dry run read are still pending.
- **`plugins.entries.<plugin_id>.llm.*` gate.** Hermes denies provider and model overrides, and routing through built-in auxiliary tasks, unless `plugins.entries.<plugin_id>.llm.allow_provider_override`, `allow_model_override` or `allow_task_override` is true (fail-closed). Dream Mode sends no `provider` or `model` override and routes only through `relatedb_consolidation`, a slot the plugin registers itself with `ctx.register_auxiliary_task`, which Hermes always allows. So no `plugins.entries` entry is needed; choose the model under `auxiliary.relatedb_consolidation` as above. Only add `plugins.entries.relatedb-memory.llm.allow_*_override: true` if you change the plugin to pass an override.
- **Plugin id.** The id in `plugins.entries.<plugin_id>` is the one the `PluginContext` is built with: the manifest name Hermes gives the memory provider, which is its plugin directory name, `relatedb-memory` (the `name` in `plugin.yaml` is the same). Rename the directory and the id, and so the config key, follows it.
- **`provider: custom` in `dream --status`.** Hermes resolves an auxiliary slot that sets `base_url` to the provider `custom`, whatever `provider` says, so `route.provider` shows `custom` for a slot configured with `provider: openrouter` and a `base_url`. Nothing is lost: the request still goes to that `base_url`. `--status` now also shows `configured_provider` (what `config.yaml` says) and a `provider_note` when the two differ.

### `dream`

Turns Dream Mode on. A boolean.

### `dream_interval_hours`

Hours between scheduled runs. A positive number. Hermes enforces its own minimum of 1.

### `dream_min_idle_hours`

Hours Hermes must have been idle before a scheduled run starts. A number, 0 or more.

### `dream_batch_size`

The most episodes one run reads, oldest first after the apply checkpoint. A positive integer. One model call is made per run, so a backlog drains over several runs.

### `dream_fallback`

What Dream Mode does when its model fails. One of:

- `allow` (default): Hermes may fall back to the slot's `fallback_chain` or to the chat model, which then receives the excerpts and may incur cost. The fallback is shown beforehand and recorded afterwards, as described above (ADR-0010).
- `refuse`: strict route mode. The excerpts reach only the model chosen for `auxiliary.relatedb_consolidation`, or the run fails (ADR-0016).

With `refuse`:

- A run, a dry run and the scheduled task refuse before any model call, and record a `refused` `(:DreamRun)` with `reason` `fallback_configured`, while `auxiliary.relatedb_consolidation.fallback_chain` is not empty. Remove the chain or switch back to `allow`.
- Hermes v1.0.0 always falls back from a failing slot model to the chat model. The plugin prevents that with a guard on the Hermes `transform_api_error_classification` hook that declines fallback for Dream calls only; every other call, including the chat loop, is untouched. Before each run a self-test asks Hermes to classify a synthetic server error inside a Dream call and requires the guard's verdict. Once Hermes offers a per-task `allow_main_fallback: false` (NousResearch/hermes-agent#40565) and the slot sets it, the plugin relies on that instead. When neither is in place (Hermes is not importable, it runs in safe-worker mode, or another plugin's hook overrides the guard), the run refuses with `reason` `no_guarantee` and a message that names the slot and the cause.
- A failing slot model still gets the Hermes same-model retries (`auxiliary.transient_retries`) and the plugin's `--retries`. If those fail, the run fails, nothing is applied and the checkpoint does not move.
- After the call, the plugin compares the model that answered (`result.provider`, `result.model`) and every request Hermes reported through `pre_auxiliary_call` (provider, model, base URL) with the slot. A difference discards the result, records a `failed` run with `reason` `route_violated`, and reports a possible leak. The base URL is compared only when the slot sets one.
- `dream --status` shows `fallback_mode` and `guarantee` (`upstream_opt_out`, `guard` or `none`, with `guarantee_detail` for `none`), and `last_run.reason`.

Limits: the guard relies on Hermes hook behaviour that is not a documented API, and was checked against Hermes v1.0.0 and the synchronous `complete_structured` path that Dream Mode uses. Hermes fires `pre_auxiliary_call` only for relayed calls, so a missing request record is not proof that nothing else was called.
### `dream_context_chars`

The most characters (Unicode code points) of the maintained Dream context per scope, as returned by the provider's `dream_context()`, which `system_prompt_block()` gives every new session that has Dream Mode on and a project scope. A positive integer. Over budget, the entries whose newest of `validFrom` and last recall is oldest are dropped first; the facts stay in the store (ADR-0013).

### `project`

The project scope of this profile's sessions. A short name without `/`. Dream Mode decisions are stored in `dream/<scope>/<topic>` and recalled only in their own project; a session with no project sees no project decision, and an approved personal preference (`USER.md`) in every scope. The scope comes only from explicit configuration: the `project=` argument a caller passes to `initialize`, otherwise this setting. Hermes' `agent_workspace` is never used. A decision the model proposes with no project is rejected (`scope_missing`) and recorded in the run history. By default the project the model names is trusted; [`dream_strict_provenance`](#dream_strict_provenance) checks it against the episode's project. A command to move a decision between scopes is a follow-up (ADR-0013).

### `dream_mask_secrets`

On by default (ADR-0020). Before any Dream Mode model call, the `text` of each episode, observation or fact in the input is scanned for common secret formats and the match is replaced with `[MASKED]` in the copy sent to the model: private key blocks, JSON web tokens, well-known key prefixes (`sk-`, `ghp_`, `github_pat_`, `xox*-`, `glpat-`, `hf_`, `AKIA`, `AIza`, Stripe keys), `Bearer` tokens, and the value of a `password`, `secret`, `token`, `api_key` or similar assignment. Stored episodes are never changed. Each `DreamRun` records `maskedItems`, the number of input items in which something was masked (`0` when masking is off). Masking covers known formats and is no guarantee. Set it to `false` only when the consolidation model is fully trusted.

### `dream_strict_provenance`

Strict provenance for project decisions (ADR-0018), off by default; off keeps ADR-0013 exactly, including trusting the project the model names. With it on, the scoped pass stores a `decision` only when the project the model names equals the project recorded on the episodes it read (`Episode.project`, the session's project, ADR-0013 scope source). Because the model cites no single episode, a batch whose episodes do not all share the named project holds the decision back. A decision with no named project is still rejected (`scope_missing`) first; `preference` observations are unaffected. Pattern inference (ADR-0014) follows the same rule: a pattern's scope is derived from the projects of the source episodes behind its evidence, not from the model. One project gives that project's pattern, no project at all gives a personal one, and evidence spanning several projects (or a project and none) is rejected as `scope_unverified`. A scoped pattern is retired only by an explicit statement recorded in the same project (`statement_out_of_scope` otherwise).

`dream_proposals()` lists held-back decisions beside the `USER.md` proposals, with `target` `None`, `reason` `scope_unverified`, the proposed text in `decision` and a `text` label that does not repeat it. A held-back decision has the reason `scope_unverified` and a cause (`no_project` or `project_mismatch`). It is never stored as a fact, so no session recalls it, `USER.md` is never proposed from it and `dream_context()` never counts it. It is kept as a review item and listed in the run's `heldBack`. A user resolves it through the provider, never an agent tool: `approve_held_back(id)` stores it in the project the model named, `reassign_held_back(id, project)` in any valid scope, `reject_held_back(id)` discards it, and `approve_held_back_episode(episode_id)` approves every pending item of one source episode. Confirming an item resolves older pending items of the same slot as `superseded`; every action is recorded as a `DreamRun` of mode `review`. Turning the setting off leaves pending items reviewable.

### `dream_patterns`

Pattern inference (ADR-0014), a separate opt-in from `dream`; it needs `dream` and is off by default because a pattern is the most speculative output of Dream Mode and costs one more model call per run. With `dream` and `dream_patterns` on, a second idle task, `relatedb-dream-patterns`, looks for tendencies that recur across several conversations, using the same model slot (`auxiliary.relatedb_consolidation`) and the same route rules as the other Dream passes. With it off no pattern task is registered, no pattern call is made, observation extraction continues, and recall shows no pattern.

A pattern is a guess. Recall shows it only as `Inference (not confirmed, N sources): <text>`; it is never written to `USER.md`, never proposed, never in the system prompt, and an explicit statement that contradicts it retires it (it is closed, not deleted, and stays readable through `relatedb_as_of`). A project pattern (`pattern/<scope>/<topic>`) is recalled only in its own project; version 1 trusts the scope the model names (#68). A pattern whose text starts with an imperative verb or states a rule with "always" or "never" is rejected (`imperative_text`) and listed in the run's `rejected`.

### `dream_maintenance_observations`, `dream_maintenance_corrections`, `dream_maintenance_apply`

Switches of the maintenance task `relatedb-dream-maintenance` (ADR-0017), which runs after `dream` is on, next to the scoped task `relatedb-dream`. Booleans, all default `true`; env `RELATEDB_DREAM_MAINTENANCE_OBSERVATIONS`, `RELATEDB_DREAM_MAINTENANCE_CORRECTIONS`, `RELATEDB_DREAM_MAINTENANCE_APPLY`. The steps run in a fixed order: derive typed observations (ADR-0011; the same route refusal and strict checks as `dream`, one DreamRun per run, visible to the pattern task), propose facts, corrections and profile entries, then apply the ones that pass the revision check. `apply` needs `corrections`: the opposite combination is rejected when the config loads. With `apply` off the task makes the model call and records the run, but applies nothing. The task is registered only with `dream` on and at least one switch on. A failed step is recorded and the later steps still run. Its runs have `mode` `maintenance`, and `dream --rollback <run-id>` reverts them like any other run, including the typed observations a derivation run stored (they carry its `runId`; a rolled-back observation is no longer read by pattern runs).

### `dream_pattern_min_episodes`

The fewest distinct original source episodes that must support a pattern. A positive integer, default `3`. Several observations from one episode count once, and a summary episode that `SUMMARISES` other episodes counts as those episodes, never as another one. A pattern that falls below the minimum because its supporting observations were superseded is closed at the start of the next pass.

### `dream_pattern_share`

The largest share of `prefetch_top_k` that inferred patterns may fill in recall, a number from 0 to 1, default `0.15` (at least one when above 0). Patterns come after the other facts, so they cannot crowd out deliberate facts. `0` excludes them.
