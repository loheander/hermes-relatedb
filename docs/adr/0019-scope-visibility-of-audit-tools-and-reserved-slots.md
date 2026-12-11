# ADR-0019: Scope visibility of the audit tools and reserved Dream Mode slots

- Status: Proposed
- Date: 2026-12-11
- Amends: ADR-0013, ADR-0014
- Relates to: #97, #74, ADR-0001

## Context

ADR-0013 and ADR-0014 filter recall by project scope. `relatedb_as_of`, `relatedb_provenance` and `relatedb_cypher` read the graph directly and so could return decisions and patterns of other projects. Also the slot prefixes `dream/` and `pattern/` were writable through `relatedb_remember`, which superseded a Dream fact with one that has no `kind` and made later pattern writes fail as `slot_not_pattern`.

## Decision

- `relatedb_as_of` and `relatedb_provenance` apply the recall rule (`visible_in_scope`): a session sees unscoped facts and facts of its own scope, and nothing from another scope. A slot or fact not visible reads as absent (empty result).
- `relatedb_cypher` is documented as an unscoped admin tool. Arbitrary Cypher cannot be reliably scope-filtered, and the Dream Mode checks and the operator rely on reading the whole graph. It is not filtered, and its tool description says so. Rejected alternatives: refusing it while scoped data exists (breaks admin inspection of Dream data) and restricting it to unscoped data (needs a query rewriter).
- The prefixes `dream/` and `pattern/` are reserved for Dream Mode. `relatedb_remember`, `relatedb_correct` and `relatedb_forget` reject a slot under them. `on_memory_write` only writes `builtin/` slots, so it cannot reach them.

## Consequences

- With Dream Mode off and no scoped data, tool results are unchanged.
- An agent that must not read other projects should not be given `relatedb_cypher`; the tool set is the boundary.
- A future scope-aware query tool could replace the admin tool.
