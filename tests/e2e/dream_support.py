"""Fake Hermes plugin context for Dream Mode e2e scenarios.

Modelled on the installed Hermes Agent v0.23.6 (commit a6d60eda), read from
``agent/plugin_llm.py`` (``PluginLlm.complete_structured``,
``PluginLlmStructuredResult``, ``_check_task``), ``agent/auxiliary_client.py``
(``_resolve_task_provider_model``, ``_resolve_auto_route``,
``_try_configured_fallback_chain``, ``_ladder_provider_fallback``,
``_try_main_agent_model_fallback``), ``agent/auxiliary_error_policy.py``,
``hermes_cli/plugins_aux_tasks.py`` (``register_auxiliary_task``) and
``hermes_cli/plugins_idle_tasks.py`` (``register_idle_task``). The spike behind
these choices is summarised in ADR-0010.

What the fake reproduces from the host:

- ``register_auxiliary_task`` stores ``{provider: auto, model: "", base_url: "",
  api_key: "", timeout: 60, extra_body: {}, **defaults}`` and validates the key.
  The user's choices live apart from that, in ``ctx.host_config``
  (``model``, ``auxiliary``, ``fallback_providers``), and
  ``effective_task_config(key)`` merges them like Hermes does.
- An unset slot (provider ``auto``) is answered by the main chat model. A provider
  with no model receives the chat model's name. ``custom`` and ``openrouter``
  without a base URL or credential silently use the chat model. A plugin that
  does not refuse these cases therefore reaches the chat model, and the scenarios
  fail it.
- Fallback: the slot's ``fallback_chain`` first, then, for an explicit slot, the
  implicit main-model fallback (always on, no opt-out), or for an auto slot the
  top-level ``fallback_providers``. Only a timeout, 429 or 5xx falls back; a 400 or
  401 raises. Clearing the main provider (``host_config["model"]["provider"]``)
  removes the implicit fallback, as in Hermes.
- Transient retries: a timeout or 5xx is retried on the same model
  ``host_config["auxiliary"]["transient_retries"]`` times (default 2); a 429 is
  not retried. Every physical request is one entry in ``ctx.llm.calls``, with the
  route it reached and the effective timeout (argument, else the slot timeout,
  else 30).
- ``ctx.resolve_task(key)`` reads the route without a call, like the private
  ``_resolve_task_provider_model``; it never records a call.

Plugin hooks (Hermes v1.0.0, commit 2e0157dd: ``hermes_cli/plugins.py``
``get_plugin_error_classification`` and ``has_hook``, ``agent/error_classifier.py``
``classify_api_error``, ``agent/auxiliary_error_policy.py`` ``fallback_label``,
``agent/auxiliary_hooks.py``), used by strict route mode (ADR-0016):

- ``ctx.register_hook(name, callback)`` stores callbacks in registration order.
- ``pre_auxiliary_call`` fires once per physical request of a slot call, with
  ``aux_task``, ``provider``, ``model``, ``base_url`` and ``retry_count``, run in a
  copied context on another thread, as Hermes runs bounded observers.
  ``ctx.llm.serve_from(provider, model, base_url)`` fakes the base URL a route's
  client reports (default: the slot's ``base_url`` for the slot route, else "").
- On a failed request ``ctx.host.classify_api_error`` consults the
  ``transform_api_error_classification`` hooks first (first valid verdict wins, the
  reason must name a ``FailoverReason``), else classifies by status. A plugin
  verdict with ``should_fallback`` false sets ``hook_declines_fallback``: Hermes then
  still retries a transient error on the same model, but skips every fallback rung
  (the slot's ``fallback_chain`` and the implicit chat-model fallback) and raises.
- ``ctx.host.safe_worker`` mimics safe-worker mode: no hook is consulted or fired.
  ``ctx.host.main_fallback_opt_out(key)`` is None, as Hermes v1.0.0 has no per-task
  ``allow_main_fallback``.

Deliberate simplifications: the trust policy is reduced to "a task key must have
been registered through ``register_auxiliary_task``" (built-in keys,
``allow_*_override``, ``inherit_from`` are not modelled); each fallback target gets
one request, without transient retries and without backoff; no state file, idle
polling, or threading beyond the observer thread; JSON schema validation of
scripted responses is not performed; the async path is not modelled. Only the sync
``complete_structured`` is provided.

Nothing here implements Dream Mode behaviour.
"""

