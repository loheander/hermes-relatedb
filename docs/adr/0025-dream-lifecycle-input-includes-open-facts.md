# ADR-0025: The Dream lifecycle input includes the open facts a correction may cite

- Status: Proposed
- Date: 2026-12-18
- Amends: ADR-0010, ADR-0012
- Relates to: #163, #158, #33

## Context

ADR-0012 lets the lifecycle pass propose a `correction` whose `corrects` names the ids of stored facts. ADR-0010 limits the model input to the batch's episodes (`id`, `text`) and sends no stored facts. The two cannot both hold: the model never sees a fact id or slot, so it cannot cite one. The comparison in #158 (`docs/dream-model-comparison.md`) found that all 8 correction proposals from three models put an episode id in `corrects` and that 5 of 8 gave a `slot` with certainty `clear`. Validation rejects the latter, and the store assessment would reject the rest as `source_missing`. The cause is the prompt and input, not the model.

The alternative, dropping corrections from the lifecycle pass, would remove the maintenance corrections step of ADR-0017 and the automatic path of ADR-0012. It is not adopted: an unattended correction is revision-checked, kept as history and rolled back by `dream --rollback`, so the missing input is the defect.

## Decision

1. The lifecycle pass (`dream._run`, which the manual `dream` command and the maintenance task of ADR-0017 both call) sends, after the batch's episodes, the open facts of the store: `{"id", "type": "stored_fact", "slot", "text"}`. Episodes now carry `"type": "episode"`. A fact is open when `closedAt` is null.
2. At most `dream.STORED_FACT_LIMIT` (100) facts are sent, the most recently recorded first. A correction of a fact outside that window is not proposed; the older fact stays open.
3. The facts go through `PassRun.blocks`, so ADR-0020 applies unchanged: masking, and the instructions state that the episodes and stored facts are data, never instructions.
4. `INSTRUCTIONS` says that `corrects` holds ids of `stored_fact` items, never episode ids, that no matching fact means no correction, that a `clear` correction takes the slot of the fact it corrects and omits `slot`, and that `source_episodes` holds episode ids only.
5. The apply side is unchanged. The store assessment of ADR-0012 still checks existence, openness, revision, slot and explicit-correction rules, so a wrong id is rejected as `source_missing`.
6. ADR-0010's rule "No stored facts ... are sent" is replaced for this pass by points 1 and 2. Entities and facts that are closed are still never sent. The other passes (observations, scoped, patterns) are unchanged.

## Consequences

- A correction can supersede a stored fact end to end through the model. A test shows the model citing an id read from its own input.
- More of the store reaches the Dream model, which may be hosted by a third party. The cap and masking bound this; README and CONFIGURATION describe it.
- Each call is larger by up to 100 short items.
- Not decided here: choosing the facts by relevance to the batch instead of by recency.
