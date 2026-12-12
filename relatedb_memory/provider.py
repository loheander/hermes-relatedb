"""RelateDB memory provider entry point."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import logging
import re
import shutil
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import capture as _capture
from . import config as _config
from .embedder import Embedder, chunk_text, get_embedder
from .schema import CAPTURED_ORIGINS as _CAPTURED_ORIGINS
from .schema import OBSERVATION_ORIGINS as _OBSERVATION_ORIGINS
from .store import DECISION_SLOT_PREFIX, PATTERN_SLOT_PREFIX, RelateStore, visible_in_scope

_LOG = logging.getLogger(__name__)

# Hermes built-in memory targets; each file holds many entries (one slot per entry).
_BUILTIN_TARGETS = frozenset({"user", "memory"})


try:  # Hermes runtime is optional at import time.
    from agent.memory_provider import (
        MemoryProvider as _Base,
        RecallStatus,
        is_trivial_prompt as _hermes_is_trivial_prompt,
        spawn_context_thread as _hermes_spawn_context_thread,
    )
except ImportError:  # pragma: no cover - exercised when Hermes is absent

    @dataclass(frozen=True)
    class RecallStatus:  # type: ignore[no-redef]
        provider_label: str
        count: int

    _hermes_is_trivial_prompt = None
    _hermes_spawn_context_thread = None

    class _Base(ABC):  # type: ignore[no-redef]
        """Minimal stand-in so the package imports without Hermes Agent."""

        @property
        @abstractmethod
        def name(self) -> str: ...

        @abstractmethod
        def is_available(self) -> bool: ...

        @abstractmethod
        def initialize(self, session_id: str, **kwargs: Any) -> None: ...

        @abstractmethod
        def get_tool_schemas(self) -> list[dict[str, Any]]: ...


_TRIVIAL_TOKENS = frozenset(
    {
        "ok",
        "okay",
        "k",
        "yes",
        "no",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "hi",
        "hello",
        "hey",
        "bye",
        "sure",
        "cool",
        "great",
        "nice",
        "got it",
    }
)

_STATIC_SYSTEM_PROMPT = (
    "RelateDB bi-temporal memory is active. Use `relatedb_remember` to store durable "
    "facts, `relatedb_correct` when the user says a stored fact is wrong, `relatedb_recall` to search "
    "active memories, `relatedb_as_of` to audit historical state, and `relatedb_provenance` to "
    "inspect supporting episodes."
)


_NON_PRIMARY_CONTEXTS = frozenset({"subagent", "cron", "flush"})

_MUTATING_CYPHER_RE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|LOAD)\b",
    re.IGNORECASE,
)


def _strip_cypher_literals_and_comments(query: str) -> str:
    # Remove single/double-quoted literals, backticked identifiers, and // or /* */ comments.
    cleaned = re.sub(r"//[^\n]*", " ", query)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"'(?:\\.|[^'\\])*'", "''", cleaned)
    cleaned = re.sub(r'"(?:\\.|[^"\\])*"', '""', cleaned)
    cleaned = re.sub(r"`(?:\\.|[^`\\])*`", "``", cleaned)
    return cleaned


def _validate_read_only_cypher(query: str) -> None:
    if not query or not query.strip():
        raise ValueError("Cypher query must not be empty")
    stripped = _strip_cypher_literals_and_comments(query)
    if ";" in stripped.strip().rstrip(";"):
        raise ValueError("Multiple Cypher statements are not allowed")
    match = _MUTATING_CYPHER_RE.search(stripped)
    if match:
        raise ValueError(f"Mutating Cypher keyword {match.group(0).upper()!r} is not allowed in read-only mode")


#: Upper bound for ``relatedb_recall``'s ``k``; a larger request is clamped to it (#137).
MAX_RECALL_K = 50

_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "relatedb_remember",
            "description": (
                "Store or update a durable fact in RelateDB memory, superseding any open fact in the same slot. "
                "Prefer this over the built-in `memory` tool for facts with a stable, natural key that a later "
                "value replaces (a preference, an owner, a current status, a version). To update such a fact, "
                "reuse its slot. Keep free-form notes without such a key in the built-in `memory` tool."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The fact text to remember."},
                    "slot": {
                        "type": "string",
                        "description": (
                            "Stable key for the fact: short, lowercase, '/'-separated, general to specific, "
                            "the same across sessions (e.g. 'prefs/editor', 'project/<slug>/owner')."
                        ),
                    },
                    "about": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional entity keys as 'type:value' (e.g. 'person:ada', 'repo:my-service'), identical across sessions.",
                    },
                    "valid_from": {"type": "string", "description": (
                            "Optional ISO-8601 date or timestamp (an offset is allowed) from which the fact is true; "
                            "stored as UTC, a date means midnight UTC, an invalid value is refused."
                        ),},
                },
                "required": ["text", "slot"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_forget",
            "description": "Close an active fact in a slot or by fact_id without deleting history.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot": {"type": "string", "description": "Slot to retract."},
                    "fact_id": {"type": "string", "description": "Specific fact ID to close."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_correct",
            "description": (
                "Record an explicit user correction: the user has said that what memory holds for a slot is wrong "
                "or has changed. The new text replaces the open fact of the slot at once and the old version is "
                "kept, closed, with its history. An explicit correction outranks anything Dream Mode infers. Use "
                "it only when the user states the correction; use `relatedb_remember` for an ordinary update."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "slot": {"type": "string", "description": "Slot of the fact being corrected."},
                    "text": {"type": "string", "description": "The corrected statement."},
                },
                "required": ["slot", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_recall",
            "description": "Search active memories semantically using pre-filtered vector recall.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language query."},
                    "k": {
                        "type": "integer",
                        "description": f"Maximum number of results, at most {MAX_RECALL_K} (larger values are capped).",
                        "default": 8,
                        "minimum": 1,
                        "maximum": MAX_RECALL_K,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_as_of",
            "description": (
                "Audit bi-temporal state for a slot at timestamp 'on' (trueOn vs believedOn). "
                "Shows only slots visible in the session's project scope, as recall does."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "slot": {"type": "string", "description": "Slot to inspect."},
                    "on": {"type": "string", "description": (
                            "ISO-8601 date or timestamp to query (an offset is allowed); compared as UTC, "
                            "a date means midnight UTC."
                        ),},
                },
                "required": ["slot", "on"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_provenance",
            "description": (
                "Trace the supersession lineage and supporting episodes for a slot or fact_id. "
                "Shows only facts visible in the session's project scope, as recall does."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "slot": {"type": "string", "description": "Slot to trace."},
                    "fact_id": {"type": "string", "description": "Fact ID to trace."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "relatedb_cypher",
            "description": (
                "Execute a read-only Cypher query against the RelateDB memory graph, on a connection "
                "that cannot write. This is an "
                "unscoped admin tool: it is not filtered by project scope and can read every "
                "project's decisions and patterns. Use relatedb_recall, relatedb_as_of or "
                "relatedb_provenance for scope-filtered reads."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Read-only Cypher query."},
                    "params": {"type": "object", "description": "Optional query parameters."},
                },
                "required": ["query"],
            },
        },
    },
]


_RESERVED_SLOT_PREFIXES = (DECISION_SLOT_PREFIX, PATTERN_SLOT_PREFIX)


def _reserved_slot_error(slot: str) -> str | None:
    """A rejection message when ``slot`` is under a prefix only Dream Mode may write (ADR-0019)."""
    for prefix in _RESERVED_SLOT_PREFIXES:
        if slot.strip().startswith(prefix):
            return json.dumps(
                {"error": f"The slot prefix '{prefix}' is reserved for Dream Mode; choose another slot."}
            )
    return None


class _ToolArgError(ValueError):
    """A tool argument is missing or invalid; the message names it and goes back to the agent as JSON."""


def _tool_error(message: str) -> str:
    return json.dumps({"error": message})


def _require_str(args: dict[str, Any], name: str) -> str:
    """The required string argument ``name``; raises ``_ToolArgError`` when missing, not a string or blank."""
    value = args.get(name)
    if value is None:
        raise _ToolArgError(f"Missing required argument '{name}'")
    if not isinstance(value, str):
        raise _ToolArgError(f"Argument '{name}' must be a string")
    if not value.strip():
        raise _ToolArgError(f"Argument '{name}' must not be empty")
    return value


def _optional_str(args: dict[str, Any], name: str) -> str | None:
    """The optional string argument ``name`` (None or empty counts as absent)."""
    value = args.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _ToolArgError(f"Argument '{name}' must be a string")
    return value


def _normalize_timestamp(value: Any, name: str) -> str:
    """Parse a date or ISO-8601 timestamp and return it as UTC ``YYYY-MM-DDTHH:MM:SSZ`` (#137).

    A date-only value means midnight UTC and a timestamp without an offset is read as UTC. The
    result is the format the store writes, so stored and queried times compare correctly as text.
    """
    if not isinstance(value, str) or not value.strip():
        raise _ToolArgError(f"Argument '{name}' must be an ISO-8601 date or timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise _ToolArgError(
            f"Argument '{name}' is not a valid ISO-8601 date or timestamp: {value!r}"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _builtin_slot(target: str, entry_text: str) -> str:
    digest = hashlib.sha256(entry_text.strip().encode("utf-8")).hexdigest()[:16]
    return f"builtin/{target}/{digest}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_trivial_prompt(query: str) -> bool:
    if _hermes_is_trivial_prompt is not None:
        return bool(_hermes_is_trivial_prompt(query))
    stripped = query.strip()
    if not stripped or stripped.startswith("/"):
        return True
    normalized = stripped.rstrip(".!?,").lower()
    return normalized in _TRIVIAL_TOKENS


def _spawn_bg(target: Any, name: str) -> threading.Thread:
    if _hermes_spawn_context_thread is not None:
        thread = _hermes_spawn_context_thread(target=target, name=name, daemon=True)
    else:
        thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    return thread


def _format_recall_block(hits: list[dict[str, Any]]) -> str:
    lines = ["[RelateDB Memory]"]
    for hit in hits:
        if hit.get("unconfirmed"):
            lines.append(f"- {hit['text']} for {hit['slot']} (slot={hit['slot']}; a Dream run was rolled back)")
            continue
        if hit.get("kind") == "pattern":
            # A pattern is only ever an unconfirmed inference with its source count (ADR-0014).
            lines.append(f"- Inference (not confirmed, {hit.get('support') or 0} sources): {hit['text']}")
            continue
        line = f"- {hit['text']}"
        meta: list[str] = []
        if hit.get("slot"):
            meta.append(f"slot={hit['slot']}")
        if hit.get("about"):
            meta.append(f"about={','.join(hit['about'])}")
        learned = hit.get("learnedFrom") or {}
        origin = hit.get("origin") or learned.get("kind")
        if origin:
            label = f"from={origin}"
            if origin in _CAPTURED_ORIGINS:
                label += " transcript, unconfirmed"
            meta.append(label)
        if hit.get("kind") and hit.get("origin") in _OBSERVATION_ORIGINS:
            meta.append(f"kind={hit['kind']}")
            if hit.get("speaker"):
                meta.append(f"speaker={hit['speaker']}")
            if hit.get("support"):
                meta.append(f"support={hit['support']}")
        if hit.get("conflicts"):
            meta.append(f"conflict=unresolved with {', '.join(hit['conflicts'])}")
        if (hit.get("seen") or 0) > 1:
            meta.append(f"seen={hit['seen']}")
        if hit.get("replaced"):
            meta.append(f"replaces={'; '.join(hit['replaced'])}")
        if meta:
            line += f" ({'; '.join(meta)})"
        lines.append(line)
    return "\n".join(lines)


class RelateDBMemoryProvider(_Base):
    """Per-instance state only; no module-level mutable profile state."""

    def __init__(self) -> None:
        self._session_id: str | None = None
        self._agent_context: str = "primary"
        self._init_kwargs: dict[str, Any] = {}
        self._config: _config.RelateDBConfig | None = None
        self._embedder: Embedder | None = None
        self._store: RelateStore | None = None
        self._prefetch_lock = threading.Lock()
        self._scope: str | None = None
        self._sync_lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._prefetch_thread: threading.Thread | None = None
        self._sync_threads: list[threading.Thread] = []
        self._prefetch_cache: tuple[str, list[dict[str, Any]]] | None = None
        self._last_recall_status: RecallStatus | None = None

    @property
    def name(self) -> str:
        return _config.PROVIDER_NAME

    def is_available(self) -> bool:
        """True when the ``relate`` module or CLI is present; never imports it or touches the network."""
        return self._relate_installed()

    @staticmethod
    def _relate_installed() -> bool:
        try:
            if importlib.util.find_spec("relate") is not None:
                return True
        except (ImportError, ValueError):
            pass
        return shutil.which("relate") is not None

    def unavailable_reason(self) -> str:
        if self._relate_installed():
            return ""
        return "relate-db is not installed: run `pip install relate-db` (or `uv add relate-db`) in the Hermes environment."

    @property
    def config(self) -> _config.RelateDBConfig:
        if self._config is None:
            raise RuntimeError("relatedb provider not initialized with hermes_home")
        return self._config

    def _ensure_store(self) -> RelateStore:
        with self._store_lock:
            if self._store is None:
                if self._config is None:
                    raise RuntimeError("relatedb store not initialized with hermes_home")
                embedder = self._embedder
                if embedder is None:
                    embedder = get_embedder(self._config.embedding_model)
                    self._embedder = embedder
                self._store = RelateStore.open(self._config, embedding_dim=embedder.dim)
                self._start_daily_prune(self._store)
            return self._store

    @property
    def store(self) -> RelateStore:
        return self._ensure_store()

    @property
    def embedder(self) -> Embedder:
        """The embedder of this profile; loaded on first use."""
        if self._embedder is None:
            self._embedder = get_embedder(self.config.embedding_model)
        return self._embedder

    def active_config(self) -> _config.RelateDBConfig | None:
        """The resolved config once ``initialize`` bound a profile, else None."""
        return self._config

    @property
    def scope(self) -> str | None:
        """The session's project scope (ADR-0013); None when no project was configured."""
        return self._scope

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        self._session_id = session_id
        self._agent_context = str(kwargs.get("agent_context", "primary"))
        self._init_kwargs = dict(kwargs)
        hermes_home = kwargs.get("hermes_home")
        embedder = kwargs.get("embedder")
        # Bind strictly to the profile Hermes passes in; never fall back to ~/.hermes.
        self._config = _config.resolve_config(hermes_home) if hermes_home else None
        self._embedder = embedder
        if self._config is not None and self._embedder is None:
            self._embedder = get_embedder(self._config.embedding_model)
        self._scope = self._resolve_scope(kwargs.get("project"))

    def _start_daily_prune(self, store: RelateStore) -> None:
        """When a session first opens its store, close captured facts that are due, at most once a day (ADR-0024).

        Runs in the background for a primary session and needs no Dream Mode. A failure is logged only.
        """
        config = self._config
        if config is None or self._session_id is None or self._agent_context != "primary":
            return
        if not (config.capture_ttl_days or config.capture_max_open or (config.dream and config.capture_close_on_promotion)):
            return

        def _worker() -> None:
            try:
                _capture.prune_daily(store, config)
            except Exception:
                _LOG.warning("relatedb: the daily capture prune failed", exc_info=True)

        thread = _spawn_bg(_worker, name="relatedb-capture-prune")
        with self._sync_lock:
            self._sync_threads = [t for t in self._sync_threads if t.is_alive()]
            self._sync_threads.append(thread)

    def _resolve_scope(self, project: Any) -> str | None:
        """The session scope from explicit configuration only (ADR-0013).

        Order: the ``project=`` argument of ``initialize``, then ``project`` / ``RELATEDB_PROJECT``.
        ``agent_workspace`` is never used. An invalid explicit value leaves the session unscoped,
        which recalls no project decision.
        """
        if isinstance(project, str) and not project.strip():
            project = None
        if project is not None:
            try:
                return _config.parse_scope(project, "project")
            except ValueError:
                _LOG.warning("relatedb: ignoring invalid project %r; the session has no project scope", project)
                return None
        return self._config.project if self._config is not None else None

    def system_prompt_block(self) -> str:
        """The fixed tool guidance, plus the maintained context of the session's project (ADR-0013).

        Hermes reads this block when a session starts, so a fresh session starts with its project's
        decisions and approved preferences within ``dream_context_chars``, however the first prompt
        reads. With Dream Mode off, no project scope or an empty context, the block is the fixed text.
        A failure to build the context is logged and leaves the fixed text.
        """
        config = self._config
        if config is None or not config.dream or self._scope is None:
            return _STATIC_SYSTEM_PROMPT
        try:
            context = self.dream_context()
        except Exception:
            _LOG.warning("relatedb: could not build the maintained context; using the fixed prompt", exc_info=True)
            return _STATIC_SYSTEM_PROMPT
        if not context:
            return _STATIC_SYSTEM_PROMPT
        return f"{_STATIC_SYSTEM_PROMPT}\n\nMaintained context for project {self._scope}:\n{context}"

    def _pattern_share(self) -> float:
        """The share of recall inferred patterns may fill: 0 unless Dream Mode and pattern inference are on (ADR-0014)."""
        config = self._config
        if config is None or not (config.dream and config.dream_patterns):
            return 0.0
        return config.dream_pattern_share

    def queue_prefetch(self, query: str, session_id: str | None = None) -> None:
        if self._config is None:
            return
        if _is_trivial_prompt(query):
            with self._prefetch_lock:
                self._prefetch_cache = None
            return

        store = self._ensure_store()
        embedder = self._embedder
        if embedder is None:
            return
        top_k = self._config.prefetch_top_k
        scope = self._scope

        def _worker() -> None:
            try:
                vec = getattr(embedder, "embed_query", embedder.embed_one)(query)
                hits = store.vector_recall(
                    vec,
                    k=top_k,
                    captured_share=self._config.captured_share,
                    dedupe=self._config.dedupe,
                    observation_share=self._config.observation_share,
                    pattern_share=self._pattern_share(),
                    scope=scope,
                )
            except Exception:
                _LOG.warning("relatedb: background prefetch failed", exc_info=True)
                return
            with self._prefetch_lock:
                self._prefetch_cache = (query, hits)

        with self._prefetch_lock:
            self._prefetch_thread = _spawn_bg(_worker, name="relatedb-prefetch")

    def flush_prefetch(self, timeout: float | None = 5.0) -> None:
        with self._prefetch_lock:
            thread = self._prefetch_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def prefetch(self, query: str, session_id: str | None = None) -> str:
        if _is_trivial_prompt(query):
            self._last_recall_status = None
            return ""
        if self._config is None:
            self._last_recall_status = None
            return ""

        store = self._ensure_store()
        embedder = self._embedder
        if embedder is None:
            self._last_recall_status = None
            return ""

        self.flush_prefetch(timeout=2.0)
        hits: list[dict[str, Any]] | None = None
        with self._prefetch_lock:
            if self._prefetch_cache is not None and self._prefetch_cache[0] == query:
                hits = self._prefetch_cache[1]
                self._prefetch_cache = None

        if hits is None:
            vec = getattr(embedder, "embed_query", embedder.embed_one)(query)
            hits = store.vector_recall(
                vec,
                k=self._config.prefetch_top_k,
                captured_share=self._config.captured_share,
                dedupe=self._config.dedupe,
                observation_share=self._config.observation_share,
                pattern_share=self._pattern_share(),
                scope=self._scope,
            )

        if not hits:
            self._last_recall_status = None
            return ""
        self._mark_recalled(store, hits)

        self._last_recall_status = RecallStatus(provider_label=_config.PROVIDER_NAME, count=len(hits))
        return _format_recall_block(hits)

    @staticmethod
    def _mark_recalled(store: RelateStore, hits: list[dict[str, Any]]) -> None:
        """Stamp the decisions a session recalled; they order the context budget (ADR-0013)."""
        ids = [h["id"] for h in hits if (h.get("slot") or "").startswith(DECISION_SLOT_PREFIX)]
        if not ids:
            return
        try:
            store.mark_recalled(ids, _utc_now_iso())
        except Exception:
            _LOG.debug("relatedb: could not stamp recalled decisions", exc_info=True)

    def dream_proposals(self) -> list[dict[str, Any]]:
        """The Dream Mode review list, pending first.

        ``USER.md`` proposals are ``{"id", "target": "USER.md", "text", "status"}``. A decision that strict
        provenance held back (ADR-0018) is listed beside them as ``{"id", "type": "decision", "target": None,
        "text", "status", "reason": "scope_unverified", "decision", "scope", "cause", "source_episode",
        "source_project"}``. ``decision`` is the model's proposed text; ``text`` is a label that never repeats
        it, so a consumer that treats ``text`` as ``USER.md`` content never sees a project decision. Resolve
        one with ``approve_held_back``, ``reassign_held_back`` or ``reject_held_back``, never with
        ``approve_dream_proposal``.
        """
        from . import heldback, scoped

        rows = scoped.list_proposals(self.store) + heldback.as_proposals(self.store)
        rows.sort(key=lambda r: r["status"] != "pending")
        return rows

    def dream_patterns(self, include_closed: bool = False) -> list[dict[str, Any]]:
        """The inferred patterns (ADR-0014): ``{"id", "topic", "scope", "text", "type": "pattern", "status", "support", "sources"}``.

        ``status`` is ``open`` or ``closed``; closed ones are listed only with ``include_closed``.
        ``support`` is the number of distinct original source episodes, ``sources`` the ids of the supporting
        observations and of those episodes. A pattern never appears in ``dream_proposals()``.
        """
        from . import patterns

        return patterns.list_patterns(self.store, include_closed=include_closed)

    def approve_dream_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Approve a proposal: the only path that writes ``USER.md`` (ADR-0013).

        The text is appended to ``USER.md`` and mirrored as an unscoped fact, so it reaches
        ``prefetch`` in every scope. Raises ``KeyError`` for an unknown id.
        """
        from . import scoped

        return scoped.approve_proposal(self, proposal_id)

    def reject_dream_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Reject a pending ``USER.md`` proposal (ADR-0023): status ``rejected``, nothing written to ``USER.md``.

        Raises ``KeyError`` for an unknown id and ``ValueError`` for an approved proposal.
        """
        from . import scoped

        return scoped.reject_proposal(self, proposal_id)

    def dream_held_back(self) -> list[dict[str, Any]]:
        """The decisions strict provenance held back for review (ADR-0018), pending first.

        ``{"id", "text", "scope", "reason", "status", ...}``: ``scope`` is the project the model named,
        ``reason`` is ``scope_unverified``, ``status`` is ``pending``, ``approved``, ``reassigned``,
        ``rejected`` or ``superseded`` (an older item resolved by a newer confirmed one). They stay
        reviewable when ``dream_strict_provenance`` is turned off, and are never recalled.
        """
        from . import heldback

        return heldback.list_held_back(self.store)

    def approve_held_back(self, held_id: str) -> dict[str, Any]:
        """Store a held back decision in the project the model named. Raises ``KeyError`` or ``ValueError``."""
        from . import heldback

        return heldback.approve(self, held_id)

    def reassign_held_back(self, held_id: str, project: str) -> dict[str, Any]:
        """Store a held back decision in any valid project scope the user chooses (ADR-0018)."""
        from . import heldback

        return heldback.reassign(self, held_id, project)

    def reject_held_back(self, held_id: str) -> dict[str, Any]:
        """Discard a held back decision; it is never recalled."""
        from . import heldback

        return heldback.reject(self, held_id)

    def approve_held_back_episode(self, episode_id: str) -> list[dict[str, Any]]:
        """Approve all pending held back decisions of one source episode, as ``approve_held_back`` does each."""
        from . import heldback

        return heldback.approve_episode(self, episode_id)

    def dream_context(self) -> str:
        """The maintained context for this session's scope, within ``dream_context_chars`` (ADR-0013).

        Empty when Dream Mode is off.
        """
        if self._config is None or not self._config.dream:
            return ""
        from . import scoped

        return scoped.maintained_context(self.store, self._scope, self._config.dream_context_chars)

    def recall_status(self) -> RecallStatus | None:
        return self._last_recall_status

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str | None = None,
        agent_context: str | None = None,
        messages: Any = None,
        turn_author: str | None = None,
    ) -> None:
        ctx = agent_context if agent_context is not None else self._agent_context
        if ctx in _NON_PRIMARY_CONTEXTS or ctx != "primary":
            return
        if self._config is None or not self._config.auto_extract:
            return
        if not (user_content or "").strip() and not (assistant_content or "").strip():
            return
        # ADR-0024: a trivial turn, a slash command or a very short one is neither an episode nor a fact.
        if not _capture.should_capture(user_content, self._config.capture_min_chars, _is_trivial_prompt):
            return

        store = self._ensure_store()
        embedder = self._embedder
        if embedder is None:
            return
        active_session = session_id or self._session_id or "default"
        now = _utc_now_iso()
        uid = uuid.uuid4().hex[:12]
        combined = f"User: {user_content}\nAssistant: {assistant_content}".strip()
        shown = (user_content or "").strip() or (assistant_content or "").strip()
        scope = self._scope

        def _worker() -> None:
            try:
                _ = store.active_slots()
                store.record_episode(
                    episode_id=f"ep-{uid}",
                    session=active_session,
                    kind="message",
                    at=now,
                    text=combined,
                    project=scope,
                )
                if self._is_repeat_capture(store, active_session, shown):
                    return  # the episode stays as provenance; an exact repeat adds no second fact
                # ADR-0020: the vector embeds exactly the text the fact shows, the user's words
                # (the assistant's only when the user said nothing); the reply stays in the episode.
                self._record_captured(
                    store,
                    embedder,
                    base_id=f"f-{uid}",
                    slot_base=f"turn/{active_session}/{uid}",
                    text=shown,
                    now=now,
                    episode_id=f"ep-{uid}",
                    origin="turn",
                )
            except Exception:
                _LOG.warning("relatedb: capturing turn %s failed", uid, exc_info=True)

        thread = _spawn_bg(_worker, name="relatedb-sync-turn")
        with self._sync_lock:
            self._sync_threads = [t for t in self._sync_threads if t.is_alive()]
            self._sync_threads.append(thread)

    @staticmethod
    def _open_captured_texts(store: RelateStore, session: str) -> list[str]:
        """The texts of the open captured facts of one session (slots ``turn/<session>/`` and ``pre_compress/<session>/``)."""
        texts: list[str] = []
        for prefix in (f"turn/{session}/", f"pre_compress/{session}/"):
            texts.extend(f["text"] or "" for f in store.open_facts_with_slot_prefix(prefix))
        return texts

    def _is_repeat_capture(self, store: RelateStore, session: str, text: str) -> bool:
        return _capture.is_repeat(text, self._open_captured_texts(store, session))

    def _record_captured(
        self,
        store: RelateStore,
        embedder: Embedder,
        *,
        base_id: str,
        slot_base: str,
        text: str,
        now: str,
        episode_id: str,
        origin: str,
    ) -> list[str]:
        """Record ``text`` as captured facts whose vector embeds exactly the fact text (ADR-0020).

        Text longer than the embedding window is split into chunks (``chunk_text``); each chunk is
        a fact of the same episode, so no text is silently cut. The first keeps ``base_id`` and
        ``slot_base``; later ones add ``-<n>`` and ``/<n>``.
        """
        chunks = [c.strip() for c in chunk_text(text)]
        chunks = [c for c in chunks if c]
        ids: list[str] = []
        for n, chunk in enumerate(chunks):
            fact_id = base_id if n == 0 else f"{base_id}-{n}"
            slot = slot_base if n == 0 else f"{slot_base}/{n}"
            store.record_fact(
                fact_id=fact_id,
                text=chunk,
                slot=slot,
                valid_from=now,
                recorded_at=now,
                episode_id=episode_id,
                embedding=embedder.embed_one(chunk),
                origin=origin,
            )
            self._flag_duplicates(store, fact_id)
            ids.append(fact_id)
        return ids

    def _flag_duplicates(self, store: RelateStore, fact_id: str) -> None:
        """Link a freshly written fact to its near-duplicates; never fails the write."""
        cfg = self._config
        if cfg is None or not cfg.dedupe:
            return
        try:
            store.dedupe_facts(cfg.dedupe_threshold, fact_ids=[fact_id])
        except Exception:
            _LOG.warning("relatedb: dedupe of %s failed", fact_id, exc_info=True)

    def flush_sync(self, timeout: float | None = 5.0) -> None:
        with self._sync_lock:
            threads = list(self._sync_threads)
            self._sync_threads.clear()
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=timeout)

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Mirror a built-in ``memory`` tool write (target ``memory`` or ``user``).

        Hermes calls this only after its built-in ``memory`` tool, whose
        ``target`` is limited to ``memory`` and ``user``. Any other target is
        logged and ignored; explicit slots are written with ``relatedb_remember``.
        """
        if self._config is None:
            return
        normalized_action = action.strip().lower()
        if normalized_action not in {"add", "replace", "patch", "remove"}:
            _LOG.warning("relatedb: on_memory_write ignores unsupported action %r", action)
            return
        raw_target = target
        target = (target or "").strip().lower()
        if target not in _BUILTIN_TARGETS:
            _LOG.warning(
                "relatedb: on_memory_write ignores target %r; only 'memory' and 'user' are mirrored",
                raw_target,
            )
            return
        if not self._config.mirror_builtin_memory:
            return
        store = self._ensure_store()
        embedder = self._embedder
        meta = metadata or {}
        now = _utc_now_iso()
        uid = uuid.uuid4().hex[:12]
        active_session = self._session_id or "default"

        # Built-in files hold many entries: one slot per entry.
        old_slot: str | None = None
        slot = _builtin_slot(target, content)
        if normalized_action == "remove":
            old_slot = self._resolve_builtin_slot(store, target, content, meta, use_content=True)
            slot = old_slot or slot
        elif normalized_action in {"replace", "patch"}:
            old_slot = self._resolve_builtin_slot(store, target, content, meta, use_content=False)

        store.record_episode(
            episode_id=f"ep-mw-{uid}",
            session=active_session,
            kind="memory_write",
            at=now,
            text=f"{action} {slot}: {content}".strip(),
            project=self._scope,
        )
        if normalized_action == "remove":
            if old_slot is None:
                _LOG.warning(
                    "relatedb: remove on %r matched no single open entry; nothing closed", target
                )
                return
            store.retract_slot(slot=slot, valid_to=now, closed_at=now)
            return
        vec = embedder.embed_one(content) if embedder is not None else None
        store.record_fact(
            fact_id=f"f-mw-{uid}",
            text=content,
            slot=slot,
            valid_from=now,
            recorded_at=now,
            episode_id=f"ep-mw-{uid}",
            embedding=vec,
            supersedes_slot=old_slot,
            origin="memory_write",
        )
        if vec is not None:
            self._flag_duplicates(store, f"f-mw-{uid}")

    @staticmethod
    def _resolve_builtin_slot(
        store: RelateStore,
        target: str,
        content: str,
        meta: dict[str, Any],
        *,
        use_content: bool,
    ) -> str | None:
        """Find the open slot of the entry a replace/patch/remove refers to, or None."""
        prefix = f"builtin/{target}/"
        open_facts = store.open_facts_with_slot_prefix(prefix)
        open_slots = {f["slot"] for f in open_facts}
        previous = meta.get("previous_content")
        candidates = [previous] if isinstance(previous, str) and previous.strip() else []
        if not candidates and use_content and content.strip():
            candidates.append(content)
        for text in candidates:
            slot = _builtin_slot(target, text)
            if slot in open_slots:
                return slot
        old_text = meta.get("old_text")
        if isinstance(old_text, str) and old_text:
            matches = [f["slot"] for f in open_facts if old_text in (f["text"] or "")]
            if len(matches) == 1:
                return matches[0]
        return None

    def on_pre_compress(self, messages: Sequence[dict[str, Any]]) -> None:
        self.flush_sync(timeout=2.0)
        if self._config is None or not messages:
            return
        store = self._ensure_store()
        embedder = self._embedder
        now = _utc_now_iso()
        uid = uuid.uuid4().hex[:12]
        active_session = self._session_id or "default"
        summary_lines = [
            f"{m.get('role', 'unknown')}: {m.get('content', '')}"
            for m in messages
            if m.get("content")
        ]
        if not summary_lines:
            return
        summary = "\n".join(summary_lines)
        store.record_episode(
            episode_id=f"ep-pc-{uid}",
            session=active_session,
            kind="pre_compress",
            at=now,
            text=summary,
            project=self._scope,
        )
        if embedder is None:
            return
        # ADR-0021: each user message is its own fact and its own vector (the fact shows what it
        # embeds); the joined range stays in the episode for provenance and Dream.
        # ADR-0024: only messages that pass the capture rules, and no exact repeats.
        seen = self._open_captured_texts(store, active_session)
        index = 0
        for message in messages:
            content = message.get("content")
            if message.get("role") != "user" or not isinstance(content, str):
                continue
            text = content.strip()
            if not _capture.should_capture(text, self._config.capture_min_chars, _is_trivial_prompt):
                continue
            if _capture.is_repeat(text, seen):
                continue
            seen.append(text)
            index += 1
            self._record_captured(
                store,
                embedder,
                base_id=f"f-pc-{uid}-{index}",
                slot_base=f"pre_compress/{active_session}/{uid}-{index}",
                text=text,
                now=now,
                episode_id=f"ep-pc-{uid}",
                origin="pre_compress",
            )

    def on_session_switch(self, new_session_id: str, *, reset: bool = False) -> None:
        if reset:
            self.flush_sync(timeout=2.0)
            self.flush_prefetch(timeout=2.0)
            with self._prefetch_lock:
                self._prefetch_cache = None
            self._last_recall_status = None
        self._session_id = new_session_id

    def on_delegation(
        self,
        task: str,
        result: str,
        *,
        child_session_id: str | None = None,
    ) -> None:
        if self._config is None:
            return
        store = self._ensure_store()
        now = _utc_now_iso()
        uid = uuid.uuid4().hex[:12]
        active_session = self._session_id or "default"
        mentions = [child_session_id] if child_session_id else []
        store.record_episode(
            episode_id=f"ep-del-{uid}",
            session=active_session,
            kind="delegation",
            at=now,
            text=f"Task: {task}\nResult: {result}",
            mentions=mentions,
            project=self._scope,
        )

    def shutdown(self) -> None:
        self.flush_prefetch(timeout=2.0)
        self.flush_sync(timeout=2.0)
        if self._store is not None:
            self._store.close()
            self._store = None

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return list(_TOOL_SCHEMAS)

    #: Agent tool name -> the method that handles it; ``handle_tool_call`` dispatches by this table.
    _TOOL_HANDLERS: dict[str, str] = {
        "relatedb_remember": "_tool_remember",
        "relatedb_correct": "_tool_correct",
        "relatedb_forget": "_tool_forget",
        "relatedb_recall": "_tool_recall",
        "relatedb_as_of": "_tool_as_of",
        "relatedb_provenance": "_tool_provenance",
        "relatedb_cypher": "_tool_cypher",
    }

    def handle_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any] | str,
        **kwargs: Any,
    ) -> str:
        """Run one agent tool and return its JSON answer; bad input or a failure is a JSON error, never a raise."""
        handler = getattr(self, self._TOOL_HANDLERS.get(tool_name, ""), None)
        if handler is None:
            return _tool_error(f"Unknown tool: {tool_name}")
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
        except ValueError:
            return _tool_error("Tool arguments are not valid JSON")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _tool_error("Tool arguments must be a JSON object")
        try:
            return handler(self._ensure_store(), args, _utc_now_iso())
        except _ToolArgError as exc:
            return _tool_error(str(exc))
        except Exception as exc:
            _LOG.warning("relatedb: tool %s failed", tool_name, exc_info=True)
            return _tool_error(f"{tool_name} failed: {exc}")

    def _tool_remember(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        embedder = self._embedder
        text = _require_str(args, "text")
        slot = _require_str(args, "slot")
        if (rejected := _reserved_slot_error(slot)) is not None:
            return rejected
        about = args.get("about") or []
        if not isinstance(about, list) or not all(isinstance(a, str) for a in about):
            raise _ToolArgError("Argument 'about' must be a list of strings")
        raw_valid_from = _optional_str(args, "valid_from")
        valid_from = _normalize_timestamp(raw_valid_from, "valid_from") if raw_valid_from else now
        uid = uuid.uuid4().hex[:12]
        ep_id = f"ep-tool-{uid}"
        fact_id = f"f-tool-{uid}"
        store.record_episode(
            episode_id=ep_id,
            session=self._session_id or "default",
            kind="tool_call",
            at=now,
            text=text,
            mentions=about,
            project=self._scope,
        )
        vec = embedder.embed_one(text) if embedder is not None else None
        store.record_fact(
            fact_id=fact_id,
            text=text,
            slot=slot,
            valid_from=valid_from,
            recorded_at=now,
            episode_id=ep_id,
            about=about,
            embedding=vec,
            origin="remember",
        )
        if vec is not None:
            self._flag_duplicates(store, fact_id)
        return json.dumps({"status": "ok", "fact_id": fact_id, "slot": slot})

    def _tool_correct(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        embedder = self._embedder
        text = _require_str(args, "text")
        slot = _require_str(args, "slot")
        if (rejected := _reserved_slot_error(slot)) is not None:
            return rejected
        uid = uuid.uuid4().hex[:12]
        ep_id = f"ep-corr-{uid}"
        fact_id = f"f-corr-{uid}"
        store.record_episode(
            episode_id=ep_id, session=self._session_id or "default", kind="tool_call", at=now, text=f"Correction of {slot}: {text}",
            project=self._scope,
        )
        vec = embedder.embed_one(text) if embedder is not None else None
        store.record_fact(
            fact_id=fact_id,
            text=text,
            slot=slot,
            valid_from=now,
            recorded_at=now,
            episode_id=ep_id,
            embedding=vec,
            origin="correction",
        )
        if vec is not None:
            self._flag_duplicates(store, fact_id)
        return json.dumps({"status": "ok", "fact_id": fact_id, "slot": slot})

    def _tool_forget(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        slot = _optional_str(args, "slot")
        fact_id = _optional_str(args, "fact_id")
        if slot and (rejected := _reserved_slot_error(str(slot))) is not None:
            return rejected
        if slot:
            count = store.retract_slot(slot=str(slot), valid_to=now, closed_at=now)
            return json.dumps({"status": "ok", "retracted": count, "slot": slot})
        if fact_id:
            count = store.close_fact(fact_id=str(fact_id), valid_to=now, closed_at=now)
            return json.dumps({"status": "ok", "retracted": count})
        return json.dumps({"error": "Either 'slot' or 'fact_id' is required"})

    def _tool_recall(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        embedder = self._embedder
        query = _require_str(args, "query")
        raw_k = args.get("k")
        if raw_k is None:
            k = self._config.prefetch_top_k if self._config else 8
        elif isinstance(raw_k, bool) or not isinstance(raw_k, int) or raw_k < 1:
            raise _ToolArgError("Argument 'k' must be a positive integer")
        else:
            k = raw_k
        k = min(k, MAX_RECALL_K)
        if embedder is None:
            return json.dumps({"results": []})
        vec = getattr(embedder, "embed_query", embedder.embed_one)(query)
        hits = store.vector_recall(
            vec,
            k=k,
            captured_share=self._config.captured_share if self._config else _config.DEFAULT_CAPTURED_SHARE,
            dedupe=self._config.dedupe if self._config else _config.DEFAULT_DEDUPE,
            observation_share=(
                self._config.observation_share if self._config else _config.DEFAULT_OBSERVATION_SHARE
            ),
            pattern_share=self._pattern_share(),
            scope=self._scope,
        )
        self._mark_recalled(store, hits)
        return json.dumps({"results": hits}, default=str)

    def _tool_as_of(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        slot = _require_str(args, "slot")
        if args.get("on") is None:
            raise _ToolArgError("Missing required argument 'on'")
        on = _normalize_timestamp(args["on"], "on")
        rows = [] if not visible_in_scope(slot, self._scope) else store.run(
            "MATCH (f:Fact {slot: $slot}) "
            "RETURN f.id AS id, f.text AS text, f.validFrom AS validFrom, "
            "f.validTo AS validTo, f.recordedAt AS recordedAt, f.closedAt AS closedAt "
            "ORDER BY f.recordedAt ASC",
            slot=slot,
        )
        true_on = [
            r["text"]
            for r in rows
            if r["validFrom"] <= on and (r["validTo"] is None or on < r["validTo"])
        ]
        believed_on = [
            r["text"]
            for r in rows
            if r["recordedAt"] <= on and (r["closedAt"] is None or on < r["closedAt"])
        ]
        return json.dumps(
            {
                "slot": slot,
                "on": on,
                "trueOn": true_on,
                "believedOn": believed_on,
                "timeline": rows,
            },
            default=str,
        )

    def _tool_provenance(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        slot = _optional_str(args, "slot")
        fact_id = _optional_str(args, "fact_id")
        if slot:
            rows = store.run(
                "MATCH (f:Fact {slot: $slot})-[:FROM]->(ep:Episode) "
                "RETURN f.id AS id, f.text AS text, f.slot AS slot, "
                "f.validFrom AS validFrom, f.validTo AS validTo, "
                "f.recordedAt AS recordedAt, f.closedAt AS closedAt, "
                "ep.id AS ep_id, ep.kind AS ep_kind, ep.session AS ep_session, "
                "ep.at AS ep_at, ep.text AS ep_text, "
                "COLLECT { MATCH (f)-[:SUPERSEDES]->(old:Fact) RETURN old.id } AS supersedes "
                "ORDER BY f.recordedAt DESC",
                slot=str(slot),
            )
        elif fact_id:
            rows = store.run(
                "MATCH (f:Fact {id: $fid})-[:FROM]->(ep:Episode) "
                "RETURN f.id AS id, f.text AS text, f.slot AS slot, "
                "f.validFrom AS validFrom, f.validTo AS validTo, "
                "f.recordedAt AS recordedAt, f.closedAt AS closedAt, "
                "ep.id AS ep_id, ep.kind AS ep_kind, ep.session AS ep_session, "
                "ep.at AS ep_at, ep.text AS ep_text, "
                "COLLECT { MATCH (f)-[:SUPERSEDES]->(old:Fact) RETURN old.id } AS supersedes",
                fid=str(fact_id),
            )
        else:
            return json.dumps({"error": "Either 'slot' or 'fact_id' is required"})

        rows = [r for r in rows if visible_in_scope(r["slot"], self._scope)]
        lineage = [
            {
                "id": r["id"],
                "text": r["text"],
                "slot": r["slot"],
                "validFrom": r["validFrom"],
                "validTo": r["validTo"],
                "recordedAt": r["recordedAt"],
                "closedAt": r["closedAt"],
                "supersedes": r["supersedes"],
                "episode": {
                    "id": r["ep_id"],
                    "kind": r["ep_kind"],
                    "session": r["ep_session"],
                    "at": r["ep_at"],
                    "text": r["ep_text"],
                },
            }
            for r in rows
        ]
        return json.dumps({"lineage": lineage}, default=str)

    def _tool_cypher(self, store: RelateStore, args: dict[str, Any], now: str) -> str:
        query = _require_str(args, "query")
        params = args.get("params") or {}
        if not isinstance(params, dict):
            raise _ToolArgError("Argument 'params' must be an object")
        try:
            _validate_read_only_cypher(query)
            rows = store.run_read_only(query, **params)
        except Exception as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps({"rows": rows}, default=str)

    # -- setup / dashboard configuration --

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "snapshot_format",
                "description": "Store format: rl (single file), parquet or json (directory)",
                "default": _config.DEFAULT_SNAPSHOT_FORMAT,
                "choices": list(_config.SNAPSHOT_FORMATS),
            },
            {
                "key": "db_path",
                "description": "Store path (directory for parquet/json, .rl file for rl)",
                "default": "",
                "default_from": {
                    "field": "snapshot_format",
                    "map": {
                        "parquet": "memory/",
                        "json": "memory/",
                        "rl": "memory.rl",
                    },
                },
            },
            {
                "key": "embedding_model",
                "description": "fastembed embedding model",
                "default": _config.DEFAULT_EMBEDDING_MODEL,
            },
            {
                "key": "prefetch_top_k",
                "description": "Maximum facts injected per turn",
                "default": _config.DEFAULT_PREFETCH_TOP_K,
                "type": "integer",
                "minimum": 1,
            },
            {
                "key": "auto_extract",
                "description": "Extract facts from turns in the background",
                "default": _config.DEFAULT_AUTO_EXTRACT,
                "type": "boolean",
            },
            {
                "key": "captured_share",
                "description": "Largest share of recalled facts that captured turns may fill (0 to 1)",
                "default": _config.DEFAULT_CAPTURED_SHARE,
                "type": "number",
                "minimum": 0,
                "maximum": 1,
            },
            {
                "key": "observation_share",
                "description": "Largest share of recalled facts that Dream Mode observations may fill (0 to 1)",
                "default": _config.DEFAULT_OBSERVATION_SHARE,
                "type": "number",
                "minimum": 0,
                "maximum": 1,
            },
            {
                "key": "dedupe",
                "description": "Flag near-duplicate facts and collapse them in recall",
                "default": _config.DEFAULT_DEDUPE,
                "type": "boolean",
            },
            {
                "key": "dedupe_threshold",
                "description": "Cosine similarity at or above which two facts count as duplicates (0 to 1)",
                "default": _config.DEFAULT_DEDUPE_THRESHOLD,
                "type": "number",
                "minimum": 0,
                "maximum": 1,
            },
            {
                "key": "dream",
                "description": "Dream Mode: consolidate captured episodes into reviewed facts when Hermes is idle (calls the model)",
                "default": _config.DEFAULT_DREAM,
                "type": "boolean",
            },
            {
                "key": "dream_interval_hours",
                "description": "Hours between scheduled Dream runs",
                "default": _config.DEFAULT_DREAM_INTERVAL_HOURS,
                "type": "number",
                "minimum": 1,
            },
            {
                "key": "dream_min_idle_hours",
                "description": "Hours Hermes must be idle before a scheduled Dream run",
                "default": _config.DEFAULT_DREAM_MIN_IDLE_HOURS,
                "type": "number",
                "minimum": 0,
            },
            {
                "key": "dream_batch_size",
                "description": "Most episodes one Dream run reads",
                "default": _config.DEFAULT_DREAM_BATCH_SIZE,
                "type": "integer",
                "minimum": 1,
            },
            {
                "key": "dream_fallback",
                "description": (
                    "What Dream Mode does when its model fails: allow (Hermes may fall back to another model, "
                    "which then receives the excerpts) or refuse (strict route mode: fail the run instead)"
                ),
                "default": _config.DEFAULT_DREAM_FALLBACK,
                "choices": list(_config.DREAM_FALLBACK_MODES),
            },
            {
                "key": "dream_context_chars",
                "description": "Most characters of the maintained Dream context per scope",
                "default": _config.DEFAULT_DREAM_CONTEXT_CHARS,
                "type": "integer",
                "minimum": 1,
            },
            {
                "key": "dream_patterns",
                "description": (
                    "Pattern inference: also look for tendencies that recur across several conversations and "
                    "recall them as unconfirmed inferences (needs dream; calls the model once more per run)"
                ),
                "default": _config.DEFAULT_DREAM_PATTERNS,
                "type": "boolean",
            },
            {
                "key": "dream_strict_provenance",
                "description": (
                    "Strict provenance: store a Dream Mode project decision only when the project the model names "
                    "matches the project of its source conversation; otherwise hold it back for review"
                ),
                "default": _config.DEFAULT_DREAM_STRICT_PROVENANCE,
                "type": "boolean",
            },
            {
                "key": "dream_mask_secrets",
                "description": (
                    "Mask common secret formats (API keys, bearer tokens, private keys, password assignments) in the "
                    "episode text sent to the Dream Mode model; stored episodes are unchanged"
                ),
                "default": _config.DEFAULT_DREAM_MASK_SECRETS,
                "type": "boolean",
            },
            {
                "key": "dream_pattern_min_episodes",
                "description": "Fewest distinct original episodes that must support a pattern",
                "default": _config.DEFAULT_DREAM_PATTERN_MIN_EPISODES,
                "type": "integer",
                "minimum": 1,
            },
            {
                "key": "dream_pattern_share",
                "description": "Largest share of recalled facts that inferred patterns may fill (0 to 1)",
                "default": _config.DEFAULT_DREAM_PATTERN_SHARE,
                "type": "number",
                "minimum": 0,
                "maximum": 1,
            },
            {
                "key": "project",
                "description": (
                    "The project scope of this profile's sessions (no '/'); Dream Mode decisions are recalled "
                    "only in their own project, and a session with no project sees none"
                ),
                "type": "string",
            },
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        _config.write_yaml_section(hermes_home, values)

    def read_config_fields(self, hermes_home: str) -> dict[str, Any]:
        stored = _config.read_yaml_section(hermes_home)
        values = {k: v for k, v in stored.items() if k in _config.ENV_VARS}
        resolved = _config.resolve_config(hermes_home)
        return {"values": values, "placeholders": {"db_path": str(resolved.db_path)}}

    def write_config_fields(self, values: dict[str, Any], hermes_home: str) -> None:
        _config.write_yaml_section(hermes_home, values)

    # -- backup and profile lifecycle (work on an uninitialized instance) --

    def backup_paths(self) -> list[str]:
        """Store path when it lives outside HERMES_HOME; paths inside it are backed up by Hermes itself."""
        cfg = self._config
        if cfg is None:
            return []
        try:
            cfg.db_path.resolve().relative_to(cfg.hermes_home.resolve())
        except ValueError:
            return [str(cfg.db_path)]
        return []

    def on_profile_created(self, profile_name: str, hermes_home: str) -> None:
        cfg = _config.resolve_config(hermes_home)
        target = cfg.db_path if cfg.snapshot_format in _config.DIRECTORY_FORMATS else cfg.db_path.parent
        Path(target).mkdir(parents=True, exist_ok=True)

    def on_profile_renamed(self, old_name: str, new_name: str, hermes_home: str) -> None:
        """Nothing to re-key: the store path is derived from ``hermes_home``, not the profile name."""
