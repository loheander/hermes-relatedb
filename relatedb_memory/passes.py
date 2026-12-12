"""Shared Dream pass pipeline and the helpers the passes have in common (ADR-0009, ADR-0010, ADR-0016).

Every Dream pass (the manual lifecycle of ``relatedb_memory.dream``, the scoped pass, the observations
pass, the pattern pass and the maintenance pass built from them) does the same steps around what is its
own:

1. ``begin_pass``: declare the model slot and, in strict route mode, the route hooks,
2. read the route and refuse before any call (``pass_route``, ``strict_refusal``),
3. select a batch (pass specific),
4. call the model through ``PassRun.answer`` (strict scope, answering provider and model, fallback),
5. validate and publish in one atomic store write (``RelateStore.publish``; pass specific),
6. record the ``(:DreamRun)`` with ``PassRun.record`` or, on an error, ``PassRun.fail``.

A pass supplies only the batch selection, the instructions and schema, the validation and the write
plan. This module holds no pass logic and imports no other pass, so a fix to the shared steps applies to
every pass at once. The helpers here are the public internal API of the package: no pass imports an
underscore-prefixed name from another module.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from . import llm_compat as _llm_compat
from . import strict as _strict
from .redact import mask_items
from .route import HOW_TO_SET, RouteUnavailable, SlotRoute, resolve_route
from .store import RelateStore

_LOG = logging.getLogger(__name__)

TASK_KEY = "relatedb_consolidation"  # the same key as ``route.TASK_KEY``

Query = Callable[..., list[dict[str, Any]]]
Refusal = tuple["str | None", str]  # (reason or None, message)

# -- small helpers -------------------------------------------------------------


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def text_or(value: Any, default: str) -> str:
    text = "" if value is None else str(value).strip()
    return text or default


def stable_id(prefix: str, *parts: str) -> str:
    """A deterministic id: the same parts always give the same id, so a re-read adds nothing."""
    return prefix + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def rows(conn: Any, cypher: str, **params: Any) -> list[dict[str, Any]]:
    """Run ``cypher`` on a write connection and return the rows as a list."""
    return list(conn.execute(cypher, params or None))


def slot_changed_since(conn: Any, slot: str | None, revision: int) -> bool:
    """Whether any fact of ``slot`` (open or closed) was written or closed after ``revision``."""
    if slot is None:
        return False
    found = rows(conn, "MATCH (f:Fact) WHERE f.slot = $slot AND f.revision > $rev RETURN count(f) AS c", slot=slot, rev=revision)
    return bool(found and found[0]["c"])


# -- the DreamRun record -------------------------------------------------------


def run_props(
    *,
    run_id: str,
    started: str,
    mode: str,
    dry_run: bool,
    outcome: str,
    before: str | None,
    after: str | None,
    episodes: Sequence[str],
    proposals: Sequence[Any],
    applied: Sequence[Any],
    rejected: Sequence[Any],
    failures: Sequence[str],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "id": run_id,
        "startedAt": started,
        "finishedAt": now(),
        "mode": mode,
        "dryRun": bool(dry_run),
        "outcome": outcome,
        "episodes": json.dumps(list(episodes)),
        "proposals": json.dumps(list(proposals)),
        "applied": json.dumps(list(applied)),
        "rejected": json.dumps(list(rejected)),
        "failures": json.dumps(list(failures)),
    }
    if before is not None:
        props["checkpointBefore"] = before
    if after is not None:
        props["checkpointAfter"] = after
    for key, value in (extra or {}).items():
        if value is not None:
            props[key] = value
    return props


def write_run_op(props: Mapping[str, Any], episode_ids: Sequence[str]) -> Callable[[Any], None]:
    def _op(conn: Any) -> None:
        conn.execute("MERGE (r:DreamRun {id: $id}) SET r += $props", {"id": props["id"], "props": dict(props)})
        for episode_id in episode_ids:
            conn.execute(
                "MATCH (r:DreamRun {id: $id}), (ep:Episode {id: $ep}) MERGE (r)-[:PROCESSED]->(ep)",
                {"id": props["id"], "ep": episode_id},
            )

    return _op


def record_run(store: RelateStore, props: Mapping[str, Any]) -> None:
    """Write a run that carries no applied changes (skipped, failed) in its own write."""
    store.submit(write_run_op(props, []))


# -- routing -------------------------------------------------------------------


def register_auxiliary_task(ctx: Any) -> None:
    """Declare the model slot so ``ctx.llm`` may route the call; harmless to repeat."""
    register_aux = getattr(ctx, "register_auxiliary_task", None)
    if not callable(register_aux):
        return
    try:
        register_aux(
            TASK_KEY,
            display_name="RelateDB Dream Mode",
            description="Consolidates captured episodes into reviewed facts and profile proposals.",
        )
    except Exception:
        _LOG.debug("relatedb: auxiliary task %s already registered", TASK_KEY, exc_info=True)


def begin_pass(ctx: Any, config: Any) -> bool:
    """Declare the slot, and the strict route hooks when ``dream_fallback`` is ``refuse``; return ``strict``.

    A pass may start from a context that never ran ``register()``, so each pass declares what it needs.
    """
    register_auxiliary_task(ctx)
    strict = config.dream_fallback == "refuse"
    if strict:
        _strict.register_hooks(ctx)
    return strict


def strict_refusal(route: SlotRoute) -> tuple[str, str] | None:
    """Why a strict run must not start on ``route`` (reason, message), or None (ADR-0016)."""
    if route.fallback_chain:
        chain = ", ".join(f"provider {p}, model {m}" for p, m in route.fallback_chain)
        return "fallback_configured", (
            f"Dream Mode refused: dream_fallback is refuse, but auxiliary task {TASK_KEY!r} has a fallback_chain "
            f"({chain}) that would receive the excerpts if the chosen model fails. Remove "
            f"auxiliary.{TASK_KEY}.fallback_chain from the Hermes config.yaml, or set dream_fallback to allow."
        )
    guarantee = _strict.guarantee(route)
    if guarantee.kind == _strict.NONE:
        return "no_guarantee", (
            f"Dream Mode refused: dream_fallback is refuse, but nothing prevents Hermes from falling back from "
            f"auxiliary task {TASK_KEY!r} to the chat model: {guarantee.detail}. Set dream_fallback to allow to run "
            "with fallback, or fix the cause above."
        )
    return None


def pass_route(ctx: Any, strict: bool) -> tuple[SlotRoute | None, Refusal | None]:
    """Read the route of the consolidation slot without a call and say whether a pass must refuse.

    Returns ``(route, refusal)``: ``refusal`` is ``(reason or None, message)`` when the pass must not call
    the model (ADR-0010, and with ``strict`` ADR-0016), else None. ``route`` is None only when it cannot be
    resolved. Shared by the scoped pass and the pattern pass.
    """
    try:
        route = resolve_route(ctx, TASK_KEY)
    except RouteUnavailable as exc:
        return None, (None, f"Dream Mode refused: cannot resolve the route of auxiliary task {TASK_KEY!r}: {exc}")
    if route.refusal():
        return route, (None, f"Dream Mode refused: {route.refusal()}. {HOW_TO_SET}")
    if strict and (refused := strict_refusal(route)) is not None:
        return route, refused
    return route, None


def _bare_model(model: str) -> str:
    return model.strip().lower().rsplit("/", 1)[-1]


#: A provider's canonical id may add a release date or a tag to the requested model, nothing else.
_CANONICAL_SUFFIX = re.compile(r"^(?:[-@](?:\d{4}-\d{2}-\d{2}|\d{8})|:[a-z0-9._-]+)$")


def same_route(
    intended_provider: str, intended_model: str, provider: str, model: str,
    fallback_chain: Sequence[tuple[str, str]] = (),
) -> bool:
    """Whether the answer came from the chosen route rather than a Hermes fallback.

    Hermes reports the provider of the route it used, but the model as the provider's
    canonical id, which may add a vendor prefix, a release date or a tag
    (``gpt-4o-mini`` answers as ``gpt-4o-mini-2024-07-18``). Such a variant of the
    intended model on the intended provider is not a fallback, unless it is exactly a
    configured fallback entry. Any other name, such as ``gpt-4o-mini`` for ``gpt-4o``,
    is a fallback.
    """
    provider_key = provider.strip().lower()
    if provider_key != intended_provider.strip().lower():
        return False
    want, got = _bare_model(intended_model), _bare_model(model)
    if got == want:
        return True
    if any(p.strip().lower() == provider_key and _bare_model(m) == got for p, m in fallback_chain):
        return False
    return got.startswith(want) and bool(_CANONICAL_SUFFIX.match(got[len(want):]))


# -- the model call ------------------------------------------------------------

def is_transient(exc: BaseException) -> bool:
    """A timeout, connection error or 5xx: worth another attempt on the same model."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status >= 500
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name


