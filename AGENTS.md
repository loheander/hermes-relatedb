# AGENTS.md

Guidance for coding agents and contributors working on `hermes-relatedb`.

## Decision context graph

Architecture Decision Records live in `docs/adr/` and specifications in
`specs/`. They are indexed in a Relate directory store at
`docs/context-graph/` (JSON snapshot codec, see ADR-0004 and
`specs/context-graph.md`). The store is a build artifact: it is gitignored and
never committed (ADR-0015). Query it before editing code, so you read only the
decisions that are still active instead of grepping every ADR.

### Query (read-only)

`--query` rebuilds the store from the sources before it reads, so a fresh clone
needs no separate step. Otherwise open the store read-only; a read-only
connection never modifies it.

```sh
# Active decisions: Accepted and not fully superseded
uv run python tools/index_specs.py --query active-adrs
# Supersession chain from an ADR (up to 3 hops)
uv run python tools/index_specs.py --query chain --target ADR-0005
# Active ADRs governing a module (blast radius)
uv run python tools/index_specs.py --query blast --target relatedb_memory.store
```

With the Relate CLI installed, build the store with `make index-specs`, then
serve the graph over MCP. `--read-only=live`
follows the writer's WAL, so an agent sees refreshes while a contributor
re-indexes:

```sh
relate serve --mcp stdio --database ./docs/context-graph --read-only=live
```

Cypher for the same questions, from Python (`relate.connect(path, read_only=True)`)
or any MCP client:

```cypher
MATCH (a:ADR)
WHERE a.status = 'Accepted'
  AND NOT EXISTS { (:ADR)-[:SUPERSEDES {partial: false}]->(a) }
RETURN a.number, a.title

MATCH (:Module {name: $target})-[:CITES|MENTIONS]-(a:ADR) RETURN a.number, a.title
```

A partial amendment (`Amends: ADR-XXXX` in the ADR header) creates a
`SUPERSEDES {partial: true}` edge. The amended ADR stays active; read both.

### Rebuild

The store is never committed, so it cannot cause merge conflicts. Rebuild it
locally after you add or edit `docs/adr/*.md`, `specs/*.md` or a module
docstring, after a checkout, rebase or pull, or whenever it is missing:

```sh
make index-specs   # builds or refreshes docs/context-graph/, about a second
```

Commit only the sources (`docs/adr/`, `specs/`, the modules), never
`docs/context-graph/`. The indexer is idempotent: with no source change it
writes nothing. `uv run python tools/index_specs.py --check` exits 1 when the
local store is stale. To start from scratch, delete `docs/context-graph/` and
run `make index-specs` again.

### ADR format

```markdown
# ADR-0006: Short title

- Status: Accepted
- Date: 2026-11-16
- Supersedes: ADR-0003     (optional, full supersession)
- Amends: ADR-0002         (optional, partial amendment)
```

Mention other ADRs as `ADR-NNNN`, specs as `specs/name.md` and modules by
dotted name such as `relatedb_memory.store` so the indexer links them. Set the
status of a fully superseded ADR to `Superseded`.

## Tests

`make test` runs the suite.
