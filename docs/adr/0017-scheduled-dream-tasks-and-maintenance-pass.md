# ADR-0017: Scheduled Dream tasks and the maintenance pass

- Status: Proposed
- Date: 2026-12-11
- Amends: ADR-0009, ADR-0013
- Relates to: #88, #101, ADR-0011, ADR-0012, ADR-0014

## Context

Since #73 the scheduled idle task `relatedb-dream` runs only the scoped-decision pass of ADR-0013. It no longer runs the proposals lifecycle of ADR-0009, ADR-0011 and ADR-0012: correction proposals and the revision-checked apply checkpoint. Typed observation derivation (ADR-0011) is not wired to any task, so pattern inference (ADR-0014), which reads observations, has no input on an installed plugin. The manual `dream` command runs all of them. ADR-0014 already registers pattern inference as its own idle task, `relatedb-dream-patterns`.

## Decision

- **Three idle tasks.** The scoped-decision task `relatedb-dream` keeps its ADR-0013 behaviour unchanged. A new idle task, the maintenance task `relatedb-dream-maintenance`, runs the proposals lifecycle, correction proposals with revision-checked apply, and typed observation derivation, in the fixed order below. The pattern task `relatedb-dream-patterns` stays separate and is scheduled after the maintenance task.
- **Order.** Within the maintenance task: (1) derive typed observations, (2) run the proposals lifecycle including correction proposals, (3) apply with revision checks as ADR-0012 defines.
- **Failed step.** A step that fails is recorded in the DreamRun with its reason, and the later steps still run. Apply stays revision-checked, so a partial run is safe and `dream --rollback` covers it.
- **Config.** Each step has its own switch, so observations can be turned off without turning off corrections. The maintenance task is registered when Dream Mode is on and at least one step is enabled.
- **One implementation.** The scheduled maintenance task and the manual `dream` command call the same functions. A test on a shared fixture shows they agree.
- **Route checks.** The maintenance task goes through the shared `dream.pass_route`, so the ADR-0010 refusal and ADR-0016 strict checks apply unchanged.

## Consequences

- #88 and #101 can be implemented without changing the ADR-0013 pass.
- Observations exist before patterns look for them, as long as the maintenance task is scheduled before the pattern task.
- There are three idle tasks, so three DreamRun streams and more config to explain in the README.
- A failure in one step does not block the others, but it can leave a step's outputs stale until the next pass.
