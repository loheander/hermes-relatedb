"""Build the demo memory store in ``examples/demo-memory/``.

The store is a Relate JSON directory store, so judges and reviewers can read it
as plain files or open it with the ``relate`` CLI. It is written through the
same agent tools Hermes calls (``relatedb_remember``, ``relatedb_forget``), with
the real local embedding model, so it is exactly what a live agent produces.

Run from the repository root:

    uv run python examples/build_demo_store.py

The script deletes and rebuilds ``examples/demo-memory/``.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "examples" / "demo-memory"

sys.path.insert(0, str(ROOT))

# A short story of an agent working with one user over a few months.
# Each tuple is (slot, text, about, valid_from).
REMEMBER = [
    ("prefs/editor", "The user writes code in VS Code.", ["user"], "2026-03-02"),
    ("project/atlas/owner", "Project Atlas is owned by Priya.", ["atlas", "priya"], "2026-03-04"),
    ("project/atlas/deadline", "Project Atlas ships on 2026-06-30.", ["atlas"], "2026-03-04"),
    ("prefs/editor", "The user switched to Helix as their editor.", ["user"], "2026-05-12"),
    ("project/atlas/owner", "Project Atlas is now owned by Marcus after Priya moved teams.", ["atlas", "marcus", "priya"], "2026-06-01"),
    ("project/atlas/deadline", "Project Atlas slipped to 2026-09-15.", ["atlas"], "2026-06-10"),
    ("project/atlas/db", "Project Atlas stores its data in an embedded Relate graph.", ["atlas", "relate"], "2026-06-10"),
    ("travel/next-trip", "The user flies to Lisbon on 2026-07-20.", ["user", "lisbon"], "2026-07-01"),
]


def call(provider, tool: str, **args) -> dict:
    return json.loads(provider.handle_tool_call(tool, args))


def main() -> None:
    if STORE.exists():
        shutil.rmtree(STORE)
    os.environ["RELATEDB_SNAPSHOT_FORMAT"] = "json"
    os.environ["RELATEDB_DB_PATH"] = str(STORE)
    # The relate codec is chosen at connect time; see cli._create_json_store.
    os.environ["RELATE_SNAPSHOT_FORMAT"] = "json"

    from relatedb_memory.provider import RelateDBMemoryProvider

    with tempfile.TemporaryDirectory() as home:
        provider = RelateDBMemoryProvider()
        provider.initialize("demo-session", hermes_home=home)
        try:
            for slot, text, about, valid_from in REMEMBER:
                call(provider, "relatedb_remember", text=text, slot=slot, about=about, valid_from=valid_from)
            # The trip happened; the agent closes the fact but keeps its history.
            call(provider, "relatedb_forget", slot="travel/next-trip")

            print("recall 'who runs atlas':")
            print(json.dumps(call(provider, "relatedb_recall", query="who runs project atlas", k=3), indent=2))
            print("as_of project/atlas/owner on 2026-04-01:")
            print(json.dumps(call(provider, "relatedb_as_of", slot="project/atlas/owner", on="2026-04-01"), indent=2))
        finally:
            provider.shutdown()
    print(f"demo store written to {STORE}")


if __name__ == "__main__":
    main()
