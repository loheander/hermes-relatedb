# ADR-0017: Scheduled Dream tasks and the maintenance pass

- Status: Accepted
- Date: 2026-12-11
- Amends: ADR-0009, ADR-0013
- Relates to: #88, #101, ADR-0011, ADR-0012, ADR-0014

## Context

Since #73 the scheduled idle task `relatedb-dream` runs only the scoped-decision pass of ADR-0013. It no longer runs the proposals lifecycle of ADR-0009, ADR-0011 and ADR-0012: correction proposals and the revision-checked apply checkpoint. Typed observation derivation (ADR-0011) is not wired to any task, so pattern inference (ADR-0014), which reads observations, has no input on an installed plugin. The manual `dream` command runs all of them. ADR-0014 already registers pattern inference as its own idle task, `relatedb-dream-patterns`.

## Decision

- **Three idle tasks.** The scoped-decision task `relatedb-dream` keeps its ADR-0013 behaviour unchanged. A new idle task, the maintenance task `relatedb-dream-maintenance`, runs the proposals lifecycle, correction proposals with revision-checked apply, and typed observation derivation, in the fixed order below. The pattern task `relatedb-dream-patterns` stays separate.
- **No ordering between tasks.** The pattern task does not wait for the maintenance task. It reads the observations that exist when it runs. Each DreamRun records the observation revision it read, so a pattern run on stale observations is visible as such.
- **Order within the maintenance task.** (1) derive typed observations, (2) run the proposals lifecycle including correction proposals, (3) apply with revision checks as ADR-0012 defines.
- **Failed step.** A step that fails is recorded in the DreamRun with its reason, and the later steps still run. If step 1 fails, step 2 runs on the observations from the last successful derivation and the DreamRun marks them stale. Step 3 applies only proposals that pass the ADR-0012 revision check, so stale input cannot cause a bad apply.
- **Config.** Each step has its own switch: `dream.maintenance.observations`, `dream.maintenance.corrections` and `dream.maintenance.apply`, all defaulting to on. `apply` requires `corrections`; config validation rejects the opposite combination at load time, not at run time. The maintenance task is registered when Dream Mode is on and at least one switch is on. It is deregistered on the next config load when none is.
- **Rollback.** `dream --rollback <run-id>` reverts everything that DreamRun wrote: applied corrections and the typed observations it derived. A rolled-back observation is no longer visible to later pattern runs.
- **DreamRun streams.** Each task writes its own DreamRun records tagged with `task`. `dream --status` lists the latest run per task.
- **One implementation.** The scheduled maintenance task and the manual `dream` command call the same functions. A test on a shared fixture shows they agree.
- **Route checks.** The maintenance task goes through the shared `dream.pass_route`, so the ADR-0010 refusal and ADR-0016 strict checks apply unchanged.
- **Implementation split.** #88 delivers the maintenance task registration with correction proposals and the apply checkpoint, and the shared-fixture agreement test. #101 delivers the observation derivation step and its end-to-end scenario through the scheduled path.

## Alternatives considered

- **Fold the maintenance steps into `relatedb-dream`.** Rejected: it would change the ADR-0013 pass, couple its failures to the maintenance steps, and give the scoped pass one switch for unrelated work.
- **One task for all three passes.** Rejected for the same reason, and because ADR-0014 already registers patterns as its own task.

## Consequences

- #88 and #101 can be implemented without changing the ADR-0013 pass.
- Patterns can run on stale observations when the maintenance task is late or failed. The recorded observation revision makes this visible, and the next pass catches up.
- There are three idle tasks, so three DreamRun streams and more config to explain in the README.
- A failure in one step does not block the others, but it can leave a step's outputs stale until the next pass.
- Rollback now reaches observations, so reverting a run can change what the pattern task sees.
- ADR-0009 and ADR-0013 stay in force. This ADR amends them by adding the maintenance task and by extending rollback to observations, as the `Amends` header records.