def complete(ctx: Any, *, timeout: float | None, retries: int = 0, **kwargs: Any) -> Any:
    """One logical ``complete_structured`` call through the consolidation slot.

    ``retries`` adds attempts on a transient error; ``timeout`` (seconds) is passed to Hermes.
    """
    if timeout is not None:
        kwargs["timeout"] = timeout
    kwargs.setdefault("task", TASK_KEY)
    for attempt in range(retries + 1):
        try:
            return _llm_compat.get_llm(ctx).complete_structured(**kwargs)
        except Exception as exc:
            if attempt >= retries or not is_transient(exc):
                raise
            _LOG.info("relatedb dream: transient model failure, retrying (%d/%d): %s", attempt + 1, retries, exc)
    raise AssertionError("unreachable")


class PassRun:
    """The state every pass shares: one run id, the intended route, and what the run has found so far.

    ``batch_ids``, ``every`` (every proposal the model made), ``rejected`` and ``applied`` start empty and
    are what ``props_for`` writes into the run unless a call overrides them. ``extra`` is added to every
    run record; ``intended`` names the route the run chose. ``answered`` and ``scope`` are set by
    ``answer`` and read by a failure handler.
    """

    def __init__(
        self,
        store: RelateStore,
        *,
        mode: str,
        dry_run: bool = False,
        route: SlotRoute | None = None,
        intended: bool = True,
        before: str | None = None,
        revision: int | None = None,
        extra: Mapping[str, Any] | None = None,
        label: str = "pass",
        mask: bool = True,
    ) -> None:
        self.store = store
        self.mask = mask
        self.masked = 0
        self.mode = mode
        self.dry_run = dry_run
        self.route = route
        self.before = before
        self.label = label
        self.started = now()
        self.run_id = f"dr-{uuid.uuid4().hex[:12]}"
        self.batch_ids: list[str] = []
        self.every: list[Any] = []
        self.rejected: list[dict[str, Any]] = []
        self.applied: list[Any] = []
        self.answered: dict[str, Any] = {}
        self.scope: _strict.DreamScope | None = None
        self.intended: dict[str, Any] = {"slot": TASK_KEY} if intended else {}
        if intended and route is not None:
            self.intended.update(provider=route.provider, model=route.model)
        self.extra: dict[str, Any] = dict(self.intended)
        if revision is not None:
            self.extra["revision"] = revision
        self.extra.update(extra or {})

    def blocks(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        """The model input for ``items``: one text block each, with secrets masked unless masking is off (ADR-0020).

        Stored items are never changed. The count of items that had a secret is added to the run's
        ``maskedItems`` (always recorded, 0 when masking is off).
        """
        masked_items = list(items)
        if self.mask:
            masked_items, n = mask_items(masked_items)
            self.masked += n
        self.extra["maskedItems"] = self.masked
        return _llm_compat.text_blocks(masked_items)

    def props_for(self, outcome: str, **kwargs: Any) -> dict[str, Any]:
        """The run record for ``outcome``; ``episodes``, ``proposals``, ``applied``, ``rejected``,
        ``failures``, ``after`` and ``extra`` override what the run holds."""
        return run_props(
            run_id=self.run_id, started=self.started, mode=self.mode, dry_run=self.dry_run, outcome=outcome,
            before=self.before, after=kwargs.pop("after", None), episodes=kwargs.pop("episodes", self.batch_ids),
            proposals=kwargs.pop("proposals", self.every), applied=kwargs.pop("applied", self.applied),
            rejected=kwargs.pop("rejected", self.rejected), failures=kwargs.pop("failures", []),
            extra={**self.extra, **kwargs.pop("extra", {})},
        )

    def record(self, outcome: str, **kwargs: Any) -> None:
        """Write the run in its own write, for a run that applied nothing (skipped, refused, failed)."""
        record_run(self.store, self.props_for(outcome, **kwargs))

    def refuse(self, refusal: Refusal) -> tuple[str | None, str]:
        """Record a ``refused`` run for ``(reason, message)`` and return it."""
        reason, message = refusal
        self.record("refused", failures=[message], extra={"error": message, "reason": reason})
        return reason, message

    def answer(
        self,
        strict: bool,
        invoke: Callable[[], Any],
        *,
        note_fallback: bool = True,
    ) -> Any:
        """Call the model through ``invoke`` and check who answered; return the model result.

        In strict route mode the call runs in a Dream scope and an answer from another model or base URL
        raises ``RouteViolation``. ``answered`` records the answering provider and model, plus ``fellBack``
        and the intended route when Hermes answered through a fallback (unless ``note_fallback`` is false).
        With no route the answering provider and model are recorded only when the model reports them.
        """
        route = self.route
        with _strict.dream_scope(route) if strict and route is not None else nullcontext(None) as scope:
            self.scope = scope
            result = invoke()
        provider = text_or(getattr(result, "provider", None), route.provider if route else "")
        model = text_or(getattr(result, "model", None), route.model if route else "")
        if provider or model:
            self.answered = {"provider": provider, "model": model}
        if scope is not None and route is not None:
            violation = _strict.verify(route, provider, model, scope.attempts)
            if violation is not None:
                raise _strict.RouteViolation(violation)
        if note_fallback and route is not None and not same_route(
            route.provider, route.model, provider, model, route.fallback_chain
        ):
            self.answered.update(fellBack=True, intendedProvider=route.provider, intendedModel=route.model)
        return result

    def fail(self, message: str, reason: str | None, **kwargs: Any) -> None:
        """Log and record a ``failed`` run; never raises (the failure is being reported already)."""
        _LOG.warning("relatedb dream %s %s failed: %s", self.label, self.run_id, message)
        try:
            self.record(
                "failed", failures=[message],
                extra={**self.answered, "error": message, "reason": reason}, **kwargs,
            )
        except Exception:
            _LOG.warning("relatedb dream %s %s: could not record the failure", self.label, self.run_id, exc_info=True)

    def fail_exception(self, exc: Exception, **kwargs: Any) -> tuple[str, str | None]:
        """``fail`` for ``exc``; return ``(message, reason)`` with reason ``route_violated`` for a violation."""
        message = f"{type(exc).__name__}: {exc}"
        reason = _strict.ROUTE_VIOLATED if isinstance(exc, _strict.RouteViolation) else None
        self.fail(message, reason, **kwargs)
        return message, reason
