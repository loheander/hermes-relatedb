"""Read the Dream Mode model route without a model call (ADR-0010).

Hermes offers no public API that tells a plugin which provider and model an
auxiliary task resolves to. This adapter reads it, in order, from:

1. ``ctx.resolve_task(key)``, when the plugin context offers it;
2. the private Hermes helpers ``agent.auxiliary_client._get_auxiliary_task_config``
   and ``_resolve_task_provider_model`` (checked against Hermes v0.23.6, commit
   a6d60eda, and v1.0.0, commit 2e0157dd);
3. the raw ``auxiliary.<key>`` block of ``<HERMES_HOME>/config.yaml``.

None of these sends anything. When every source fails, :func:`resolve_route`
raises :class:`RouteUnavailable` and Dream Mode refuses rather than guessing.
The adapter never prints or stores ``api_key``: a :class:`SlotRoute` only says
whether a credential source exists.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

_LOG = logging.getLogger(__name__)

TASK_KEY = "relatedb_consolidation"
CHECKED_AGAINST = "Hermes v0.23.6 (a6d60eda) and v1.0.0 (2e0157dd)"
#: Providers that Hermes silently answers with the chat model when they have no endpoint or credential.
NEEDS_ENDPOINT = ("custom", "openrouter")

HOW_TO_SET = (
    f"Set auxiliary.{TASK_KEY}.provider and auxiliary.{TASK_KEY}.model in the Hermes config.yaml "
    "(a custom or openrouter provider also needs base_url, api_key or key_env)."
)
FALLBACK_WARNING = (
    "Warning: if the chosen model fails (timeout, rate limit or server error), Hermes may fall back "
    "to the configured fallback models or to the chat model, which can then receive the excerpts "
    "and incur cost."
)


class RouteUnavailable(RuntimeError):
    """The route could not be read from any source."""


@dataclass(frozen=True)
class SlotRoute:
    """Where Dream Mode calls go, as configured; never carries a secret."""

    slot: str
    provider: str
    model: str
    base_url: str = ""
    has_credentials: bool = False
    timeout: float | None = None
    fallback_chain: tuple[tuple[str, str], ...] = ()
    source: str = ""
    configured_provider: str = ""  # the ``provider`` written in config.yaml when Hermes resolves it to ``custom`` (#122)

    def refusal(self) -> str | None:
        """The reason this route must not be used, or None when it is fully chosen."""
        if _is_auto(self.provider):
            return f"no Dream Mode model is chosen: auxiliary task {self.slot!r} has no provider"
        if _is_auto(self.model):
            return f"no Dream Mode model is chosen: auxiliary task {self.slot!r} has provider {self.provider!r} but no model"
        if self.provider.strip().lower() in NEEDS_ENDPOINT and not (self.base_url or self.has_credentials):
            return (
                f"auxiliary task {self.slot!r} uses provider {self.provider!r} without a base_url or credential, "
                "so Hermes would answer with the chat model"
            )
        return None

    def describe(self) -> dict[str, Any]:
        """JSON-safe view for ``--status`` and run reports."""
        reason = self.refusal()
        view: dict[str, Any] = {
            "slot": self.slot,
            "chosen": reason is None,
            "provider": self.provider,
            "model": self.model,
            "fallback_chain": [{"provider": p, "model": m} for p, m in self.fallback_chain],
        }
        if self.configured_provider:
            view["configured_provider"] = self.configured_provider
            view["provider_note"] = (
                f"Hermes reports provider 'custom' because the slot sets base_url; the configured provider "
                f"{self.configured_provider!r} and its base_url are kept."
            )
        if reason is not None:
            view["message"] = f"{reason[:1].upper()}{reason[1:]}. {HOW_TO_SET}"
        else:
            view["warning"] = FALLBACK_WARNING
        return view

    def report_lines(self) -> list[str]:
        """Human-readable lines naming the slot, the target and the fallbacks."""
        lines = [f"Dream Mode model: auxiliary task {self.slot}, provider {self.provider}, model {self.model}."]
        for provider, model in self.fallback_chain:
            lines.append(f"Configured fallback: provider {provider}, model {model}.")
        lines.append(FALLBACK_WARNING)
        return lines


def _is_auto(value: Any) -> bool:
    return value is None or not str(value).strip() or str(value).strip().lower() == "auto"


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def normalise_base_url(value: Any) -> str:
    """A base URL in a form two spellings of the same endpoint share: scheme and host
    lower-cased, no trailing slash, no fragment. Empty for an empty value."""
    text = _text(value)
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme and parts.netloc:
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))
    return text.rstrip("/")


def _chain(value: Any) -> tuple[tuple[str, str], ...]:
    entries = []
    for entry in value or ():
        if isinstance(entry, Mapping):
            entries.append((_text(entry.get("provider")), _text(entry.get("model"))))
    return tuple(entries)


def _timeout(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _from_context(ctx: Any, key: str) -> SlotRoute | None:
    resolver = getattr(ctx, "resolve_task", None)
    if not callable(resolver):
        return None
    resolved = resolver(key)
    return SlotRoute(
        slot=key,
        provider=_text(getattr(resolved, "provider", "")),
        model="" if _is_auto(getattr(resolved, "model", "")) else _text(getattr(resolved, "model", "")),
        base_url=_text(getattr(resolved, "base_url", "")),
        has_credentials=bool(_text(getattr(resolved, "api_key", "")) or _text(getattr(resolved, "key_env", ""))),
        timeout=_timeout(getattr(resolved, "timeout", None)),
        fallback_chain=_chain(getattr(resolved, "fallback_chain", ())),
        source="context",
    )


def _from_hermes(key: str) -> SlotRoute | None:
    try:
        from agent import auxiliary_client  # type: ignore[import-not-found]
    except ImportError:
        return None
    get_config = getattr(auxiliary_client, "_get_auxiliary_task_config", None)
    resolve = getattr(auxiliary_client, "_resolve_task_provider_model", None)
    if not (callable(get_config) and callable(resolve)):
        raise RouteUnavailable(f"the Hermes route helpers moved (adapter checked against {CHECKED_AGAINST})")
    cfg = get_config(key) or {}
    provider, model, base_url, api_key, _mode = resolve(key)
    has_key_source = bool(_text(cfg.get("api_key")) or _text(cfg.get("key_env")) or _text(cfg.get("api_key_env")))
    configured = _text(cfg.get("provider"))
    relabelled = (
        _text(provider).lower() == "custom" and not _is_auto(configured) and configured.lower() != "custom"
        and not configured.lower().startswith("custom:")
    )
    return SlotRoute(
        slot=key,
        provider=_text(provider) or "auto",
        model="" if _is_auto(model) else _text(model),
        base_url=_text(base_url) or _text(cfg.get("base_url")),
        has_credentials=bool(api_key) or has_key_source,
        timeout=_timeout(cfg.get("timeout")),
        fallback_chain=_chain(cfg.get("fallback_chain")),
        source="hermes",
        configured_provider=configured if relabelled else "",
    )


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def _from_raw_config(key: str) -> SlotRoute:
    path = _hermes_home() / "config.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        data = {}
    except (OSError, yaml.YAMLError) as exc:
        raise RouteUnavailable(f"cannot read {path}: {exc}") from exc
    auxiliary = data.get("auxiliary") if isinstance(data, Mapping) else None
    block = auxiliary.get(key) if isinstance(auxiliary, Mapping) else None
    block = block if isinstance(block, Mapping) else {}
    return SlotRoute(
        slot=key,
        provider=_text(block.get("provider")) or "auto",
        model="" if _is_auto(block.get("model")) else _text(block.get("model")),
        base_url=_text(block.get("base_url")),
        has_credentials=bool(_text(block.get("api_key")) or _text(block.get("key_env"))),
        timeout=_timeout(block.get("timeout")),
        fallback_chain=_chain(block.get("fallback_chain")),
        source="config",
    )


def resolve_route(ctx: Any = None, key: str = TASK_KEY) -> SlotRoute:
    """Read the route of ``key`` without sending anything; raise :class:`RouteUnavailable` on failure."""
    try:
        route = _from_context(ctx, key) if ctx is not None else None
        if route is None:
            route = _from_hermes(key)
        if route is None:
            route = _from_raw_config(key)
    except RouteUnavailable:
        raise
    except Exception as exc:
        raise RouteUnavailable(f"{type(exc).__name__}: {exc}") from exc
    return route
