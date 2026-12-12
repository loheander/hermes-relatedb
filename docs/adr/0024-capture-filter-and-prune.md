# ADR-0024: Filter and prune automatic capture

- Status: Accepted
- Date: 2026-12-12
- Amends: ADR-0007
- Relates to: #132, ADR-0001, ADR-0008, ADR-0011, ADR-0012

## Context

Automatic capture (`sync_turn`, `on_pre_compress`) stores what was said, not what was learned. Every primary turn became an `Episode` and a captured `Fact` in a one-off slot, so a captured fact never superseded anything and nothing ever closed it. Trivial turns ("ok thanks") were captured although recall already skips them as queries. A pre-compress capture stored one fact holding only the first message of the range. The store and the recall candidate pool grew without bound, and with the default `captured_share` of 0.5 up to half of recall could be raw transcript lines (ADR-0007 capped the share, not the stock).

## Decision

Capture is filtered when it is written and pruned afterwards. Pruning closes facts and never deletes them (ADR-0001): `validTo` and `closedAt` are set, the fact, its `FROM` episode and its history stay, and `relatedb_as_of` keeps answering for the time before the close.

Filter at capture (`relatedb_memory.capture`):

1. A turn that matches the trivial-prompt rule recall uses (which also covers slash commands), or whose stripped user text is shorter than `capture_min_chars` (default 20, `0` switches the length rule off), creates neither an episode nor a fact. Dream therefore never reads it.
2. A captured fact is not written when its normalised text (case folded, whitespace collapsed) equals an open captured fact of the same session. The episode is still written.
3. Every other turn keeps its `Episode`: it is the provenance and Dream's input. Only the captured `Fact` is subject to pruning.
4. A pre-compress capture writes one `Episode` for the range, and one `pre_compress` fact per user message of the range that passes rules 1 and 2, each embedded from its own text.

Prune (close) captured facts, meaning facts with origin `turn` or `pre_compress`. A fact that meets several rules gets the first of these reasons:

5. **age**: older than `capture_ttl_days` (default 30, `0` never closes by age).
6. **promoted**: an open Dream-derived fact (origin `dream`) cites the fact's episode (`FROM` or `DERIVED_FROM`) or the fact itself (`DERIVED_FROM`). `capture_close_on_promotion` (default `true`) governs it, and it applies only when `dream` is on.
7. **cap**: more than `capture_max_open` captured facts remain open after rules 5 and 6 (default 2000, `0` switches the cap off); the oldest are closed first.
8. A closed fact leaves its `DUPLICATE_OF` cluster: its edges are removed in the same write, and the members that pointed at a closed canonical are re-linked among the open facts, so `seen=N` stays correct.

Where it runs: `hermes relatedb-memory prune [--dry-run]`, and a pass in the background when a primary session first opens its store, at most once per 24 hours, so pruning needs no Dream Mode. `--dry-run` reads through a read-only connection and writes nothing. The time of the last pass is `capturePrunedAt` on the `(:Store)` node; setting it is not a graph change and does not advance the revision. A prune closes facts in one counted write, so a Dream proposal that read the store before it is refused by the ADR-0012 revision check, as for any other change.

The optional switch that drops the text of old, fully processed episodes is not adopted. It destroys provenance and can be decided separately.

## Consequences

- The captured stock is bounded by the age and the cap, and recall stops carrying stale transcript lines once they are closed.
- A short but meaningful message (under `capture_min_chars`) is no longer captured; `relatedb_remember` is the way to keep one, and `capture_min_chars` tunes the limit.
- The store schema gains no node or relationship type; `(:Store)` gains the property `capturePrunedAt`.
- Closing a promoted captured fact leaves its derived fact and the episode, so provenance still reaches the original text.
