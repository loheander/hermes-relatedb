"""Profile-scoped configuration and store path resolution.

Resolution order, highest first: scoped environment (read through
``agent.secret_scope.get_secret`` so one profile never sees another's value
under multiplexing), the ``memory.relatedb-memory`` mapping in
``<hermes_home>/config.yaml``, then the defaults below. Everything here is a
pure function of ``hermes_home``; there is no module-level mutable state, so
providers for different profiles can resolve concurrently.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

log = logging.getLogger(__name__)

SNAPSHOT_FORMATS = ("rl", "parquet", "json")
DIRECTORY_FORMATS = ("parquet", "json")

DEFAULT_SNAPSHOT_FORMAT = "parquet"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_PREFETCH_TOP_K = 8
DEFAULT_AUTO_EXTRACT = True
DEFAULT_CAPTURED_SHARE = 0.5
DEFAULT_OBSERVATION_SHARE = 0.25
DEFAULT_DEDUPE = True
DEFAULT_DEDUPE_THRESHOLD = 0.92
DEFAULT_MIRROR_BUILTIN_MEMORY = True
#: Capture filter and prune (ADR-0024). A user text shorter than this is not captured; 0 switches the rule off.
DEFAULT_CAPTURE_MIN_CHARS = 20
#: Captured facts older than this many days are closed; 0 switches the rule off.
DEFAULT_CAPTURE_TTL_DAYS = 30
#: Close a captured fact once Dream has derived a fact from its episode (applies when ``dream`` is on).
DEFAULT_CAPTURE_CLOSE_ON_PROMOTION = True
#: Most captured facts kept open; the oldest are closed first. 0 switches the rule off.
DEFAULT_CAPTURE_MAX_OPEN = 2000
DEFAULT_DREAM = False
DEFAULT_DREAM_INTERVAL_HOURS = 24.0
DEFAULT_DREAM_MIN_IDLE_HOURS = 2.0
DEFAULT_DREAM_BATCH_SIZE = 50
#: ``allow``: Hermes may fall back when the Dream model fails (ADR-0010).
#: ``refuse``: strict route mode, the excerpts reach only the chosen model (ADR-0016).
DREAM_FALLBACK_MODES = ("allow", "refuse")
DEFAULT_DREAM_FALLBACK = "allow"
#: Most Unicode characters (code points) of the maintained Dream context per scope (ADR-0013).
DEFAULT_DREAM_CONTEXT_CHARS = 2000
#: Pattern inference (ADR-0014) is its own opt-in, separate from ``dream``.
DEFAULT_DREAM_PATTERNS = False
#: Strict provenance for project decisions (ADR-0018) is opt-in; off keeps ADR-0013 exactly.
DEFAULT_DREAM_STRICT_PROVENANCE = False
#: ADR-0020: mask common secret formats in the text sent to the consolidation model.
DEFAULT_DREAM_MASK_SECRETS = True
DEFAULT_DREAM_MAINTENANCE_STEP = True  # ADR-0017: each maintenance step is on unless switched off
#: Fewest distinct original episodes that support a pattern.
DEFAULT_DREAM_PATTERN_MIN_EPISODES = 3
#: Largest share of recalled facts that patterns may fill; lower than the observation share.
DEFAULT_DREAM_PATTERN_SHARE = 0.15

CONFIG_FILENAME = "config.yaml"
PROVIDER_NAME = "relatedb-memory"
CONFIG_SECTION = ("memory", PROVIDER_NAME)

#: config key -> scoped environment variable
ENV_VARS = {
    "db_path": "RELATEDB_DB_PATH",
    "snapshot_format": "RELATEDB_SNAPSHOT_FORMAT",
    "embedding_model": "RELATEDB_EMBEDDING_MODEL",
    "prefetch_top_k": "RELATEDB_PREFETCH_TOP_K",
    "auto_extract": "RELATEDB_AUTO_EXTRACT",
    "captured_share": "RELATEDB_CAPTURED_SHARE",
    "observation_share": "RELATEDB_OBSERVATION_SHARE",
    "dedupe": "RELATEDB_DEDUPE",
    "dedupe_threshold": "RELATEDB_DEDUPE_THRESHOLD",
    "mirror_builtin_memory": "RELATEDB_MIRROR_BUILTIN_MEMORY",
    "capture_min_chars": "RELATEDB_CAPTURE_MIN_CHARS",
    "capture_ttl_days": "RELATEDB_CAPTURE_TTL_DAYS",
    "capture_close_on_promotion": "RELATEDB_CAPTURE_CLOSE_ON_PROMOTION",
    "capture_max_open": "RELATEDB_CAPTURE_MAX_OPEN",
    "dream": "RELATEDB_DREAM",
    "dream_interval_hours": "RELATEDB_DREAM_INTERVAL_HOURS",
    "dream_min_idle_hours": "RELATEDB_DREAM_MIN_IDLE_HOURS",
    "dream_batch_size": "RELATEDB_DREAM_BATCH_SIZE",
    "dream_fallback": "RELATEDB_DREAM_FALLBACK",
    "dream_context_chars": "RELATEDB_DREAM_CONTEXT_CHARS",
    "dream_patterns": "RELATEDB_DREAM_PATTERNS",
    "dream_strict_provenance": "RELATEDB_DREAM_STRICT_PROVENANCE",
    "dream_mask_secrets": "RELATEDB_DREAM_MASK_SECRETS",
    "dream_pattern_min_episodes": "RELATEDB_DREAM_PATTERN_MIN_EPISODES",
    "dream_maintenance_observations": "RELATEDB_DREAM_MAINTENANCE_OBSERVATIONS",
    "dream_maintenance_corrections": "RELATEDB_DREAM_MAINTENANCE_CORRECTIONS",
    "dream_maintenance_apply": "RELATEDB_DREAM_MAINTENANCE_APPLY",
    "dream_pattern_share": "RELATEDB_DREAM_PATTERN_SHARE",
    "project": "RELATEDB_PROJECT",
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class RelateDBConfig:
    """Resolved settings for one profile."""

    hermes_home: Path
    db_path: Path
    snapshot_format: str = DEFAULT_SNAPSHOT_FORMAT
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    prefetch_top_k: int = DEFAULT_PREFETCH_TOP_K
    auto_extract: bool = DEFAULT_AUTO_EXTRACT
    captured_share: float = DEFAULT_CAPTURED_SHARE
    observation_share: float = DEFAULT_OBSERVATION_SHARE
    dedupe: bool = DEFAULT_DEDUPE
    dedupe_threshold: float = DEFAULT_DEDUPE_THRESHOLD
    mirror_builtin_memory: bool = DEFAULT_MIRROR_BUILTIN_MEMORY
    capture_min_chars: int = DEFAULT_CAPTURE_MIN_CHARS
    capture_ttl_days: int = DEFAULT_CAPTURE_TTL_DAYS
    capture_close_on_promotion: bool = DEFAULT_CAPTURE_CLOSE_ON_PROMOTION
    capture_max_open: int = DEFAULT_CAPTURE_MAX_OPEN
    dream: bool = DEFAULT_DREAM
    dream_interval_hours: float = DEFAULT_DREAM_INTERVAL_HOURS
    dream_min_idle_hours: float = DEFAULT_DREAM_MIN_IDLE_HOURS
    dream_batch_size: int = DEFAULT_DREAM_BATCH_SIZE
    dream_fallback: str = DEFAULT_DREAM_FALLBACK
    dream_context_chars: int = DEFAULT_DREAM_CONTEXT_CHARS
    dream_patterns: bool = DEFAULT_DREAM_PATTERNS
    dream_strict_provenance: bool = DEFAULT_DREAM_STRICT_PROVENANCE
    dream_mask_secrets: bool = DEFAULT_DREAM_MASK_SECRETS
    dream_pattern_min_episodes: int = DEFAULT_DREAM_PATTERN_MIN_EPISODES
    dream_pattern_share: float = DEFAULT_DREAM_PATTERN_SHARE
    #: Per-step switches of the maintenance task (ADR-0017): ``dream.maintenance.<step>``.
    dream_maintenance_observations: bool = DEFAULT_DREAM_MAINTENANCE_STEP
    dream_maintenance_corrections: bool = DEFAULT_DREAM_MAINTENANCE_STEP
    dream_maintenance_apply: bool = DEFAULT_DREAM_MAINTENANCE_STEP
    #: The session scope from explicit configuration (ADR-0013); None means no project.
    project: str | None = None


def default_db_path(hermes_home: str | os.PathLike[str], snapshot_format: str) -> Path:
    home = Path(hermes_home)
    return home / "memory" if snapshot_format in DIRECTORY_FORMATS else home / "memory.rl"


def validate_db_path_for_format(
    db_path: str | os.PathLike[str],
    snapshot_format: str,
    *,
    hermes_home: str | os.PathLike[str] | None = None,
) -> None:
    """Ensure ``db_path`` matches ``snapshot_format``: ``.rl`` file for ``rl``, directory for ``json``/``parquet``."""
    raw = str(db_path).strip()
    p = Path(raw).expanduser()
    resolved = (Path(hermes_home).expanduser() / p) if (hermes_home is not None and not p.is_absolute()) else p

    if snapshot_format == "rl":
        if raw.endswith(("/", "\\")) or p.suffix.lower() != ".rl":
            raise ValueError(f"db_path must be a file ending in '.rl' when snapshot_format is 'rl', got {raw!r}")
        if resolved.exists() and resolved.is_dir():
            raise ValueError(f"db_path must be a file (not an existing directory) when snapshot_format is 'rl', got {raw!r}")
    elif snapshot_format in DIRECTORY_FORMATS:
        if p.suffix.lower() == ".rl":
            raise ValueError(
                f"db_path must be a directory (not a '.rl' file) when snapshot_format is {snapshot_format!r}, got {raw!r}"
            )
        if resolved.exists() and not resolved.is_dir():
            raise ValueError(
                f"db_path must be a directory (not an existing file) when snapshot_format is {snapshot_format!r}, got {raw!r}"
            )
def _scoped_getter() -> Callable[[str], str | None]:
    try:
        from agent.secret_scope import get_secret
    except ImportError:  # Hermes absent: plain process environment
        return os.environ.get
    return lambda name: get_secret(name, None)


def _parse_bool(value: Any, key: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"{key} must be a boolean, got {value!r}")


def parse_scope(value: Any, key: str = "project") -> str:
    """A scope is a short, non-empty string without ``/`` (it is a segment of ``dream/<scope>/<topic>``)."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{key} must be a text value, got {value!r}")
    scope = str(value).strip()
    if not scope or "/" in scope or any(ch.isspace() and ch != " " for ch in scope):
        raise ValueError(f"{key} must be a short name without '/' or line breaks, got {value!r}")
    return scope


