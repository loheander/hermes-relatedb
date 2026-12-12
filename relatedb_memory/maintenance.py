"""The scheduled maintenance pass (ADR-0017, amending ADR-0009 and ADR-0013).

``dream.register(ctx, provider)`` registers the idle task ``relatedb-dream-maintenance`` next to the
scoped task ``relatedb-dream`` (ADR-0013, unchanged) and the pattern task ``relatedb-dream-patterns``
(ADR-0014). ``run_maintenance_pass`` runs three steps in a fixed order:

1. derive typed observations (ADR-0011): ``derive_observations_step`` calls ``dream.derive_observations`` with the route check on (#101);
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
from . import passes as _passes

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


def derive_observations_step(
    ctx: Any, provider: Any, *, timeout: float | None = None, dry_run: bool = False
) -> StepResult:
    """Step 1: derive typed observations (ADR-0011) through the provider's store.

    Calls ``dream.derive_observations`` with the route check on, so the ADR-0010 refusal and, with
    ``dream_fallback: refuse``, the ADR-0016 strict checks apply before any model call, exactly as in
    ``run_dream``. The run writes its own DreamRun tagged with the task. Returns
    ``{"step": "observations", "status", "run_id", ...}`` where status is the run's outcome
    (completed, skipped, refused or failed); the pass treats failed and refused as stale input.
    """
    result = _dream.derive_observations(
        ctx, embedder=provider.embedder, store=provider.store, timeout=timeout, route_check=True, only_new=True,
        run_extra={"task": MAINTENANCE_TASK_NAME}, dry_run=dry_run,
    )
    step: StepResult = {
        "step": STEP_OBSERVATIONS, "status": result["outcome"], "run_id": result["run_id"],
        "created": len(result["created"]), "rejected": len(result["rejected"]),
        "unchanged": len(result["unchanged"]),
    }
    if result.get("error"):
        step["error"] = result["error"]
    if result.get("reason") or result.get("error"):
        step["reason"] = result.get("reason") or result["error"]
    return step


def _record_failed_step(provider: Any, step: str, message: str, *, stale: bool) -> str | None:
    """Write a failed DreamRun for a step that raised; never raises itself."""
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    now = _passes.now()
    extra: dict[str, Any] = {"step": step, "error": message, "task": MAINTENANCE_TASK_NAME}
    if stale:
        extra["observationsStale"] = True
    props = _passes.run_props(
        run_id=run_id, started=now, mode=MAINTENANCE_RUN_MODE, dry_run=False, outcome="failed", before=None,
        after=None, episodes=[], proposals=[], applied=[], rejected=[], failures=[f"{step}: {message}"],
        extra=extra,
    )
    try:
        _passes.record_run(provider.store, props)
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
    dry_run: bool = False,
) -> dict[str, Any]:
    """One maintenance pass through ``provider``'s store; never raises for an expected failure.

    Returns ``{"outcome", "run_id", "steps", "message", ...}``. ``outcome`` is ``completed`` when no
    step failed or was refused, ``failed`` when one failed, ``refused`` when the route check refused
    the proposals step, ``skipped`` when nothing was run (all steps off or nothing new).
    ``observations`` overrides the step 1 seam, for #101 and tests. With ``dry_run`` both steps call the
    model and record a DreamRun with ``dryRun`` true but write no observation, fact or checkpoint (#122).
    """
    config = provider.config
    steps: list[StepResult] = []
    stale = False

    if config.dream_maintenance_observations:
        try:
            step1 = (observations or (lambda c, p: derive_observations_step(c, p, timeout=timeout, dry_run=dry_run)))(ctx, provider)
            steps.append(step1)
            stale = step1.get("status") in ("failed", "refused")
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
                ctx, mode=MAINTENANCE_RUN_MODE, dry_run=dry_run or not apply, embedder=provider.embedder,
                store=provider.store, timeout=timeout,
                run_extra={"task": MAINTENANCE_TASK_NAME, **({"observationsStale": True} if stale else {})},
            )
            step: StepResult = {
                "step": STEP_PROPOSALS, "status": result.outcome, "run_id": result.run_id, "applied": result.applied,
                "rejected": result.rejected, "proposals": result.proposals, "apply": apply and not dry_run,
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
