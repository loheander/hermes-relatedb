"""The scheduled maintenance pass (ADR-0017, amending ADR-0009 and ADR-0013).

``dream.register(ctx, provider)`` registers the idle task ``relatedb-dream-maintenance`` next to the
scoped task ``relatedb-dream`` (ADR-0013, unchanged) and the pattern task ``relatedb-dream-patterns``
(ADR-0014). ``run_maintenance_pass`` runs three steps in a fixed order:

1. derive typed observations (ADR-0011): the seam ``derive_observations_step``, wired by #101;
2. run the proposals lifecycle of ADR-0009 including correction proposals (ADR-0012);
3. apply what passes the ADR-0012 revision check.

Steps 2 and 3 are the same function the manual ``dream`` command calls, ``dream.run_dream``, so the
route checks (ADR-0010 refusal, ADR-0016 strict mode) and the revision-checked apply are shared, not
copied. Each step has its own switch (``dream_maintenance_observations``, ``_corrections``, ``_apply``);
with apply off the lifecycle runs as a dry run: it calls the model and records the run but applies
nothing. A step that fails is recorded in a DreamRun with its reason and the later steps still run; a
failed step 1 marks the observations stale (``observationsStale``) for the DreamRun of step 2.
Runs are tagged ``mode`` ``maintenance``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable

from . import dream as _dream

_LOG = logging.getLogger(__name__)

MAINTENANCE_TASK_NAME = "relatedb-dream-maintenance"
MAINTENANCE_RUN_MODE = "maintenance"
STEP_OBSERVATIONS = "observations"
STEP_PROPOSALS = "proposals"

# A step reports ``{"step", "status", ...}`` with status completed, skipped, pending, failed or refused.
StepResult = dict[str, Any]


def enabled(config: Any) -> bool:
    """Whether the task is registered: Dream Mode on and at least one step switched on (ADR-0017)."""
    return bool(
        config.dream
        and (config.dream_maintenance_observations or config.dream_maintenance_corrections)
    )


def derive_observations_step(ctx: Any, provider: Any) -> StepResult:
    """Step 1 seam: derive typed observations. #101 replaces the body; the contract stays.

    Return ``{"step": "observations", "status": "completed" | "skipped", ...}``; raise on failure, and
    the pass records it and continues. Until #101 lands nothing is derived here.
    """
    return {"step": STEP_OBSERVATIONS, "status": "pending", "message": "observation derivation is not wired yet (#101)"}


def _record_failed_step(provider: Any, step: str, message: str, *, stale: bool) -> str | None:
    """Write a failed DreamRun for a step that raised; never raises itself."""
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    now = _dream._now()
    extra: dict[str, Any] = {"step": step, "error": message, "task": MAINTENANCE_TASK_NAME}
    if stale:
        extra["observationsStale"] = True
    props = _dream._run_props(
        run_id=run_id, started=now, mode=MAINTENANCE_RUN_MODE, dry_run=False, outcome="failed", before=None,
        after=None, episodes=[], proposals=[], applied=[], rejected=[], failures=[f"{step}: {message}"],
        extra=extra,
    )
    try:
        _dream._record_run(provider.store, props)
    except Exception:
        _LOG.warning("relatedb maintenance: could not record the failure of step %s", step, exc_info=True)
        return None
    return run_id


def run_maintenance_pass(
    ctx: Any,
    provider: Any,
    *,
    timeout: float | None = None,
    observations: Callable[[Any, Any], StepResult] | None = None,
) -> dict[str, Any]:
    """One maintenance pass through ``provider``'s store; never raises for an expected failure.

    Returns ``{"outcome", "run_id", "steps", "message", ...}``. ``outcome`` is ``completed`` when no
    step failed or was refused, ``failed`` when one failed, ``refused`` when the route check refused
    the proposals step, ``skipped`` when nothing was run (all steps off or nothing new).
    ``observations`` overrides the step 1 seam, for #101 and tests.
    """
    config = provider.config
    steps: list[StepResult] = []
    stale = False

    if config.dream_maintenance_observations:
        try:
            steps.append((observations or derive_observations_step)(ctx, provider))
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            _LOG.warning("relatedb maintenance: observation step failed: %s", message)
            stale = True
            steps.append(
                {"step": STEP_OBSERVATIONS, "status": "failed", "reason": message,
                 "run_id": _record_failed_step(provider, STEP_OBSERVATIONS, message, stale=True)}
            )
    else:
        steps.append({"step": STEP_OBSERVATIONS, "status": "skipped", "reason": "switched off"})

    result: _dream.DreamResult | None = None
    if config.dream_maintenance_corrections:
        apply = bool(config.dream_maintenance_apply)
        try:
            result = _dream.run_dream(
                ctx, mode=MAINTENANCE_RUN_MODE, dry_run=not apply, embedder=provider.embedder,
                store=provider.store, timeout=timeout,
                run_extra={"task": MAINTENANCE_TASK_NAME, **({"observationsStale": True} if stale else {})},
            )
            step: StepResult = {
                "step": STEP_PROPOSALS, "status": result.outcome, "run_id": result.run_id, "applied": result.applied,
                "rejected": result.rejected, "proposals": result.proposals, "apply": apply,
                "observations_stale": stale,
            }
            if result.reason:
                step["reason"] = result.reason
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            _LOG.warning("relatedb maintenance: proposals step failed: %s", message)
            step = {
                "step": STEP_PROPOSALS, "status": "failed", "reason": message,
                "run_id": _record_failed_step(provider, STEP_PROPOSALS, message, stale=stale),
            }
        steps.append(step)
    else:
        steps.append({"step": STEP_PROPOSALS, "status": "skipped", "reason": "switched off"})

    statuses = {s["status"] for s in steps}
    if "failed" in statuses:
        outcome = "failed"
    elif "refused" in statuses:
        outcome = "refused"
    elif statuses <= {"skipped", "pending"}:
        outcome = "skipped"
    else:
        outcome = "completed"
    parts = [f"{s['step']}: {s['status']}" + (f" ({s['reason']})" if s.get("reason") else "") for s in steps]
    if result is not None and result.message:
        parts.append(result.message)
    return {
        "outcome": outcome,
        "run_id": result.run_id if result is not None else None,
        "steps": steps,
        "applied": result.applied if result is not None else 0,
        "rejected": result.rejected if result is not None else 0,
        "message": "; ".join(parts),
    }
