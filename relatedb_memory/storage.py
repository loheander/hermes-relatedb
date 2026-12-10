"""Open Relate stores, adopting ones written by relate-db before 1.6.

relate-db 1.6 renamed the store's lock markers from ``.cypherlite.lock`` and
``.cypherlite.writer`` to ``.relate.lock`` and ``.relate.writer``. A writable
open adopts the new names in place; a read-only open of a store that still has
the old ones fails. The provider opens its store writable at startup, so a
store migrates the first time the upgraded plugin starts. :func:`connect_read_only`
covers the paths that only read (the CLI, ``dream --status``, the tools), which
may run before that.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

LEGACY_MARKERS = (".cypherlite.lock", ".cypherlite.writer")


class LegacyStoreInUseError(RuntimeError):
    """The store has pre-1.6 markers and another process holds it for writing."""


def has_legacy_markers(path: str | Path) -> bool:
    """Return True when the store at ``path`` still carries pre-1.6 lock markers."""
    root = Path(path)
    return any((root / name).exists() for name in LEGACY_MARKERS)


def adopt_legacy_store(path: str | Path) -> bool:
    """Open a pre-1.6 store writable once so relate-db adopts the new markers.

    Return True when the store was migrated, False when there was nothing to do.
    Raise :class:`LegacyStoreInUseError` when another process holds the store for
    writing; relate-db then leaves it untouched, so retrying later is safe.
    """
    if not has_legacy_markers(path):
        return False
    import relate

    try:
        relate.connect(str(path)).close()
    except relate.OperationalError as exc:
        if "locked" in str(exc):
            raise LegacyStoreInUseError(
                f"the store at {path} was written by relate-db before 1.6 and another "
                "process holds it for writing, probably a Hermes still running the "
                "previous plugin version. Restart Hermes so the upgraded plugin opens "
                "and migrates the store, then retry."
            ) from exc
        raise
    return True


def connect_read_only(path: str | Path) -> Any:
    """Open the store at ``path`` read-only, migrating pre-1.6 markers first."""
    import relate

    adopt_legacy_store(path)
    return relate.connect(str(path), read_only=True)