from __future__ import annotations

import contextvars
import enum
import json
import math
import re
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

MIN_INTERVAL_HOURS = 1.0
_FIRST_RUN = ("defer", "immediate")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class UnscriptedLlmCall(AssertionError):
    """The code under test called ``ctx.llm`` with no response queued."""


class PluginLlmTrustError(PermissionError):
    """Mirrors ``agent.plugin_llm.PluginLlmTrustError`` for unregistered task keys."""


class AuxiliaryClientUnavailable(RuntimeError):
    """No usable route: no slot provider and no main chat model is configured."""


class ProviderError(Exception):
    """A provider failure shaped like the SDK errors Hermes classifies by status."""

    status_code: Optional[int] = None

    @property
    def transient(self) -> bool:
        """Retried on the same model by Hermes (``auxiliary.transient_retries``)."""
        return False

    @property
    def falls_back(self) -> bool:
        """Hermes moves on to the next route (429, 5xx, timeout, connection error)."""
        return self.transient or self.status_code == 429


class InternalServerError(ProviderError):
    status_code = 503

    @property
    def transient(self) -> bool:
        return True


class ProviderTimeout(ProviderError, TimeoutError):
    @property
    def transient(self) -> bool:
        return True


class RateLimitError(ProviderError):
    status_code = 429


class BadRequestError(ProviderError):
    status_code = 400


class AuthenticationError(ProviderError):
    status_code = 401


class FailoverReason(enum.Enum):
    """The subset of ``agent.error_classifier.FailoverReason`` the fake classifies into."""

    auth = "auth"
    rate_limit = "rate_limit"
    overloaded = "overloaded"
    server_error = "server_error"
    timeout = "timeout"
    format_error = "format_error"
    unknown = "unknown"


@dataclass
class ClassifiedError:
    """Shaped like ``agent.error_classifier.ClassifiedError``."""

    reason: FailoverReason
    status_code: Optional[int] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    message: str = ""
    error_context: dict[str, Any] = field(default_factory=dict)
    retryable: bool = True
    should_compress: bool = False
    should_rotate_credential: bool = False
    should_fallback: bool = False


CLASSIFICATION_HOOK = "transform_api_error_classification"
PRE_AUXILIARY_CALL = "pre_auxiliary_call"


@dataclass
class PluginLlmUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Optional[float] = None


@dataclass
class PluginLlmStructuredResult:
    text: str
    provider: str
    model: str
    agent_id: str
    usage: PluginLlmUsage = field(default_factory=PluginLlmUsage)
    parsed: Optional[Any] = None
    content_type: str = "text"
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IdleTaskRun:
    name: str
    idle_for_seconds: float
    last_run_at: Optional[str]
    run_count: int


class FakeClock:
    """Injectable clock; ``advance`` moves it, nothing else does."""

    def __init__(self, start: Optional[datetime] = None) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, *, hours: float = 0, minutes: float = 0, seconds: float = 0) -> datetime:
        self._now += timedelta(hours=hours, minutes=minutes, seconds=seconds)
        return self._now


@dataclass(frozen=True)
class LlmCall:
    """One recorded ``complete_structured`` call: every keyword the real method takes."""

    instructions: str
    input: tuple
    json_schema: Optional[Any]
    json_mode: bool
    schema_name: Optional[str]
    system_prompt: Optional[str]
    provider: Optional[str]
    model: Optional[str]
    temperature: Optional[float]
    max_tokens: Optional[int]
    timeout: Optional[float]
    agent_id: Optional[str]
    profile: Optional[str]
    purpose: Optional[str]
    task: Optional[str]  # the model slot: a registered auxiliary task key, or None for the main model
    # What the host did with the request (one LlmCall is one physical request, including
    # Hermes transient retries and fallback attempts).
    routed_provider: Optional[str] = None
    routed_model: Optional[str] = None
    effective_timeout: Optional[float] = None  # argument, else the slot timeout, else 30