def _parse_top_k(value: Any, key: str = "prefetch_top_k") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a positive integer, got {value!r}")
    try:
        number = int(str(value).strip()) if not isinstance(value, int) else value
    except ValueError:
        raise ValueError(f"{key} must be a positive integer, got {value!r}") from None
    if number < 1:
        raise ValueError(f"{key} must be a positive integer, got {value!r}")
    return number


def _parse_count(value: Any, key: str) -> int:
    """A whole number of zero or more; zero switches the rule off."""
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a whole number of zero or more, got {value!r}")
    try:
        number = int(str(value).strip()) if not isinstance(value, int) else value
    except ValueError:
        raise ValueError(f"{key} must be a whole number of zero or more, got {value!r}") from None
    if number < 0:
        raise ValueError(f"{key} must be a whole number of zero or more, got {value!r}")
    return number


def _parse_share(value: Any, key: str = "captured_share") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a number between 0 and 1, got {value!r}")
    try:
        number = float(str(value).strip()) if not isinstance(value, (int, float)) else float(value)
    except ValueError:
        raise ValueError(f"{key} must be a number between 0 and 1, got {value!r}") from None
    if not 0 <= number <= 1:
        raise ValueError(f"{key} must be a number between 0 and 1, got {value!r}")
    return number


def _parse_hours(value: Any, key: str, *, minimum_exclusive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a number of hours, got {value!r}")
    try:
        number = float(str(value).strip()) if not isinstance(value, (int, float)) else float(value)
    except ValueError:
        raise ValueError(f"{key} must be a number of hours, got {value!r}") from None
    if number != number or number in (float("inf"), float("-inf")) or number < 0 or (minimum_exclusive and number == 0):
        raise ValueError(f"{key} must be a {'positive' if minimum_exclusive else 'non-negative'} number of hours, got {value!r}")
    return number


def _parse_format(value: Any, key: str = "snapshot_format") -> str:
    text = str(value).strip().lower()
    if text not in SNAPSHOT_FORMATS:
        raise ValueError(f"{key} must be one of {', '.join(SNAPSHOT_FORMATS)}, got {value!r}")
    return text


def _parse_choice(value: Any, key: str, choices: tuple[str, ...]) -> str:
    text = str(value).strip().lower()
    if text not in choices:
        raise ValueError(f"{key} must be one of {', '.join(choices)}, got {value!r}")
    return text


def _parse_text(value: Any, key: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{key} must not be empty")
    return text


def config_path(hermes_home: str | os.PathLike[str]) -> Path:
    return Path(hermes_home) / CONFIG_FILENAME


def read_yaml_section(hermes_home: str | os.PathLike[str]) -> dict[str, Any]:
    """The ``memory.relatedb-memory`` mapping of ``<hermes_home>/config.yaml`` ({} when absent or invalid)."""
    path = config_path(hermes_home)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("relatedb: ignoring unreadable %s: %s", path, exc)
        return {}
    for part in CONFIG_SECTION:
        data = data.get(part) if isinstance(data, dict) else None
    return dict(data) if isinstance(data, dict) else {}


def resolve_config(
    hermes_home: str | os.PathLike[str],
    *,
    env_get: Callable[[str], str | None] | None = None,
) -> RelateDBConfig:
    """Resolve the settings of the profile rooted at ``hermes_home``.

    Raises ``ValueError`` for an invalid value so a typo surfaces instead of
    silently falling back to a different store.
    """
    home = Path(hermes_home).expanduser()
    get = env_get or _scoped_getter()
    section = read_yaml_section(home)

    def pick(key: str) -> Any:
        raw = get(ENV_VARS[key])
        if raw is not None and str(raw).strip() != "":
            return raw
        value = section.get(key)
        return None if value is None or str(value).strip() == "" else value

    fmt_raw = pick("snapshot_format")
    fmt = DEFAULT_SNAPSHOT_FORMAT if fmt_raw is None else _parse_format(fmt_raw)

    path_raw = pick("db_path")
    if path_raw is None:
        db_path = default_db_path(home, fmt)
    else:
        validate_db_path_for_format(path_raw, fmt, hermes_home=home)
        db_path = Path(str(path_raw).strip()).expanduser()
        if not db_path.is_absolute():
            db_path = home / db_path

    model_raw = pick("embedding_model")
    top_k_raw = pick("prefetch_top_k")
    auto_raw = pick("auto_extract")
    share_raw = pick("captured_share")
    obs_share_raw = pick("observation_share")
    dedupe_raw = pick("dedupe")
    dedupe_thr_raw = pick("dedupe_threshold")
    mirror_raw = pick("mirror_builtin_memory")
    min_chars_raw = pick("capture_min_chars")
    ttl_raw = pick("capture_ttl_days")
    promo_raw = pick("capture_close_on_promotion")
    max_open_raw = pick("capture_max_open")
    dream_raw = pick("dream")
    interval_raw = pick("dream_interval_hours")
    min_idle_raw = pick("dream_min_idle_hours")
    batch_raw = pick("dream_batch_size")
    fallback_raw = pick("dream_fallback")
    context_raw = pick("dream_context_chars")
    patterns_raw = pick("dream_patterns")
    strict_raw = pick("dream_strict_provenance")
    mask_raw = pick("dream_mask_secrets")
    pattern_min_raw = pick("dream_pattern_min_episodes")
    pattern_share_raw = pick("dream_pattern_share")
    project_raw = pick("project")
    maintenance = {
        step: DEFAULT_DREAM_MAINTENANCE_STEP
        if pick(f"dream_maintenance_{step}") is None
        else _parse_bool(pick(f"dream_maintenance_{step}"), f"dream_maintenance_{step}")
        for step in MAINTENANCE_STEPS
    }
    check_maintenance_switches(maintenance)
    return RelateDBConfig(
        hermes_home=home,
        db_path=db_path,
        snapshot_format=fmt,
        embedding_model=DEFAULT_EMBEDDING_MODEL if model_raw is None else _parse_text(model_raw, "embedding_model"),
        prefetch_top_k=DEFAULT_PREFETCH_TOP_K if top_k_raw is None else _parse_top_k(top_k_raw),
        auto_extract=DEFAULT_AUTO_EXTRACT if auto_raw is None else _parse_bool(auto_raw, "auto_extract"),
        captured_share=DEFAULT_CAPTURED_SHARE if share_raw is None else _parse_share(share_raw),
        observation_share=(
            DEFAULT_OBSERVATION_SHARE
            if obs_share_raw is None
            else _parse_share(obs_share_raw, "observation_share")
        ),
        dedupe=DEFAULT_DEDUPE if dedupe_raw is None else _parse_bool(dedupe_raw, "dedupe"),
        dedupe_threshold=(
            DEFAULT_DEDUPE_THRESHOLD
            if dedupe_thr_raw is None
            else _parse_share(dedupe_thr_raw, "dedupe_threshold")
        ),
        mirror_builtin_memory=(
            DEFAULT_MIRROR_BUILTIN_MEMORY
            if mirror_raw is None
            else _parse_bool(mirror_raw, "mirror_builtin_memory")
        ),
        capture_min_chars=(
            DEFAULT_CAPTURE_MIN_CHARS if min_chars_raw is None else _parse_count(min_chars_raw, "capture_min_chars")
        ),
        capture_ttl_days=(
            DEFAULT_CAPTURE_TTL_DAYS if ttl_raw is None else _parse_count(ttl_raw, "capture_ttl_days")
        ),
        capture_close_on_promotion=(
            DEFAULT_CAPTURE_CLOSE_ON_PROMOTION
            if promo_raw is None
            else _parse_bool(promo_raw, "capture_close_on_promotion")
        ),
        capture_max_open=(
            DEFAULT_CAPTURE_MAX_OPEN if max_open_raw is None else _parse_count(max_open_raw, "capture_max_open")
        ),
        dream=DEFAULT_DREAM if dream_raw is None else _parse_bool(dream_raw, "dream"),
        dream_interval_hours=(
            DEFAULT_DREAM_INTERVAL_HOURS
            if interval_raw is None
            else _parse_hours(interval_raw, "dream_interval_hours", minimum_exclusive=True)
        ),
        dream_min_idle_hours=(
            DEFAULT_DREAM_MIN_IDLE_HOURS
            if min_idle_raw is None
            else _parse_hours(min_idle_raw, "dream_min_idle_hours")
        ),
        dream_batch_size=(
            DEFAULT_DREAM_BATCH_SIZE if batch_raw is None else _parse_top_k(batch_raw, "dream_batch_size")
        ),
        dream_fallback=(
            DEFAULT_DREAM_FALLBACK
            if fallback_raw is None
            else _parse_choice(fallback_raw, "dream_fallback", DREAM_FALLBACK_MODES)
        ),
        dream_context_chars=(
            DEFAULT_DREAM_CONTEXT_CHARS
            if context_raw is None
            else _parse_top_k(context_raw, "dream_context_chars")
        ),
        dream_patterns=DEFAULT_DREAM_PATTERNS if patterns_raw is None else _parse_bool(patterns_raw, "dream_patterns"),
        dream_strict_provenance=(
            DEFAULT_DREAM_STRICT_PROVENANCE
            if strict_raw is None
            else _parse_bool(strict_raw, "dream_strict_provenance")
        ),
        dream_mask_secrets=DEFAULT_DREAM_MASK_SECRETS if mask_raw is None else _parse_bool(mask_raw, "dream_mask_secrets"),
        dream_pattern_min_episodes=(
            DEFAULT_DREAM_PATTERN_MIN_EPISODES
            if pattern_min_raw is None
            else _parse_top_k(pattern_min_raw, "dream_pattern_min_episodes")
        ),
        dream_pattern_share=(
            DEFAULT_DREAM_PATTERN_SHARE
            if pattern_share_raw is None
            else _parse_share(pattern_share_raw, "dream_pattern_share")
        ),
        project=None if project_raw is None else parse_scope(project_raw, "project"),
        dream_maintenance_observations=maintenance["observations"],
        dream_maintenance_corrections=maintenance["corrections"],
        dream_maintenance_apply=maintenance["apply"],
    )


MAINTENANCE_STEPS = ("observations", "corrections", "apply")


def check_maintenance_switches(switches: Mapping[str, bool]) -> None:
    """ADR-0017: ``apply`` requires ``corrections``; reject the opposite combination at load time."""
    if switches.get("apply") and not switches.get("corrections"):
        raise ValueError(
            "dream_maintenance_apply requires dream_maintenance_corrections: "
            "there is nothing to apply when correction proposals are off"
        )


_VALIDATORS: dict[str, Callable[[Any, str], Any]] = {
    "db_path": _parse_text,
    "snapshot_format": lambda v, k: _parse_format(v, k),
    "embedding_model": _parse_text,
    "prefetch_top_k": lambda v, k: _parse_top_k(v, k),
    "auto_extract": _parse_bool,
    "captured_share": _parse_share,
    "observation_share": lambda v, k: _parse_share(v, k),
    "dedupe": _parse_bool,
    "dedupe_threshold": lambda v, k: _parse_share(v, k),
    "mirror_builtin_memory": _parse_bool,
    "capture_min_chars": _parse_count,
    "capture_ttl_days": _parse_count,
    "capture_close_on_promotion": _parse_bool,
    "capture_max_open": _parse_count,
    "dream": _parse_bool,
    "dream_interval_hours": lambda v, k: _parse_hours(v, k, minimum_exclusive=True),
    "dream_min_idle_hours": lambda v, k: _parse_hours(v, k),
    "dream_batch_size": lambda v, k: _parse_top_k(v, k),
    "dream_fallback": lambda v, k: _parse_choice(v, k, DREAM_FALLBACK_MODES),
    "dream_context_chars": lambda v, k: _parse_top_k(v, k),
    "dream_patterns": _parse_bool,
    "dream_strict_provenance": _parse_bool,
    "dream_mask_secrets": _parse_bool,
    "dream_pattern_min_episodes": lambda v, k: _parse_top_k(v, k),
    "dream_pattern_share": lambda v, k: _parse_share(v, k),
    "dream_maintenance_observations": _parse_bool,
    "dream_maintenance_corrections": _parse_bool,
    "dream_maintenance_apply": _parse_bool,
    "project": lambda v, k: parse_scope(v, k),
}


def validate_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and coerce known keys; ``None`` or blank means unset (cleared). Unknown keys are dropped."""
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key not in _VALIDATORS:
            continue
        out[key] = None if value is None or str(value).strip() == "" else _VALIDATORS[key](value, key)
    return out


def write_yaml_section(hermes_home: str | os.PathLike[str], values: Mapping[str, Any]) -> None:
    """Merge validated ``values`` into ``memory.relatedb-memory``, keeping every other key; ``None`` clears a key."""
    clean = validate_values(values)
    path = config_path(hermes_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a YAML mapping; refusing to overwrite it")
    memory = data.get("memory")
    if memory is None:
        memory = data["memory"] = {}
    if not isinstance(memory, dict):
        raise ValueError(f"{path}: 'memory' is not a mapping; refusing to overwrite it")
    section = memory.get(PROVIDER_NAME)
    if not isinstance(section, dict):
        section = memory[PROVIDER_NAME] = {}
    effective_fmt_raw = clean["snapshot_format"] if "snapshot_format" in clean else section.get("snapshot_format")
    effective_fmt = DEFAULT_SNAPSHOT_FORMAT if effective_fmt_raw is None else _parse_format(effective_fmt_raw)
    effective_path = clean["db_path"] if "db_path" in clean else section.get("db_path")
    if effective_path is not None and str(effective_path).strip() != "":
        validate_db_path_for_format(effective_path, effective_fmt, hermes_home=hermes_home)
    switches = {}
    for step in MAINTENANCE_STEPS:
        key = f"dream_maintenance_{step}"
        raw = clean[key] if key in clean else section.get(key)
        switches[step] = DEFAULT_DREAM_MAINTENANCE_STEP if raw is None else _parse_bool(raw, key)
    check_maintenance_switches(switches)
    for key, value in clean.items():
        if value is None:
            section.pop(key, None)
        else:
            section[key] = value
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, sort_keys=False, default_flow_style=False)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
