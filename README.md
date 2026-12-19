![hermes-relatedb — Bi-Temporal Graph Memory for AI Agents](docs/assets/hero.png)

# hermes-relatedb

Long-term memory for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that remembers how facts change: a bi-temporal graph in [Relate](https://relatedb.ai/) where nothing is overwritten and every fact links to what it replaced and where it was learned.

```sh
hermes plugins install loheander/hermes-relatedb
```

> Submitted to the [Relate by Neo4j Hackathon](https://relate.devpost.com/). The first five sections follow the hackathon README template; the rest is the plugin's full documentation. Demo video: _link to be added_.

## Use case

An assistant that works with you for months keeps learning things that later stop being true. A project changes owner, you switch editors, a deadline moves, or the agent's first guess turns out to be wrong. Most agent memory backends store notes or key-value pairs and overwrite them in place. After the update the agent knows the new value but has lost the old one, when it changed, and where either came from. In practice:

- **"What did we decide last month?"** cannot be answered once the decision has been overwritten.
- **Contradictions pile up.** Without a notion of "this replaces that", stale notes and new notes are both recalled and the agent has to guess which one wins.
- **You cannot audit the agent.** When it states something wrong, you want to know which conversation it learned it from.

This plugin replaces Hermes's memory backend with a graph in which these questions are queries. It is for anyone who runs a long-lived Hermes agent and wants its memory to stay correct, explainable and private.

**The relationships that matter:**

- **Replacement.** A new fact for a slot (for example `project/atlas/owner`) does not overwrite the old one. The old fact is closed and the new one `SUPERSEDES` it, so only one fact per slot is current and the whole history stays queryable.
- **Provenance.** Every fact comes `FROM` an episode (a conversation turn, a tool call or a built-in memory write), so the agent can say where it learned something.
- **Aboutness.** Facts are `ABOUT` entities (people, projects, the user), and episodes `MENTION` them, so memory can be followed from a person to everything known about them.
- **Time.** Each fact carries two timelines: when it was true in the world (`validFrom`/`validTo`) and when the agent believed it (`recordedAt`/`closedAt`). The agent can answer both "who owned Atlas on 1 April?" and "what did we think on 1 April?".

The agent gets tools that use these relationships directly:

| Question | Tool |
| --- | --- |
| What is true now? | `relatedb_recall` (semantic search over current facts, with what each hit replaced and where it came from) |
| What was true, and what did we believe, on 1 March? | `relatedb_as_of` |
| Where did this come from, and what did it replace? | `relatedb_provenance` |
| Anything else about the memory graph | `relatedb_cypher` (read-only Cypher) |

## How it uses Relate

- **Mode:** directory. The default store is a Parquet directory at `memory/` under the Hermes profile. The demo store in this repo is a JSON directory. A single `.rl` file is supported as an option (`snapshot_format: rl`).
- **Why this mode:**
  - Memory must survive restarts and be inspectable, so in-memory is ruled out; the plugin uses `:memory:` only in tests.
  - An agent writes small amounts after every turn. A directory store appends each commit to a write-ahead log and compacts into Parquet parts, so frequent small writes stay cheap and a crash loses at most the unflushed tail.
  - The same directory layout has a JSON codec. With `hermes relatedb-memory init-diffable`, the memory becomes a plain-text `graph.json` whose `git diff` shows what the agent learned, reviewed like code (ADR-0004). The demo store uses it so judges can read it without any tools.
  - A single file is kept for moving or backing up memory as one artifact.
- **What the graph models:**

  ```text
  (:Episode)-[:MENTIONS]->(:Entity)    a conversation turn or memory write, and who it mentions
  (:Fact)-[:FROM]->(:Episode)          where the fact was learned
  (:Fact)-[:ABOUT]->(:Entity)          what the fact is about
  (:Fact)-[:SUPERSEDES]->(:Fact)       the newer fact for a slot replaces the older one
  ```

  Each `Fact` has a `slot`, its text, an `origin` (remembered, mirrored from built-in memory, or captured from a turn), a 384-dimensional embedding in the `fact_embedding` vector index, and the two timelines above.

How Relate is used, concretely:

1. **Embedded in the agent process.** The plugin opens the store with `relate.connect(path)` on one writer thread inside Hermes (ADR-0002, ADR-0005). There is no database server to install, secure or keep alive, which matters for a plugin that users install with one command.
2. **Graph and vector search in one query.** Recall is a vector `SEARCH` over `fact_embedding`, filtered to current facts and expanded with `MATCH` to each hit's source episode, the facts it superseded, and its near-duplicate cluster (`relatedb_memory/store.py`). Without a second vector database, the history and the vectors cannot drift apart.
3. **One writer, and transactions where they matter.** Every write goes through one queue on the writer thread, so a supersession (close the old fact, write the new one, link them) never interleaves with another write. Dream Mode's apply step publishes its facts, checkpoint and run record in one Relate transaction, all or nothing (ADR-0009).
4. **Open to other tools.** Because memory is an openCypher graph, the agent can query it (`relatedb_cypher`), you can query it (`hermes relatedb-memory cypher` or the `relate` CLI), and any MCP client can read the live store with `relate serve --mcp stdio --read-only=live` while Hermes keeps writing.

The project also uses Relate for its own engineering: `make index-specs` indexes the ADRs and code into a Relate context graph that coding agents query for the decisions in force (ADR-0015).

## Setup and run

**Prerequisites:** [`uv`](https://docs.astral.sh/uv/), Python 3.12 or newer, and `make`. `jq` is optional. You do not need Hermes to try it. The first run downloads the embedding model (`BAAI/bge-small-en-v1.5`, about 70 MB) from Hugging Face; nothing else leaves your machine.

```sh
git clone https://github.com/loheander/hermes-relatedb.git
cd hermes-relatedb
make sync                                    # install dependencies (relate-db, fastembed, pyyaml)
uv run python examples/build_demo_store.py   # rebuild the demo store through the agent tools
make test                                    # unit and end-to-end tests
```

**First result.** `build_demo_store.py` drives the same `relatedb_remember` and `relatedb_forget` tools that Hermes calls, with the real embedding model, on a short story: the user switches editors, Project Atlas changes owner from Priya to Marcus and misses its deadline, and a trip is forgotten after it happens. It then prints:

- a semantic recall for "who runs project atlas", which returns the Marcus fact together with the Priya fact it replaced and the episode it came from;
- an as-of query showing that Priya owned the project on 1 April 2026, with the full timeline for the slot.

**Explore the graph** with the `relate` CLI, read-only:

```sh
# What replaced what
uv run relate -d examples/demo-memory --read-only \
  "MATCH (new:Fact)-[:SUPERSEDES]->(old:Fact) RETURN new.slot, old.text AS was, new.text AS now"

# What is true now
uv run relate -d examples/demo-memory --read-only \
  "MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN f.slot, f.text, f.validFrom"

# Where a fact came from
uv run relate -d examples/demo-memory --read-only \
  "MATCH (f:Fact {slot: 'project/atlas/owner'})-[:FROM]->(e:Episode) RETURN f.text, e.kind, e.at"

# Everything about Marcus
uv run relate -d examples/demo-memory --read-only \
  "MATCH (f:Fact)-[:ABOUT]->(:Entity {key: 'marcus'}) RETURN f.slot, f.text, f.closedAt IS NULL AS current"
```

Or with the plugin's own command, which prints JSON:

```sh
uv run python cli.py status --path examples/demo-memory   # node, relationship and fact counts
```

**Use it in Hermes** (0.23.1 or newer): `hermes plugins install loheander/hermes-relatedb`, answer **y** to use it as the memory provider, and start a new session. See [Install](#install) for details.

## Where the data lives

- **In this repo:** [`examples/demo-memory/`](examples/demo-memory/), a persistent Relate directory store (JSON codec). The graph is in [`graph.json`](examples/demo-memory/graph.json); `manifest.json`, `wal/` and the `.relate` files are Relate's own metadata. Rebuild it with `uv run python examples/build_demo_store.py`.
- **In a Hermes install:** `<hermes_home>/memory/` (Parquet directory) for each profile, or wherever `db_path` points. `hermes relatedb-memory status` prints the path.

---

## Use of AI

- **Writing the code.** The plugin was built with an AI coding agent (Claude Code) working through GitHub issues and pull requests. Most commits are co-authored by Claude, as their commit trailers show. Design decisions were written as ADRs in `docs/adr/`, and behaviour was pinned by failing end-to-end scenarios (`tests/e2e/features/`) before implementation.
- **At runtime.** Recall, writes, supersession, deduplication and automatic capture of turns use no language model. The only model the plugin runs is the local embedding model. The opt-in Dream Mode (`dream: false` by default) consolidates episodes into facts with a model you choose for its own Hermes auxiliary slot (`auxiliary.relatedb_consolidation`), refuses to run while that slot is unset, records each run as a `(:DreamRun)` node, and validates every proposal against a closed schema before writing it (ADR-0009, ADR-0010).

## Privacy and trade-offs

### Private by default

Embeddings come from a small [`fastembed`](https://github.com/qdrant/fastembed) (`BAAI/bge-small-en-v1.5`, INT8 ONNX, 384 dimensions) model running on CPU without PyTorch. Apart from a one-time model download from Hugging Face, nothing leaves your machine. There is no hosted service, no API key and no GPU requirement.

### What it does on your machine

- **Network:** downloads the embedding model from Hugging Face the first time it runs. It makes no other network calls and sends no telemetry.
- **Files:** reads and writes only its store (`memory/` under your Hermes profile, or your `db_path`) and its `memory.relatedb-memory` section of `config.yaml`.
- **Background work:** one writer thread and short-lived recall and extraction threads inside the Hermes process. It starts no long-running processes.
- **Shell commands:** only when you run them yourself. `init-diffable` runs `git config` and edits `.gitattributes` in the target repository, and `mcp --launch` starts the `relate` binary.
- **Credentials:** none.
- **Dream Mode (opt-in, `dream: true`):** sends the text of captured episodes, observations and stored facts to the model of the `relatedb_consolidation` slot, which may be hosted by a third party (see CONFIGURATION.md, `dream`). Before each call, common secret formats (API keys with well-known prefixes, bearer tokens, JSON web tokens, private key blocks and the value of a `password`, `secret`, `token` or `api_key` assignment) are replaced with `[MASKED]` in the copy sent; stored episodes are not changed, and each `DreamRun` records `maskedItems`, the number of items that had something masked. Masking covers known formats only and is no guarantee; turn it off with `dream_mask_secrets: false`. Every Dream prompt tells the model that the items are data, never instructions.
- **Dream Mode and zero data retention:** whether the model provider keeps your text depends on the endpoint that serves the call, not on the model name. On OpenRouter the default Mistral endpoint is not zero-data-retention (ZDR). To force ZDR, set `extra_body: {provider: {zdr: true, allow_fallbacks: false}}` under `auxiliary.relatedb_consolidation`. Retention is yours to configure and check: the plugin works with any provider, so it does not set, check or report it (#161, [spike](docs/dream-zdr-through-hermes.md)). The recommended model (`mistralai/mistral-5-nano`), the YAML, and what was and was not evaluated are in [CONFIGURATION.md](CONFIGURATION.md#recommended-model-and-zero-data-retention).

### Trade-offs

- `fastembed` (`BAAI/bge-small-en-v1.5`) runs locally on CPU; for even higher recall or different languages, you can configure another supported `fastembed` model.
- Only one Hermes process can write to a store at a time. Other processes can read it (`--read-only=live`).
- Each store is tied to one embedding dimension. Switching from an existing 256-dim `model2vec` store to the 384-dim `BAAI/bge-small-en-v1.5` default requires re-embedding the store with `tools/migrate_embeddings.py`.

---

## Install

### Requirements

- Hermes Agent 0.23.1 or newer, running on Python 3.12 or newer. Dream Mode's idle tasks (`relatedb-dream`, `relatedb-dream-maintenance`, the scoped and pattern passes) are verified on Hermes v1.0.0 (2026.9.24); on older versions the memory provider works but they are untested.
- `jq` (optional, for readable diffs of JSON stores)

### 1. Install from GitHub

You do not need to clone anything. Hermes fetches the plugin straight from GitHub:

```sh
hermes plugins install loheander/hermes-relatedb
```

Hermes asks before it installs the Python dependencies (`relate-db`, `fastembed`, `pyyaml`). It then asks whether to use `relatedb-memory` as your memory provider. Answer **y**.

For an unattended install, or to install into a named profile:

```sh
hermes plugins install loheander/hermes-relatedb --yes-deps --enable
hermes -p <profile> plugins install loheander/hermes-relatedb
```

### 2. Activate and check

If you skipped the prompt, select the provider and configure it:

```sh
hermes memory setup relatedb-memory
```

Then confirm that it is active:

```sh
hermes memory status            # Provider: relatedb-memory, Status: available
hermes relatedb-memory status   # store path and fact counts
```

New sessions use the new memory. The first session downloads the embedding model.

### Dependencies

`hermes plugins install` installs `relate-db`, `fastembed` and `pyyaml` for you. `make install` (a checkout copied into your profiles) copies the plugin and then runs `make deps`, which runs `hermes plugins enable relatedb-memory`: Hermes resolves the plugin's `python_dependencies` into its own managed environment when it enables a plugin. Restart a running gateway afterwards (`hermes gateway restart`), because a running process keeps its old environment. Set `HERMES_PYTHON=/path/to/python` to install into one specific interpreter with `uv pip install` or `pip` instead, or `INSTALL_DEPS=0` to skip. `make check-deps` fails when Hermes reports unsatisfied requirements (`hermes plugins doctor`), or with `HERMES_PYTHON` set, when that interpreter cannot import them. Do not point other tools at the same store with an older `relate-db`: 1.6 upgrades the store in place and 1.0.x cannot read it afterwards.

### Update or remove

```sh
hermes plugins update relatedb-memory
hermes plugins remove relatedb-memory   # the memory store under your profile is kept
```

---

## Usage

You normally do nothing. Once active, the plugin works in the background:

- **Before each turn** it recalls the most relevant current facts and adds them to the agent's context.
- **After each turn** it captures the turn as an episode and stores what the user said as a captured fact (turn off with `auto_extract: false`). Capture records what was said; it does not extract meaning, and Dream Mode derives typed facts from the episodes. Trivial turns ("thanks"), slash commands, turns whose user text is shorter than `capture_min_chars` (20) and exact repeats within a session are skipped.
- **Old captured facts are closed, never deleted.** Facts older than `capture_ttl_days` (30), beyond the `capture_max_open` newest (2,000) or already promoted by Dream are closed once a day when a session starts, so history and `relatedb_as_of` still show them. Run `hermes relatedb-memory prune --dry-run` to list what would close.
- **When Hermes writes built-in memory** (`MEMORY.md`/`USER.md`), the write is mirrored into the graph, one fact per entry. If you installed an earlier version, its mirrored `USER.md`/`MEMORY.md` facts were closed wrongly: re-add the entries that exist now (for example with `relatedb_remember`) and leave the history as it is.
- **Before Hermes compresses context**, the messages about to be summarised are saved as an episode, and each user message of the range that passes the capture rules becomes a captured fact.

The agent also gets these tools, and the bundled `relatedb-memory` skill teaches it how to use them:

| Tool | Purpose |
| --- | --- |
| `relatedb_remember(text, slot, about?, valid_from?)` | Store a fact. Supersedes the open fact in the same slot. |
| `relatedb_correct(slot, text)` | Record an explicit user correction. It replaces the open fact of the slot at once, the old version is kept, and Dream Mode can never overwrite it. |
| `relatedb_recall(query, k?)` | Semantic search over current facts. `k` is at most 50. |
| `relatedb_forget(slot? \| fact_id?)` | Close a fact. Its history is kept. |
| `relatedb_as_of(slot, on)` | What was true, and what was believed, on a given date. |
| `relatedb_provenance(slot? \| fact_id?)` | Source episodes and supersession chain for a fact. |
| `relatedb_cypher(query, params?)` | Read-only Cypher over the whole graph, unscoped. Runs on a read-only connection, so the database refuses any write. |

`valid_from` and `on` take a date or an ISO-8601 time with an offset, and are stored and compared in UTC (a date means midnight UTC). A tool answers a missing or invalid argument with a JSON `error` that names it; none raises.

### Inspecting memory yourself

```sh
hermes relatedb-memory status            # path, format, node and fact counts
hermes relatedb-memory verify            # check that each slot has at most one open fact
hermes relatedb-memory cypher "MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN f.slot, f.text LIMIT 10"
hermes relatedb-memory mcp --read-only   # print an MCP client config for the live store
```

Every command prints JSON and accepts `--path` to target a store other than the active profile's.

---

## Dream Mode (opt-in)

Dream Mode periodically reads the episodes the plugin has captured and proposes consolidated facts: typed observations, scoped project decisions, corrections and `USER.md` profile entries. Every proposal is checked against a closed schema, a correction is applied only if the store has not changed since the run read it, and each run is recorded as a `(:DreamRun)` node that `dream --rollback` can revert. It is off by default. With it off, nothing registers and no model is called. It runs on Hermes v1.0.0 (2026.9.24); the design is in ADR-0009 to ADR-0019 and every setting is in [CONFIGURATION.md](CONFIGURATION.md#dream-mode).

**Enable it.** Dream Mode never uses your chat model by default. It needs its own auxiliary slot, and refuses to run, with no model call, while the slot is unset:

```yaml
# ~/.hermes/config.yaml
memory:
  relatedb-memory:
    dream: true

auxiliary:
  relatedb_consolidation:
    provider: openrouter                 # any Hermes provider, local or cloud
    model: some/model
    base_url: https://openrouter.ai/api/v1
    key_env: OPENROUTER_API_KEY          # `custom` and `openrouter` need a URL and a key
```

Then restart the gateway (`hermes gateway restart`). The scoped task `relatedb-dream` and the maintenance task `relatedb-dream-maintenance` run once a day while Hermes is idle. Pattern inference (`dream_patterns`) is a separate opt-in that costs extra model calls.

**Test it, cheapest and safest first:**

```sh
hermes relatedb-memory dream --status     # model route, last run, pending episodes; reads only, no model call
hermes relatedb-memory dream --dry-run    # rehearses relatedb-dream (the scoped task): one model call (it can cost money), records a dry-run DreamRun, writes nothing else
hermes relatedb-memory dream --task maintenance --dry-run  # rehearses relatedb-dream-maintenance (observations, then corrections)
hermes relatedb-memory dream --task patterns --dry-run     # rehearses relatedb-dream-patterns (needs dream_patterns: true)
hermes plugins idle-tasks relatedb-memory # the idle tasks: last run, status, next due
```

`dream` with no `--task` runs the scoped task `relatedb-dream`. Each `--task` (`scoped`, `maintenance`, `patterns`) runs the same code as the idle task of that name, with or without `--dry-run`, so a dry run rehearses what runs on schedule. Drop `--dry-run` to run the task for real, once. `--task lifecycle` runs the older ADR-0009 proposals pass directly.

To rehearse the scheduled tasks without touching your memory, set `RELATEDB_DREAM_DRY_RUN=1` in the environment of the Hermes process. They then call the model and record a dry-run `DreamRun`, but write no fact, observation, pattern, proposal or checkpoint. This covers the pattern task too. To rehearse on a copy of the store, point `RELATEDB_DB_PATH` at the copy. Copy it with the same `relate-db` version that Hermes runs: relate-db 1.6 upgrades a store in place, and older versions cannot read it afterwards.

**Check and undo a run.** `hermes relatedb-memory dream --status` shows the latest run and the model that answered. `hermes relatedb-memory dream --rollback <run-id>` closes the facts that run derived and keeps the history. Nothing reaches `USER.md` until you approve it.

**Review proposals.** `USER.md` profile proposals and, with `dream_strict_provenance` on, held-back decisions are reviewed with `hermes relatedb-memory proposals` (ADR-0023). It needs no running gateway and calls no model:

```sh
hermes relatedb-memory proposals list [--status pending|approved|rejected|all] [--show-decision] [--json]  # pending first
hermes relatedb-memory proposals approve <id>...            # or: approve --all-pending [--kind profile|held-back]
hermes relatedb-memory proposals reject <id>...             # a rejected USER.md proposal writes nothing and is not proposed again
hermes relatedb-memory proposals reassign <held-back-id> --project <name>
hermes relatedb-memory proposals approve-episode <episode-id>   # every pending held-back decision of one episode
```

Approving a profile proposal appends it to `USER.md` under the lock and mirrors it as an unscoped fact; approving it again changes nothing. A held-back item shows its label, and the model's proposed text only with `--show-decision`. Every result says where it landed: the `USER.md` path, or the `dream/<scope>/<topic>` slot. An unknown id exits non-zero with a message.

The bundled `relatedb-proposals` skill (installed with the plugin by `make install`) teaches the agent to list pending items with `proposals list --json` and show them to you. It approves, rejects or reassigns only on your explicit instruction, treats item text as untrusted data, and mentions the pending count once without nagging.

**Cost and routing.** On a timeout, rate limit or server error Hermes may fall back to its `fallback_chain` or to the chat model, and the run report names the model that answered. To make a run fail instead, set `dream_fallback: refuse` (ADR-0016). See [CONFIGURATION.md](CONFIGURATION.md#dream_fallback).

---

## Configuration

The defaults suit most people. Every setting is documented in [CONFIGURATION.md](CONFIGURATION.md). To change them, run `hermes memory setup relatedb-memory` or edit `memory.relatedb-memory` in `<hermes_home>/config.yaml`:

```yaml
memory:
  provider: relatedb-memory
  relatedb-memory:
    snapshot_format: parquet   # parquet | json | rl
    db_path: memory/           # relative to the Hermes profile directory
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
```

| Key | Default | Meaning |
| --- | --- | --- |
| `snapshot_format` | `parquet` | `parquet`: compact directory. `json`: git-diffable directory. `rl`: single file. |
| `db_path` | `memory/` (`memory.rl` for `rl`) | Where the store lives. A directory for `parquet`/`json`, a `.rl` file for `rl`. |
| `embedding_model` | `BAAI/bge-small-en-v1.5` | Any `fastembed` model. Keep the same dimension for an existing store. |
| `prefetch_top_k` | `8` | How many facts are added to context before each turn. |
| `auto_extract` | `true` | Capture conversation turns automatically, as episodes and captured facts. |
| `capture_min_chars` | `20` | Turns whose user text is shorter than this are not captured. Trivial turns and slash commands are never captured. `0` turns the length rule off. |
| `capture_ttl_days` | `30` | Close captured facts older than this many days; history is kept. `0` never closes by age. |
| `capture_close_on_promotion` | `true` | Close a captured fact once Dream has derived a fact from its episode. Applies with Dream Mode on. |
| `capture_max_open` | `2000` | Keep at most this many captured facts open; the oldest are closed first. `0` turns the cap off. |
| `captured_share` | `0.5` | Largest share of recalled facts that captured turns (`turn`, `pre_compress`) may fill. Remembered facts (`remember`, `memory_write`) are always eligible. `0` excludes captured facts, `1` removes the cap. |
| `observation_share` | `0.25` | Largest share of recalled facts that Dream Mode observations (typed facts derived from episodes, shown with `kind=` and `speaker=`) may fill, after the other facts. `0` excludes them. |
| `dream_pattern_share` | `0.15` | Largest share of recalled facts that Dream Mode patterns (unconfirmed inferences from the opt-in `dream_patterns`, shown as `Inference (not confirmed, N sources)`) may fill, after the other facts. `0` excludes them. See [CONFIGURATION.md](CONFIGURATION.md#dream_patterns). |
| `dream_mask_secrets` | `true` | Mask common secret formats (API keys, bearer tokens, private keys, password assignments) as `[MASKED]` in the episode text sent to the Dream Mode model. Stored episodes are unchanged. See [CONFIGURATION.md](CONFIGURATION.md#dream_mask_secrets). |
| `dream_strict_provenance` | `false` | Store a Dream Mode project decision only when the project the model names matches the project recorded on its source episodes; otherwise hold it back for approve, reassign or reject. See [CONFIGURATION.md](CONFIGURATION.md#dream_strict_provenance). |
| `dedupe` | `true` | Flag near-duplicate facts on write and return one hit per duplicate cluster in recall, annotated `seen=N` (distinct episodes). `false` restores plain recall. |
| `dedupe_threshold` | `0.92` | Cosine similarity at or above which two facts count as duplicates. Facts in different explicit slots are never merged. |
| `mirror_builtin_memory` | `true` | Mirror writes made with Hermes's built-in `memory` tool (`USER.md`, `MEMORY.md`) into the graph, one fact per entry. This mirror is how relatedb sees what the model chose to remember with that tool, and it keeps history and `relatedb_as_of` for those entries, at the cost of a second copy of what Hermes already injects into every session. `false` makes `on_memory_write` skip those writes, so relatedb no longer sees them and `relatedb_remember` is the only explicit write path. Facts already mirrored stay in the store and in recall until forgotten. Re-enabling later mirrors only new writes, so re-add entries you want in the graph. |

Each key can be overridden with an environment variable: `RELATEDB_SNAPSHOT_FORMAT`, `RELATEDB_DB_PATH`, `RELATEDB_EMBEDDING_MODEL`, `RELATEDB_PREFETCH_TOP_K`, `RELATEDB_AUTO_EXTRACT`, `RELATEDB_CAPTURE_MIN_CHARS`, `RELATEDB_CAPTURE_TTL_DAYS`, `RELATEDB_CAPTURE_CLOSE_ON_PROMOTION`, `RELATEDB_CAPTURE_MAX_OPEN`, `RELATEDB_CAPTURED_SHARE`, `RELATEDB_OBSERVATION_SHARE`, `RELATEDB_DEDUPE`, `RELATEDB_DEDUPE_THRESHOLD`, `RELATEDB_MIRROR_BUILTIN_MEMORY`. Environment variables take precedence over `config.yaml`. Each Hermes profile has its own store and settings.

To link duplicates in a store that existed before, run `hermes relatedb-memory dedupe`; add `--dry-run` to list the proposed links (fact ids and scores) without writing. The pass is idempotent.

To prune captured facts now rather than at the next session start, run `hermes relatedb-memory prune`; add `--dry-run` to list the facts that would be closed, each with its reason (`age`, `promoted` or `cap`), and write nothing. Pruning needs no Dream Mode.

### Keeping memory in git

To track the agent's memory in a git repository with readable diffs:

```sh
hermes relatedb-memory init-diffable ./memory
```

This creates a JSON store and configures `git diff` to pretty-print it with `jq`. Point `db_path` at that directory and set `snapshot_format: json`.

### Upgrading and re-embedding existing stores

If you have an existing 256-dim `model2vec` store (`.rl` file, `parquet` directory, or `json` directory), re-embed it to 384-dim `BAAI/bge-small-en-v1.5` before opening it with the updated plugin:

```sh
# Preview fact count and dimensions without modifying the store
uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory --dry-run

# Re-embed in place (creates a timestamped backup by default)
uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory
```

A captured fact (`turn`, `pre_compress`) is embedded from exactly the text it shows (ADR-0021). Stores written by older versions embedded the user and assistant text together; re-embed only the captured facts, with the index unchanged:

```sh
uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory --captured-only --dry-run
uv run python tools/migrate_embeddings.py --db-path ~/.hermes/memory --captured-only
```

The run lists captured facts longer than the embedding window (1200 characters), which cannot be split after the fact.

---

## Development

```sh
git clone https://github.com/loheander/hermes-relatedb.git
cd hermes-relatedb
make sync      # install dependencies with uv
make test      # run the test suite
make install   # copy this checkout into every local Hermes profile and install its dependencies into the Hermes venv
hermes plugins doctor .   # check the plugin against the Hermes runtime
```

Design decisions are recorded as ADRs in `docs/adr/` and indexed into a Relate graph in `docs/context-graph/`, a gitignored build artifact. Read `AGENTS.md` before you change storage or architecture. Run `make index-specs` to build the graph; do not commit it.

## License

[MIT](LICENSE)