_AUX_BASE: dict[str, Any] = {
    "provider": "auto", "model": "", "base_url": "", "api_key": "", "timeout": 60, "extra_body": {},
}
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
DEFAULT_TRANSIENT_RETRIES = 2
DEFAULT_AUX_TIMEOUT = 30.0


def _is_auto(value: Any) -> bool:
    return not value or str(value).strip().lower() == "auto"


@dataclass(frozen=True)
class Route:
    provider: str
    model: str


@dataclass(frozen=True)
class ResolvedTask:
    """What ``_resolve_task_provider_model`` plus the slot config tell, read without a call.

    An unset slot resolves to provider ``auto`` and an empty model, not to the chat model.
    ``api_key`` is never shown in a repr.
    """

    key: str
    provider: str
    model: str
    base_url: str
    api_key: str = field(repr=False)
    key_env: str
    timeout: float
    fallback_chain: tuple


class FakeHost:
    """The user's Hermes configuration and the registered slots; resolves without sending."""

    def __init__(self, aux_tasks: Optional[dict[str, dict[str, Any]]] = None) -> None:
        self.aux_tasks = aux_tasks if aux_tasks is not None else {}
        self.hooks: dict[str, list[Callable[..., Any]]] = {}
        self.safe_worker = False
        self.host_config: dict[str, Any] = {
            "model": {"provider": "fake-chat-provider", "default": "fake-chat-model"},
            "auxiliary": {},
            "fallback_providers": [],
        }

    @property
    def transient_retries(self) -> int:
        value = self.host_config.get("auxiliary", {}).get("transient_retries", DEFAULT_TRANSIENT_RETRIES)
        return max(0, min(6, int(value)))

    def effective_task_config(self, key: str) -> dict[str, Any]:
        """``{**registered block, **user block}``, as ``agent/auxiliary_task_config.py`` merges them."""
        entry = self.aux_tasks[key]
        user = self.host_config.get("auxiliary", {}).get(key) or {}
        return {**_AUX_BASE, **entry["defaults"], **user}

    def chat_route(self) -> Optional[Route]:
        model = self.host_config.get("model") or {}
        provider, name = model.get("provider"), model.get("default") or model.get("model")
        if _is_auto(provider) or not name:
            return None
        return Route(provider, name)

    # -- plugin hooks (Hermes v1.0.0) --

    def has_hook(self, name: str) -> bool:
        return not self.safe_worker and bool(self.hooks.get(name))

    def invoke_hook(self, name: str, **kwargs: Any) -> list[Any]:
        """Run every callback, isolating failures, like ``hermes_cli.plugins.invoke_hook``."""
        if self.safe_worker:
            return []
        results = []
        for callback in list(self.hooks.get(name, [])):
            try:
                results.append(callback(**kwargs))
            except Exception:
                pass
        return results

    def safe_worker_enabled(self) -> bool:
        return self.safe_worker

    def main_fallback_opt_out(self, key: str) -> Optional[bool]:
        return None  # Hermes v1.0.0 has no per-task allow_main_fallback

    def get_plugin_error_classification(self, **kwargs: Any) -> Optional[dict[str, Any]]:
        """First valid ``transform_api_error_classification`` verdict, sanitised; else None."""
        for result in self.invoke_hook(CLASSIFICATION_HOOK, **kwargs):
            reason = result.get("reason") if isinstance(result, dict) else None
            try:
                reason = reason if isinstance(reason, FailoverReason) else FailoverReason(str(reason).strip().lower())
            except ValueError:
                continue
            winner: dict[str, Any] = {"reason": reason}
            for key in ("retryable", "should_compress", "should_rotate_credential", "should_fallback"):
                if key in result:
                    winner[key] = bool(result[key])
            if isinstance(result.get("message"), str) and result["message"].strip():
                winner["message"] = result["message"].strip()[:500]
            return winner
        return None

    def classify_api_error(self, error: BaseException, *, provider: str = "", model: str = "",
                           **_: Any) -> ClassifiedError:
        """Plugin hooks first, then the status of a ``ProviderError``."""
        status = getattr(error, "status_code", None)
        plugin = self.get_plugin_error_classification(
            provider=provider, model=model, status_code=status, error_type=type(error).__name__,
            error_message=str(error), error=error,
        )
        if plugin is not None:
            hints = {k: plugin[k] for k in ("retryable", "should_compress", "should_rotate_credential",
                                            "should_fallback") if k in plugin}
            context = {"hook_declines_fallback": True} if plugin.get("should_fallback") is False else {}
            return ClassifiedError(plugin["reason"], status, provider, model, plugin.get("message", str(error)),
                                   context, **hints)
        if isinstance(error, TimeoutError):
            reason = FailoverReason.timeout
        else:
            reason = {429: FailoverReason.rate_limit, 400: FailoverReason.format_error, 401: FailoverReason.auth}.get(
                status, FailoverReason.server_error if isinstance(status, int) and status >= 500 else FailoverReason.unknown)
        falls_back = bool(getattr(error, "falls_back", False))
        return ClassifiedError(reason, status, provider, model, str(error), {},
                               retryable=bool(getattr(error, "transient", False)), should_fallback=falls_back)

    def resolve_task(self, key: str) -> ResolvedTask:
        cfg = self.effective_task_config(key)
        model = "" if _is_auto(cfg.get("model")) else str(cfg["model"])
        return ResolvedTask(
            key=key, provider=str(cfg.get("provider") or "auto").strip() or "auto", model=model,
            base_url=str(cfg.get("base_url") or ""), api_key=str(cfg.get("api_key") or ""),
            key_env=str(cfg.get("key_env") or ""), timeout=float(cfg.get("timeout") or DEFAULT_AUX_TIMEOUT),
            fallback_chain=tuple(dict(e) for e in (cfg.get("fallback_chain") or [])),
        )


