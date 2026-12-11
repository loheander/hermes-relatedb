"""Strict route mode for Dream Mode: excerpts reach only the chosen model (ADR-0016).

With ``dream_fallback: refuse`` a Dream run must not be answered by any model but
the one ``auxiliary.relatedb_consolidation`` names. Hermes v1.0.0 falls back from a
failing explicit slot to its ``fallback_chain`` and then to the main chat model,
with no per-task opt-out. This module supplies what the run needs to prevent and
detect that:

- :func:`dream_scope` marks one Dream call in a :class:`contextvars.ContextVar`.
  Hermes copies the context into its worker threads, so the hooks below see it.
- :func:`classification_guard`, a ``transform_api_error_classification`` hook. Inside
  a Dream scope it returns the built-in classification of the error with
  ``should_fallback`` set to false, so Hermes retries the same model and then
  raises instead of falling back. Outside a scope it returns None and changes
  nothing (the hook also serves the main chat loop). It never raises.
- :func:`observe_auxiliary_call`, a ``pre_auxiliary_call`` observer that records the
  provider, model and base URL of each physical Dream request into the scope's
  record, so :func:`verify` can compare them with the route afterwards.
- :func:`guarantee` says how the implicit fallback is prevented: the Hermes per-task
  opt-out ``allow_main_fallback: false`` once Hermes offers it (upstream
  NousResearch/hermes-agent#40565), else this guard after :func:`self_test`, else
  ``none``, and then a strict run refuses.

Hermes is imported lazily. Without it :func:`hermes_api` returns None, the guarantee
is ``none`` and strict runs refuse. Checked against Hermes v1.0.0 (2e0157dd).
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from .route import SlotRoute, normalise_base_url

_LOG = logging.getLogger(__name__)

CLASSIFICATION_HOOK = "transform_api_error_classification"
OBSERVER_HOOK = "pre_auxiliary_call"
OPT_OUT_KEY = "allow_main_fallback"

UPSTREAM_OPT_OUT = "upstream_opt_out"
GUARD = "guard"
NONE = "none"

ROUTE_VIOLATED = "route_violated"
_NOTE = "relatedb strict route mode: Dream Mode does not fall back to another model"


class RouteViolation(RuntimeError):
    """A strict Dream call reached a model or base URL other than the chosen route."""


@dataclass(frozen=True)
class Attempt:
    """One physical request Hermes reported through ``pre_auxiliary_call``."""

    provider: str
    model: str
    base_url: str


@dataclass
class DreamScope:
    """The route of one strict Dream call and the requests observed for it.

    Hooks append to ``attempts``; they never replace the scope (a hook may run in a
    copied context, where ``ContextVar.set`` would not reach the caller).
    """

    route: SlotRoute
    attempts: list[Attempt] = field(default_factory=list)


_SCOPE: ContextVar[DreamScope | None] = ContextVar("relatedb_dream_scope", default=None)
_CLASSIFYING: ContextVar[bool] = ContextVar("relatedb_dream_classifying", default=False)


@contextmanager
def dream_scope(route: SlotRoute) -> Iterator[DreamScope]:
    """Mark the calls made inside the block as strict Dream calls for ``route``."""
    scope = DreamScope(route=route)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


# -- Hermes seam ---------------------------------------------------------------


@dataclass(frozen=True)
class HermesApi:
    """The Hermes functions strict mode uses; tests substitute a fake."""

    has_hook: Callable[[str], bool]
    get_plugin_error_classification: Callable[..., Mapping[str, Any] | None]
    classify_api_error: Callable[..., Any]
    safe_worker_enabled: Callable[[], bool]
    #: None when Hermes has no per-task opt-out; else whether the slot sets it.
    main_fallback_opt_out: Callable[[str], bool | None]


def _false() -> bool:
    return False


def _upstream_opt_out(slot: str) -> bool | None:
    """Whether ``auxiliary.<slot>.allow_main_fallback`` is false, or None when Hermes has no such key."""
    try:
        from hermes_cli.config_defaults import DEFAULT_CONFIG  # type: ignore[import-not-found]
        from agent.auxiliary_task_config import _get_auxiliary_task_config  # type: ignore[import-not-found]
    except Exception:
        return None
    blocks = (DEFAULT_CONFIG.get("auxiliary") or {}).values() if isinstance(DEFAULT_CONFIG, Mapping) else ()
    if not any(isinstance(block, Mapping) and OPT_OUT_KEY in block for block in blocks):
        return None
    value = (_get_auxiliary_task_config(slot) or {}).get(OPT_OUT_KEY)
    return value is False or str(value).strip().lower() in ("false", "no", "off", "0")


def hermes_api() -> HermesApi | None:
    """The installed Hermes functions, or None when Hermes is absent or lacks one of them."""
    try:
        from hermes_cli import plugins  # type: ignore[import-not-found]
        from agent import error_classifier  # type: ignore[import-not-found]
    except Exception:
        return None
    has_hook = getattr(plugins, "has_hook", None)
    classification = getattr(plugins, "get_plugin_error_classification", None)
    classify = getattr(error_classifier, "classify_api_error", None)
    if not (callable(has_hook) and callable(classification) and callable(classify)):
        return None
    try:
        from agent.safe_worker_policy import safe_worker_enabled  # type: ignore[import-not-found]
    except Exception:
        safe_worker_enabled = _false
    return HermesApi(has_hook, classification, classify, safe_worker_enabled, _upstream_opt_out)


# -- hooks ---------------------------------------------------------------------


def _reason_for_status(status: Any) -> str:
    if isinstance(status, int) and status == 429:
        return "rate_limit"
    if isinstance(status, int) and status >= 500:
        return "server_error"
    return "unknown"


def _builtin_classification(api: HermesApi | None, kwargs: Mapping[str, Any]) -> Any:
    """The classification Hermes would give without this guard; the guard declines while it runs."""
    if api is None:
        return None
    error = kwargs.get("error")
    if not isinstance(error, BaseException):
        error = RuntimeError(str(kwargs.get("error_message") or "unknown error"))
    options: dict[str, Any] = {
        "provider": str(kwargs.get("provider") or ""),
        "model": str(kwargs.get("model") or ""),
        "approx_tokens": int(kwargs.get("approx_tokens") or 0),
        "num_messages": int(kwargs.get("num_messages") or 0),
    }
    if kwargs.get("context_length"):
        options["context_length"] = int(kwargs["context_length"])
    token = _CLASSIFYING.set(True)
    try:
        return api.classify_api_error(error, **options)
    finally:
        _CLASSIFYING.reset(token)


def classification_guard(**kwargs: Any) -> dict[str, Any] | None:
    """``transform_api_error_classification``: decline fallback for strict Dream calls only.

    Returns None outside a Dream scope and while the built-in classifier it calls
    consults the hooks again. Never raises: on any internal error inside a scope it
    still declines fallback.
    """
    try:
        if _SCOPE.get() is None or _CLASSIFYING.get():
            return None
    except Exception:
        return None
    verdict: dict[str, Any] = {"reason": _reason_for_status(kwargs.get("status_code")), "retryable": True}
    message = ""
    try:
        builtin = _builtin_classification(hermes_api(), kwargs)
        if builtin is not None:
            reason = getattr(builtin, "reason", None)
            reason = getattr(reason, "value", reason)
            if isinstance(reason, str) and reason.strip():
                verdict["reason"] = reason.strip()
            for key in ("retryable", "should_compress", "should_rotate_credential"):
                if hasattr(builtin, key):
                    verdict[key] = bool(getattr(builtin, key))
            message = str(getattr(builtin, "message", "") or "")
    except Exception:
        _LOG.debug("relatedb strict: built-in classification failed; declining fallback anyway", exc_info=True)
    verdict["should_fallback"] = False
    verdict["message"] = f"{message} ({_NOTE})" if message else _NOTE
    return verdict


def observe_auxiliary_call(**kwargs: Any) -> None:
    """``pre_auxiliary_call``: record each physical request of a strict Dream call; never raises."""
    try:
        scope = _SCOPE.get()
        if scope is None or str(kwargs.get("aux_task") or "") != scope.route.slot:
            return None
        scope.attempts.append(Attempt(
            provider=str(kwargs.get("provider") or ""),
            model=str(kwargs.get("model") or ""),
            base_url=str(kwargs.get("base_url") or ""),
        ))
    except Exception:
        _LOG.debug("relatedb strict: could not record an auxiliary call", exc_info=True)
    return None


_REGISTERED: "weakref.WeakSet[Any]" = weakref.WeakSet()
_MARK = "_relatedb_strict_hooks"


def _registered(ctx: Any) -> bool:
    try:
        if ctx in _REGISTERED:
            return True
    except TypeError:
        pass
    return bool(getattr(ctx, _MARK, False))


def _mark(ctx: Any) -> None:
    try:
        _REGISTERED.add(ctx)
    except TypeError:
        try:
            setattr(ctx, _MARK, True)
        except Exception:
            pass


def register_hooks(ctx: Any) -> bool:
    """Register the guard and the observer once per plugin context; True when they are registered."""
    register = getattr(ctx, "register_hook", None)
    if not callable(register):
        return False
    if _registered(ctx):
        return True
    try:
        register(CLASSIFICATION_HOOK, classification_guard)
        register(OBSERVER_HOOK, observe_auxiliary_call)
    except Exception:
        _LOG.warning("relatedb: could not register the Dream Mode strict route hooks", exc_info=True)
        return False
    _mark(ctx)
    return True


# -- guarantee -----------------------------------------------------------------


class _ProbeError(RuntimeError):
    """A synthetic API error; ``status_code`` is None for errors without an HTTP status."""

    def __init__(self, message: str, status_code: int | None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _ProbeTimeout(TimeoutError):
    """A synthetic timeout: no HTTP status, as a client-side timeout has none."""

    status_code = None


# Error classes the self-test classifies, each as (label, status code, error factory). A hook
# registered before the guard can win for one class and not another, so every class is probed.
_PROBES: tuple[tuple[str, int | None, Callable[[], BaseException]], ...] = (
    ("429", 429, lambda: _ProbeError("relatedb strict route self-test", 429)),
    ("timeout", None, lambda: _ProbeTimeout("relatedb strict route self-test")),
    ("503", 503, lambda: _ProbeError("relatedb strict route self-test", 503)),
)


def self_test(route: SlotRoute, api: HermesApi | None = None) -> str | None:
    """Why the guard would not prevent a fallback for ``route``, or None when it would.

    Sends nothing: it asks Hermes to classify a synthetic 429, timeout and 503 inside a
    Dream scope, exactly as a failing Dream call would, and requires ``should_fallback``
    false for every one. Any verdict that allows fallback, or is missing, fails the test.
    """
    api = api if api is not None else hermes_api()
    if api is None:
        return "Hermes is not importable, so the fallback guard cannot be checked"
    try:
        if api.safe_worker_enabled():
            return "Hermes runs in safe-worker mode, which loads no plugin hooks"
        if not api.has_hook(CLASSIFICATION_HOOK):
            return f"the {CLASSIFICATION_HOOK} guard is not registered with Hermes"
        verdicts = []
        with dream_scope(route):
            for label, status, make in _PROBES:
                error = make()
                verdicts.append((label, api.get_plugin_error_classification(
                    provider=route.provider, model=route.model, status_code=status,
                    error_type=type(error).__name__, error_message=str(error), error=error,
                )))
    except Exception as exc:
        return f"the guard self-test failed: {type(exc).__name__}: {exc}"
    for label, verdict in verdicts:
        if not isinstance(verdict, Mapping):
            return f"Hermes returned no classification from the {CLASSIFICATION_HOOK} guard for a {label} error"
        if verdict.get("should_fallback") is not False:
            return f"another {CLASSIFICATION_HOOK} hook overrides the guard and allows fallback for a {label} error"
    return None


@dataclass(frozen=True)
class Guarantee:
    """How the implicit main-model fallback is prevented: ``upstream_opt_out``, ``guard`` or ``none``."""

    kind: str
    detail: str | None = None


def guarantee(route: SlotRoute, api: HermesApi | None = None) -> Guarantee:
    """Prefer the Hermes per-task opt-out, then the self-tested guard; else ``none`` with the reason."""
    api = api if api is not None else hermes_api()
    if api is None:
        return Guarantee(NONE, "Hermes is not importable, so neither its per-task opt-out nor the guard is available")
    try:
        opted_out = api.main_fallback_opt_out(route.slot)
    except Exception:
        opted_out = None
    if opted_out:
        return Guarantee(UPSTREAM_OPT_OUT)
    failure = self_test(route, api)
    return Guarantee(GUARD) if failure is None else Guarantee(NONE, failure)


# -- verification --------------------------------------------------------------


def verify(route: SlotRoute, provider: str, model: str, attempts: Sequence[Attempt] = ()) -> str | None:
    """What reached another model or base URL than ``route``, or None when nothing did.

    ``provider``/``model`` are what answered (``result.provider``/``result.model``);
    ``attempts`` are the requests the observer recorded. A base URL is compared only
    when the route names one. Absence of attempts is not proof: Hermes fires the
    observer only for relayed calls and not in safe-worker mode.
    """
    from .dream import same_route  # dream imports this module

    found: list[str] = []
    if provider and model and not same_route(route.provider, route.model, provider, model):
        found.append(f"model {model} from provider {provider} answered")
    want_url = normalise_base_url(route.base_url)
    for attempt in attempts:
        if attempt.provider and attempt.model and not same_route(route.provider, route.model, attempt.provider, attempt.model):
            found.append(f"a request went to model {attempt.model} from provider {attempt.provider}")
        elif want_url and attempt.base_url and normalise_base_url(attempt.base_url) != want_url:
            found.append(f"a request went to base URL {attempt.base_url}")
    unique = list(dict.fromkeys(found))
    if not unique:
        return None
    target = f"provider {route.provider}, model {route.model}" + (f", base URL {route.base_url}" if route.base_url else "")
    return f"{'; '.join(unique)}, but auxiliary task {route.slot!r} is set to {target}"

