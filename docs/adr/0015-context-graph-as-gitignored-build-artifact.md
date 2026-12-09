# ADR-0015: Context graph as a gitignored build artifact

- Status: Accepted
- Date: 2026-12-09
- Amends: ADR-0004

## Context

ADR-0004 tracked the context graph in `docs/context-graph/` in git, so that
graph changes were reviewable in `git diff`. In practice the store holds
derived data only: every node comes from `docs/adr/`, `specs/` and the package
modules. Parallel branches that each touch an ADR regenerate the store
independently, and their write-ahead log files (`wal/NNNNNNNN.log`) and
`graph.json` conflict on every merge, although the sources do not. The six
Dream Mode pull requests (#62 to #67) each add a log file with the same number.

## Decision

- `docs/context-graph/` is a build artifact. It is listed in `.gitignore` and
  never committed.
- Contributors and agents build it locally with `make index-specs`.
  `tools/index_specs.py --query` rebuilds it before reading, so a fresh clone
  needs no separate step.
- Reviews look at the sources (`docs/adr/`, `specs/`, module docstrings), not
  at `graph.json`. The `relate-json` diff driver and `make setup-git` are
  removed.
- CI builds the store from the sources instead of checking a committed copy
  for freshness.
- The rest of ADR-0004 stays in force: the store is a directory store with the
  `json` snapshot codec, opened read-only by readers.

## Consequences

- Branches that edit different ADRs no longer conflict on generated files.
- Graph changes are no longer visible in `git diff`; the source diff is the
  review surface.
- Every clone pays about a second to build the store before the first query.