class FakeLlm:
    """Scripted ``ctx.llm`` with Hermes routing, fallback and transient retries.

    ``script`` queues the answer a successful request returns; ``route_fails`` makes
    requests to one provider and model fail. Every physical request is recorded.
    """

    def __init__(self, aux_tasks: Optional[dict[str, dict[str, Any]]] = None, plugin_id: str = "relatedb-memory",
                 host: Optional[FakeHost] = None) -> None:
        self.host = host or FakeHost(aux_tasks)
        self._aux_tasks = self.host.aux_tasks
        self._plugin_id = plugin_id
        self._queue: list[dict[str, Any]] = []
        self._failures: dict[tuple[str, str], list[Any]] = {}
        self._base_urls: dict[tuple[str, str], str] = {}
        self.calls: list[LlmCall] = []
        self.usage = PluginLlmUsage()

    def script(self, parsed: Any = None, *, text: Optional[str] = None, usage: Optional[PluginLlmUsage] = None,
               provider: Optional[str] = None, model: Optional[str] = None) -> "FakeLlm":
        """Queue one response. ``parsed`` is serialised to ``text`` unless ``text`` is given.

        ``provider`` and ``model`` default to the route that answers.
        """
        if text is None:
            text = json.dumps(parsed)
        self._queue.append(dict(parsed=parsed, text=text, usage=usage, provider=provider, model=model))
        return self

    def route_fails(self, provider: str, model: str, error: ProviderError, *, times: Optional[int] = None) -> "FakeLlm":
        """Requests to ``provider``/``model`` raise ``error``: ``times`` times, or always when None."""
        self._failures[(provider, model)] = [error, times]
        return self

    def serve_from(self, provider: str, model: str, base_url: str) -> "FakeLlm":
        """Requests to ``provider``/``model`` reach ``base_url`` (what ``pre_auxiliary_call`` reports)."""
        self._base_urls[(provider, model)] = base_url
        return self

    @property
    def pending(self) -> int:
        return len(self._queue)

    def assert_exhausted(self) -> None:
        assert not self._queue, f"{len(self._queue)} scripted LLM response(s) were never consumed"

    def _plan(self, slot: str, provider: Optional[str], model: Optional[str]) -> list[Route]:
        """The routes Hermes tries in order."""
        host = self.host
        chat = host.chat_route()
        chain: list[dict[str, Any]] = []
        explicit = False
        route: Optional[Route] = None
        if provider or (model and not _is_auto(model)):  # call arguments come first
            route = Route(provider or (chat.provider if chat else ""), model or (chat.model if chat else ""))
            explicit = True
        elif slot and slot.lower() != "auto":
            cfg = host.effective_task_config(slot)
            chain = list(cfg.get("fallback_chain") or [])
            cfg_provider, cfg_model = cfg.get("provider"), cfg.get("model")
            no_client = str(cfg_provider).lower() in ("custom", "openrouter") and not (
                cfg.get("base_url") or cfg.get("api_key") or cfg.get("key_env"))
            if not (_is_auto(cfg_provider) or no_client):
                name = "" if _is_auto(cfg_model) else cfg_model
                if not name and chat:
                    name = chat.model  # a provider without a model is sent the chat model's name
                route, explicit = Route(cfg_provider, name), True
        if route is None:  # the auto route: the main provider and the main chat model
            if chat is None:
                raise AuxiliaryClientUnavailable("no auxiliary provider and no main chat model is configured")
            route = chat
        plan = [route]
        for entry in chain:
            plan.append(Route(entry.get("provider", ""), entry.get("model", "")))
        if explicit:
            if chat is not None:  # implicit main-model fallback: no opt-out in v0.23.6
                plan.append(chat)
        else:
            for entry in host.host_config.get("fallback_providers") or []:
                plan.append(Route(entry.get("provider", ""), entry.get("model", "")))
        deduped: list[Route] = []
        for item in plan:
            if item not in deduped:
                deduped.append(item)
        return deduped

    def complete_structured(
        self, *, instructions: str, input: Sequence[Any], json_schema: Optional[Any] = None,
        json_mode: bool = False, schema_name: Optional[str] = None, system_prompt: Optional[str] = None,
        provider: Optional[str] = None, model: Optional[str] = None, temperature: Optional[float] = None,
        max_tokens: Optional[int] = None, timeout: Optional[float] = None, agent_id: Optional[str] = None,
        profile: Optional[str] = None, purpose: Optional[str] = None, task: Optional[str] = None,
    ) -> PluginLlmStructuredResult:
        slot = (task or "").strip()
        if slot and slot.lower() != "auto" and slot not in self._aux_tasks:
            raise PluginLlmTrustError(
                f"Plugin {self._plugin_id!r} cannot route through auxiliary task {slot!r}: "
                "it was not registered via ctx.register_auxiliary_task()"
            )
        slot_timeout = None
        if slot and slot.lower() != "auto":
            slot_timeout = self.host.effective_task_config(slot).get("timeout")
        effective_timeout = float(timeout if timeout is not None else (slot_timeout or DEFAULT_AUX_TIMEOUT))
        plan = self._plan(slot, provider, model)
        retries = self.host.transient_retries
        first_error: Optional[ProviderError] = None
        slot_url = str(self.host.effective_task_config(slot).get("base_url") or "") if slot in self._aux_tasks else ""

        def observe(route: Route, retry_count: int) -> None:
            if not (slot and slot.lower() != "auto" and self.host.has_hook(PRE_AUXILIARY_CALL)):
                return
            base_url = self._base_urls.get((route.provider, route.model), slot_url if route == plan[0] else "")
            payload = dict(aux_task=slot, provider=route.provider, model=route.model, base_url=base_url,
                           retry_count=retry_count)
            context = contextvars.copy_context()  # Hermes runs bounded observers on a worker thread
            worker = threading.Thread(target=context.run,
                                      args=(lambda: self.host.invoke_hook(PRE_AUXILIARY_CALL, **payload),))
            worker.start()
            worker.join()

        def attempt(route: Route, retry_count: int = 0) -> PluginLlmStructuredResult:
            observe(route, retry_count)
            self.calls.append(LlmCall(instructions, tuple(input), json_schema, json_mode, schema_name,
                                      system_prompt, provider, model, temperature, max_tokens, timeout,
                                      agent_id, profile, purpose, task, route.provider, route.model,
                                      effective_timeout))
            failure = self._failures.get((route.provider, route.model))
            if failure is not None and (failure[1] is None or failure[1] > 0):
                if failure[1] is not None:
                    failure[1] -= 1
                raise failure[0]
            if not self._queue:
                raise UnscriptedLlmCall(
                    f"unscripted ctx.llm.complete_structured call #{len(self.calls)} "
                    f"(purpose={purpose!r}, task={task!r}); queue a response with ctx.llm.script(...)"
                )
            return self._answer(self._queue.pop(0), route, json_mode, json_schema, agent_id, purpose, profile,
                                schema_name, slot)

        for index, route in enumerate(plan):
            tries = 1 + retries if index == 0 else 1
            for retry_count in range(tries):
                try:
                    return attempt(route, retry_count)
                except ProviderError as exc:
                    if first_error is None:
                        first_error = exc
                    verdict = self.host.classify_api_error(exc, provider=route.provider, model=route.model)
                    if verdict.error_context.get("hook_declines_fallback"):
                        if exc.transient and retry_count + 1 < tries:
                            continue  # same-model retries still happen
                        raise  # a hook declined fallback: no other rung is tried
                    if index == 0 and not exc.falls_back:
                        raise  # 400 and 401 never fall back
                    if not exc.transient:
                        break  # 429: no same-model retry, move on
        assert first_error is not None
        raise first_error

    def _answer(self, scripted, route, json_mode, json_schema, agent_id, purpose, profile, schema_name, slot):
        usage = scripted["usage"] or PluginLlmUsage(input_tokens=10, output_tokens=5)
        if not usage.total_tokens:
            # Copy: never mutate an object the test passed in and may reuse.
            usage = replace(usage, total_tokens=usage.input_tokens + usage.output_tokens)
        for name in ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens"):
            setattr(self.usage, name, getattr(self.usage, name) + getattr(usage, name))
        if usage.cost_usd is not None:
            self.usage.cost_usd = (self.usage.cost_usd or 0.0) + usage.cost_usd
        parsed, is_json = None, False
        if json_mode or json_schema is not None:
            parsed = scripted["parsed"]
            is_json = parsed is not None
            if not is_json:
                # Like the real host, parse scripted raw text; text that is not JSON stays text.
                try:
                    parsed = json.loads(scripted["text"])
                    is_json = True
                except ValueError:
                    parsed = None
        return PluginLlmStructuredResult(
            text=scripted["text"], provider=scripted["provider"] or route.provider,
            model=scripted["model"] or route.model,
            agent_id=agent_id or "default", usage=usage, parsed=parsed,
            content_type="json" if is_json else "text",
            audit={"plugin_id": self._plugin_id, "purpose": purpose or "", "profile": profile or "",
                   "schema_name": schema_name or "", "task": slot if slot.lower() != "auto" else ""},
        )


