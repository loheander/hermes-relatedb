"""Hermes memory provider plugin: RelateDB bi-temporal memory.

Hermes loads this directory as a plugin (``$HERMES_HOME/plugins/relatedb-memory``) and
calls ``register(ctx)``. Importing it must not require Hermes on ``sys.path``.
"""

import logging
from pathlib import Path

try:
    from .relatedb_memory.provider import RelateDBMemoryProvider
    from .relatedb_memory import dream as _dream
except ImportError:  # imported as a bare module (e.g. by a test collector), not as a package
    from relatedb_memory import dream as _dream
    from relatedb_memory.provider import RelateDBMemoryProvider

_LOG = logging.getLogger(__name__)


def register(ctx) -> None:
    """Register a fresh provider instance per load (multi-profile multiplexing)."""
    provider = RelateDBMemoryProvider()
    ctx.register_memory_provider(provider)
    if callable(getattr(ctx, "register_idle_task", None)):
        try:
            _dream.register(ctx, provider)  # opt-in: registers nothing unless `dream` is true
        except Exception:
            _LOG.warning("relatedb: Dream Mode registration failed", exc_info=True)
    register_skill = getattr(ctx, "register_skill", None)
    skill_path = Path(__file__).resolve().parent / "skills" / "relatedb-memory" / "SKILL.md"
    if callable(register_skill) and skill_path.is_file():
        register_skill("relatedb-memory", skill_path)
