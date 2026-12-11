# ADR-0018: Strict provenance for Dream Mode project decisions

- Status: Accepted
- Date: 2026-12-11
- Amends: ADR-0013
- Relates to: #68, #91, #33, ADR-0001, ADR-0009

## Context

ADR-0013 trusts the project the model names for a `decision` observation, and rejects only a decision with no project (`scope_missing`). A decision filed under a wrong project is therefore recalled in that wrong project. ADR-0013 deferred checking the model's project against trusted metadata, holding decisions back and reviewing them to the strict provenance mode of #68. Episodes carry no project today, so there is nothing to check against yet.

The scenarios in `tests/e2e/features/dream_strict_provenance.feature` (tagged `@pending_68`, strict xfail) define the observable behaviour. Nothing here is implemented.

## Decision

- **Opt-in setting.** `dream_strict_provenance` (`RELATEDB_DREAM_STRICT_PROVENANCE`) is a boolean and defaults to off. Off keeps every rule of ADR-0013 unchanged, including trusting the model's project. Plugin setup and the dashboard offer it next to the other Dream Mode settings.
- **Where the project comes from.** An episode records the project scope of the session that recorded it (ADR-0013 scope source: `project=`, else `RELATEDB_PROJECT`), or no project when the session had none. This is the only trusted source. The model's proposal is never one, and `agent_workspace` is still not used. Episodes recorded before this ADR have no project and are treated as having none. A decision cites its source episode (ADR-0013), and that episode's project is its trusted project.
- **What is held back.** With the setting on, a `decision` observation is stored as a scoped fact only when the project the model names equals the project of its source episode. It is held back when the episode has no project, or when the two projects differ. A decision with no named project is still rejected with `scope_missing` (ADR-0013), before this check. `preference` observations are unaffected.
- **Held back means.** The decision is not stored as a fact, so no session recalls it, scoped or unscoped. It is never proposed for `USER.md` and never counted in `dream_context()`. It is kept as a review item with the model's proposal text, the named project, the source episode id and its project (or none), the reason and a status. The pass's `(:DreamRun)` record (ADR-0009) lists it in `held_back`, separately from `rejected`. Re-reading an already consolidated episode does not create a second item for the same proposal.
- **Reason.** A held-back item has the reason `scope_unverified`, for both the missing-project and the mismatch case. The review item shows which of the two applies.
- **Review actions.** `provider.dream_held_back()` lists items as `{"id", "text", "scope", "reason", "status"}` with status `pending`, `approved`, `reassigned` or `rejected`. Three actions resolve a pending item, and each is a user action through the provider and the CLI, never an agent tool, so the model cannot release its own proposals:
  - **approve** stores the decision in the project the model named. It is available only when the model named a project.
  - **reassign** stores the decision in a project the user chooses, which must be a valid scope (ADR-0013).
  - **reject** discards it; it is never recalled.
- **Effect of approve and reassign.** The fact is written in the slot `dream/<project>/<topic>` and stamped from its source episode, as ADR-0013 defines, so a later decision in that slot closes the earlier one and the superseded text is not recalled. The held-back text never reached the store, so a decision not yet confirmed never supersedes a confirmed one. Every action is recorded in run history.
- **Reassign may pick any valid scope.** The user may reassign a held-back decision to any valid scope (ADR-0013), not only the source episode's project or the project the model named.
- **Aging out.** A pending held-back item is kept until a user acts, or until a newer item for the same slot (`dream/<project>/<topic>`) is confirmed (approved or reassigned into that slot). Confirming the newer item resolves the older pending one as superseded, and it is no longer offered for review. Run history records the resolution.
- **Bulk approve.** A user may approve all pending items from one source episode in one action. Each item is approved as in the approve rule, so it is available only for items where the model named a project, and each approval is recorded in run history. The slot rule above applies in order, so a later item in the same slot supersedes an earlier one.
- **Strict off after a held-back item exists.** Turning the setting off does not release pending items; they stay reviewable.

## Consequences

- Episodes gain a project property, which needs a store change and a migration that leaves existing episodes without a project.
- With the setting on, a user whose sessions have no project sees every decision held back and needs the review actions; this is intended.
- The scenarios pin the seam names `dream_held_back`, `approve_held_back`, `reassign_held_back` and `reject_held_back`; if review renames them, the step module changes with them.
- A wrong project is no longer recalled in strict mode. In the default mode the risk named in ADR-0013 remains.
