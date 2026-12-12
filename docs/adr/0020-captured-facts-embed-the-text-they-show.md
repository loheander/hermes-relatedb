# ADR-0020: Captured facts embed the text they show

- Status: Accepted
- Date: 2026-12-12
- Amends: ADR-0006, ADR-0007
- Relates to: #133, #132

## Context

`sync_turn` showed the user's message as the fact text but embedded `User: ...\nAssistant: ...`, so a query that matched only the assistant's reply returned the user's unrelated line. `on_pre_compress` showed the first message of the range but embedded the whole joined range. `BAAI/bge-small-en-v1.5` reads at most 512 tokens (ADR-0006) and drops the rest without notice.

## Decision

1. **A fact's vector embeds exactly the text the fact shows.** Recall then never surfaces text for words it does not contain.
2. **Turn capture embeds the user's words only.** The fact text is the user's message, or the assistant's when the user's is empty. The whole exchange stays in the episode text for provenance and Dream, but is not embedded.
3. **Pre-compress capture makes one fact per user message**, each embedding its own text. Assistant and tool messages stay in the episode only.
4. **No silent truncation.** `relatedb_memory.embedder.chunk_text` splits text longer than `MAX_EMBED_CHARS` (1200 characters, a conservative proxy for the 512-token window) at paragraph, line, sentence or word boundaries. Each chunk is a captured fact of the same episode; the first keeps the fact id and slot, later ones add `-<n>` and `/<n>`.
5. **Migration.** `tools/migrate_embeddings.py --captured-only` re-embeds the `turn` and `pre_compress` facts from their text without changing the index dimension, with `--dry-run`. Existing facts are not split; the run reports how many exceed the window, so the cut is recorded rather than hidden.
6. A separate episode vector index and a lower default `captured_share` are not adopted here; ADR-0007's cap stands.

## Consequences

- A turn whose user message is unrelated to a query no longer matches on the assistant's reply.
- A long turn becomes several facts, so it can occupy several of the captured recall slots; `captured_share` still bounds them.
- Old stores keep vectors of the joined text until `--captured-only` is run.
