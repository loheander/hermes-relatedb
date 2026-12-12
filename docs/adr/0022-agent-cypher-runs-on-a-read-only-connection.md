# ADR-0022: The agent's Cypher tool runs on a read-only connection

- Status: Accepted
- Date: 2026-12-12
- Amends: ADR-0019
- Relates to: #138, #97, ADR-0002, ADR-0005

## Context

`relatedb_cypher` kept the store safe from the agent with a keyword blocklist (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH`, `REMOVE`, `DROP`, `LOAD`) and then ran the query on the writer's read-write connection. `CALL` was not blocked, and Relate has writing procedures (for example `apoc.create.addLabels`, `apoc.merge.relationship` and `db.create.setNodeVectorProperty`). Any gap in a blocklist is a write path for the agent. The CLI `cypher` command already uses a read-only connection.

## Decision

- `relatedb_cypher` runs through `RelateStore.run_read_only`. It opens a connection with `relatedb_memory.storage.connect_read_only` (Relate's `read_only=True`), runs the statement and closes the connection. The database refuses every write, so a mutating statement fails even when it passes the keyword check.
- The statement runs on the store's worker thread (ADR-0002, ADR-0005), so it is ordered after every write queued before it and outside any open transaction. A read-only connection loads the committed state when it opens, so each call sees what the writer has committed and nothing uncommitted. A connection per call is the price of that freshness; the tool is an occasional admin tool.
- The keyword check (`_validate_read_only_cypher`) stays, only as an early and friendly error. It is no longer the safeguard.
- The tool stays an unscoped admin tool as ADR-0019 decides. This ADR changes how it is made read-only, not what it can read.

## Consequences

- A statement the keyword check misses fails with the database's own error, and the store is unchanged. A test runs each mutating clause and each writing procedure of the current Relate through a path that bypasses the check.
- A read-only connection is an in-memory snapshot that persists nothing, so a token-only procedure such as `db.createLabel` returns without effect.
- Opening a store per call costs time that grows with the store size. If that matters, a cached connection reopened when the store revision changes can replace it without changing the contract.