@dataclass(frozen=True)
class IdleTaskSpec:
    name: str
    fn: Callable[[IdleTaskRun], Optional[str]]
    interval_hours: float
    min_idle_hours: float
    first_run: str


class FakePluginContext:
    """Stand-in for the Hermes ``PluginContext`` a plugin's ``register(ctx)`` receives."""

    def __init__(self, clock: Optional[FakeClock] = None, plugin_id: str = "relatedb-memory") -> None:
        self.plugin_id = plugin_id
        self.clock = clock or FakeClock()
        self.host = FakeHost()
        self.aux_tasks: dict[str, dict[str, Any]] = self.host.aux_tasks
        self.idle_tasks: dict[str, IdleTaskSpec] = {}
        self.hooks: dict[str, list[Callable[..., Any]]] = self.host.hooks
        self.llm = FakeLlm(plugin_id=plugin_id, host=self.host)
        self._runs: dict[str, tuple[Optional[datetime], int]] = {}

    @property
    def host_config(self) -> dict[str, Any]:
        """The user's Hermes config: ``model``, ``auxiliary`` (slot blocks and ``transient_retries``),
        ``fallback_providers``. Scenarios write the user's choices here, never into plugin defaults."""
        return self.host.host_config

    def effective_task_config(self, key: str) -> dict[str, Any]:
        return self.host.effective_task_config(key)

    def resolve_task(self, key: str) -> ResolvedTask:
        """Read the slot's route without sending anything (the host offers this only through
        private helpers or the raw config)."""
        return self.host.resolve_task(key)

    def register_hook(self, hook_name: str, callback: Callable[..., Any]) -> None:
        """``PluginContext.register_hook``: callbacks run in registration order."""
        if not callable(callback):
            raise ValueError(f"hook {hook_name!r}: callback must be callable")
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_idle_task(
        self, name: str, fn: Callable[[IdleTaskRun], Optional[str]], *, interval_hours: float,
        min_idle_hours: float = 2.0, first_run: str = "defer",
    ) -> IdleTaskSpec:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ValueError(f"idle task name {name!r} must match {_NAME_RE.pattern}")
        if not callable(fn):
            raise ValueError(f"idle task {name!r}: fn must be callable")
        if first_run not in _FIRST_RUN:
            raise ValueError(f"idle task {name!r}: first_run must be one of {_FIRST_RUN}")
        try:
            interval, idle = float(interval_hours), float(min_idle_hours)
        except (TypeError, ValueError):
            raise ValueError(f"idle task {name!r}: interval_hours and min_idle_hours must be numbers") from None
        if not (math.isfinite(interval) and math.isfinite(idle)):
            raise ValueError(f"idle task {name!r}: interval_hours and min_idle_hours must be finite")
        interval = max(interval, MIN_INTERVAL_HOURS)
        spec = IdleTaskSpec(name, fn, interval, idle if idle >= 0 else 0.0, first_run)
        self.idle_tasks[name] = spec
        self._runs.pop(name, None)
        return spec

    def register_auxiliary_task(
        self, key: str, *, display_name: str, description: str,
        defaults: Optional[dict[str, Any]] = None, inherit_from: Optional[str] = None,
    ) -> dict[str, Any]:
        if not isinstance(key, str) or not _KEY_RE.match(key):
            raise ValueError(f"auxiliary task key {key!r} must match {_KEY_RE.pattern}")
        entry = dict(key=key, display_name=display_name, description=description,
                     defaults=dict(defaults or {}), inherit_from=inherit_from)
        self.aux_tasks[key] = entry
        return entry

    def fire_idle_task(self, name: str, *, idle_for_seconds: Optional[float] = None) -> Optional[str]:
        """Run a registered idle task now, as the host would once it is due.

        Does not enforce ``interval_hours`` or ``min_idle_hours``; tests assert
        those through ``idle_tasks[name]`` and the clock. ``idle_for_seconds``
        defaults to ``min_idle_hours`` of the spec.
        """
        if name not in self.idle_tasks:
            raise KeyError(f"no idle task {name!r} registered; have {sorted(self.idle_tasks)}")
        spec = self.idle_tasks[name]
        last, count = self._runs.get(name, (None, 0))
        idle = spec.min_idle_hours * 3600 if idle_for_seconds is None else idle_for_seconds
        run = IdleTaskRun(name=name, idle_for_seconds=float(idle),
                          last_run_at=last.isoformat() if last else None, run_count=count)
        try:
            return spec.fn(run)
        finally:
            # The real host records the run whether ``fn`` returns or raises. It logs the
            # exception; this fake re-raises it so a failing task fails the test.
            self._runs[name] = (self.clock.now(), count + 1)
