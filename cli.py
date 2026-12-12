"""Standalone CLI entry point for ``hermes relatedb-memory`` (discovered without importing ``__init__.py``)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Hermes loads this file from the plugin directory without putting that directory on
# sys.path, so make the bundled ``relatedb_memory`` package importable.
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.append(_PLUGIN_DIR)


def _resolve_store_path(raw_path: str | None) -> Path:
    if raw_path:
        return Path(raw_path).expanduser().resolve()
    from relatedb_memory.config import resolve_config

    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return resolve_config(home).db_path


def _detect_codec(store_path: Path) -> str:
    manifest = store_path / "manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("codec"):
                return str(data["codec"])
        except Exception:
            pass
    return "rl"


def _create_json_store(store_path: Path) -> None:
    """Create an empty JSON-codec directory store with the ``relate`` Python package.

    The ``relate-db`` wheel does not ship the ``relate`` CLI binary, so this must not
    shell out to it. The codec is chosen by ``RELATE_SNAPSHOT_FORMAT`` at connect time.
    """
    import relate

    previous = os.environ.get("RELATE_SNAPSHOT_FORMAT")
    os.environ["RELATE_SNAPSHOT_FORMAT"] = "json"
    try:
        store_path.mkdir(parents=True, exist_ok=True)
        conn = relate.connect(str(store_path))
        try:
            conn.execute("RETURN 1")
        finally:
            conn.close()
    finally:
        if previous is None:
            os.environ.pop("RELATE_SNAPSHOT_FORMAT", None)
        else:
            os.environ["RELATE_SNAPSHOT_FORMAT"] = previous


def _cmd_init_diffable(args: argparse.Namespace) -> int:
    store_path = Path(args.path or "./memory").expanduser().resolve()
    if store_path.exists() and any(store_path.iterdir()):
        if not (store_path / "manifest.json").exists():
            print(json.dumps({"error": f"Target directory is not empty: {store_path}"}), file=sys.stderr)
            return 1
    else:
        _create_json_store(store_path)

    cwd = Path.cwd()
    git_root_proc = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    repo_root = Path(git_root_proc.stdout.strip()) if git_root_proc.returncode == 0 else cwd

    attrs_path = repo_root / ".gitattributes"
    existing_attrs = attrs_path.read_text(encoding="utf-8") if attrs_path.is_file() else ""
    lines_to_add = [
        line
        for line in ("graph.json diff=relate-json", "*/graph.json diff=relate-json")
        if line not in existing_attrs
    ]
    if lines_to_add:
        prefix = "\n" if existing_attrs and not existing_attrs.endswith("\n") else ""
        attrs_path.write_text(existing_attrs + prefix + "\n".join(lines_to_add) + "\n", encoding="utf-8")

    if git_root_proc.returncode == 0:
        subprocess.run(
            ["git", "-C", str(repo_root), "config", "diff.relate-json.textconv", "jq ."],
            check=True,
            capture_output=True,
            text=True,
        )

    print(
        json.dumps(
            {
                "path": str(store_path),
                "codec": "json",
                "gitattributes": str(attrs_path),
                "textconv": "jq .",
            }
        )
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from relatedb_memory.storage import connect_read_only

    store_path = _resolve_store_path(args.path)
    codec = _detect_codec(store_path)
    conn = connect_read_only(store_path)
    try:
        nodes = list(conn.execute("MATCH (n) RETURN count(n) AS c"))[0]["c"]
        rels = list(conn.execute("MATCH ()-[r]->() RETURN count(r) AS c"))[0]["c"]
        active_facts = list(conn.execute("MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN count(f) AS c"))[0]["c"]
        closed_facts = list(conn.execute("MATCH (f:Fact) WHERE f.closedAt IS NOT NULL RETURN count(f) AS c"))[0]["c"]
    finally:
        conn.close()

    print(
        json.dumps(
            {
                "path": str(store_path),
                "codec": codec,
                "nodes": int(nodes),
                "relationships": int(rels),
                "active_facts": int(active_facts),
                "closed_facts": int(closed_facts),
            }
        )
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from relatedb_memory.storage import connect_read_only

    store_path = _resolve_store_path(args.path)
    conn = connect_read_only(store_path)
    try:
        violations = list(
            conn.execute(
                "MATCH (f:Fact) WHERE f.closedAt IS NULL AND f.slot IS NOT NULL "
                "WITH f.slot AS slot, count(*) AS current WHERE current > 1 "
                "RETURN slot, current"
            )
        )
    finally:
        conn.close()

    ok = len(violations) == 0
    print(json.dumps({"ok": ok, "violations": violations}))
    return 0 if ok else 1


def _cmd_dedupe(args: argparse.Namespace) -> int:
    import dataclasses

    from relatedb_memory.storage import connect_read_only

    from relatedb_memory import dedupe as dd
    from relatedb_memory.config import resolve_config
    from relatedb_memory.schema import get_vector_index_dim
    from relatedb_memory.store import RelateStore

    store_path = _resolve_store_path(args.path)
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    config = resolve_config(home)
    threshold = config.dedupe_threshold if args.threshold is None else dd.validate_threshold(args.threshold)

    if args.dry_run:
        # Read-only connection: a dry run cannot write.
        conn = connect_read_only(store_path)
        try:
            changes = dd.plan_links(conn, threshold)
        finally:
            conn.close()
    else:
        conn = connect_read_only(store_path)
        try:
            dim = get_vector_index_dim(conn)
        finally:
            conn.close()
        if dim is None:
            print(json.dumps({"error": f"No fact embedding index in {store_path}"}), file=sys.stderr)
            return 1
        with RelateStore.open(dataclasses.replace(config, db_path=store_path), embedding_dim=dim) as store:
            changes = store.dedupe_facts(threshold)

    print(
        json.dumps(
            {
                "path": str(store_path),
                "threshold": threshold,
                "dry_run": bool(args.dry_run),
                "links": [c for c in changes if c["action"] == "link"],
                "unlinks": [c for c in changes if c["action"] == "unlink"],
            }
        )
    )
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    store_path = _resolve_store_path(args.path)
    cmd_args = ["serve", "--mcp", "stdio", "--database", str(store_path)]
    if args.read_only:
        cmd_args.append("--read-only=live")
    payload = {"command": "relate", "args": cmd_args}
    if getattr(args, "launch", False):
        return subprocess.run(["relate", *cmd_args], check=False).returncode
    print(json.dumps(payload))
    return 0


def _cmd_cypher(args: argparse.Namespace) -> int:
    from relatedb_memory.storage import connect_read_only
    from relatedb_memory.provider import _validate_read_only_cypher

    store_path = _resolve_store_path(args.path)
    _validate_read_only_cypher(args.query)
    conn = connect_read_only(store_path)
    try:
        rows = list(conn.execute(args.query))
    finally:
        conn.close()
    print(json.dumps({"rows": rows}, default=str))
    return 0


NO_CONTEXT_MESSAGE = (
    "The dream command needs the Hermes plugin context, and this Hermes does not hand one to the CLI. "
    "Run it with the Hermes Python environment (the one that runs `hermes`) so the context can be built, "
    "or set RELATEDB_DREAM_DRY_RUN=1 and let the idle tasks do a dry run inside a session."
)


def _hermes_context(plugin_name: str = "relatedb-memory") -> Any:
    """A real Hermes ``PluginContext`` for a CLI run, or ``None`` when this Hermes cannot give one.

    Hermes v1.0.0 passes the CLI handler only the parsed ``args``. The context the memory loader builds
    for a provider (``plugins.memory._ProviderCollector``) is the same one that backs ``ctx.llm`` in a
    session, so it is built here directly. Its plugin id is ``plugin_name``, the plugin directory name
    (``relatedb-memory``), which is the id the ``plugins.entries.<id>.llm`` gate reads (#122).
    """
    try:
        from plugins.memory import _ProviderCollector  # type: ignore[import-not-found]

        context = _ProviderCollector(plugin_name, register_skills=False)._plugin_context()
    except Exception:
        return None
    return context if hasattr(context, "llm") else None


def _cmd_dream(args: argparse.Namespace) -> int:
    from relatedb_memory import dream

    ctx = getattr(args, "_ctx", None)
    if args.status:
        # Reads configuration and the store only; never calls the model (ADR-0010).
        print(json.dumps(dream.status(ctx=ctx, db_path=args.path)))
        return 0
    from relatedb_memory.config import resolve_config

    if not resolve_config(dream.hermes_home()).dream:
        print("Dream Mode is off. Set memory.relatedb-memory.dream: true (or RELATEDB_DREAM=true) to enable it.", file=sys.stderr)
        return 1
    if args.rollback:
        return _rollback_dream(args)
    if ctx is None or not hasattr(ctx, "llm"):
        ctx = _hermes_context()
    if ctx is None:
        print(NO_CONTEXT_MESSAGE, file=sys.stderr)
        return 1
    provider = getattr(args, "_provider", None)
    embedder = getattr(args, "_embedder", None)
    if provider is not None and embedder is None:
        embedder = getattr(provider, "_embedder", None)
    if args.dry_run:
        print("Dry run: this calls the model once and can incur charges; nothing is applied and the checkpoint does not move.")
    if args.task != LIFECYCLE_TASK:
        return _run_scheduled_task(args, ctx, provider, embedder)
    result = dream.run_dream(
        ctx, mode="manual", dry_run=args.dry_run, embedder=embedder, db_path=args.path,
        limit=args.limit, timeout=args.timeout, retries=args.retries,
        store=provider.store if provider is not None else None,
    )
    out = sys.stdout if result.exit_code == 0 else sys.stderr
    for line in result.report:
        print(line, file=out)
    print(json.dumps(result.summary()), file=out)
    return result.exit_code


#: ``dream --task lifecycle`` runs the older ADR-0009 pass directly; the scheduled tasks are ``dream.TASKS``.
LIFECYCLE_TASK = "lifecycle"


def _run_scheduled_task(args: argparse.Namespace, ctx: Any, provider: Any, embedder: Any) -> int:
    """``dream --task <name>``: run the scheduled task through ``dream.run_task``, the code the idle task runs (#134)."""
    import dataclasses

    from relatedb_memory import dream
    from relatedb_memory.provider import RelateDBMemoryProvider

    owned = provider is None
    if owned:
        provider = RelateDBMemoryProvider()
        provider.initialize("relatedb-cli", hermes_home=dream.hermes_home(), embedder=embedder)
    config = provider.active_config()
    if config is None:
        print("The memory provider is not initialized; run this inside the Hermes environment.", file=sys.stderr)
        return 1
    off = dream.task_off_message(args.task, config)
    if off is not None:
        print(f"{off} The task {dream.TASK_IDLE_NAMES[args.task]} is not enabled in this profile.", file=sys.stderr)
        return 1
    changes: dict[str, Any] = {}
    if args.limit is not None:
        changes["dream_batch_size"] = args.limit
    if owned and args.path:
        changes["db_path"] = _resolve_store_path(args.path)
    if changes:
        provider._config = dataclasses.replace(config, **changes)  # one run only; never saved
    try:
        outcome = dream.run_task(args.task, ctx, provider, dry_run=bool(args.dry_run), timeout=args.timeout)
    finally:
        if owned:
            provider.shutdown()
        elif changes:
            provider._config = config
    ok = outcome.get("outcome") not in ("failed", "refused")
    out = sys.stdout if ok else sys.stderr
    print(f"{args.task}: {outcome.get('outcome')}: {outcome.get('message')}", file=out)
    print(json.dumps({"task": args.task, "dry_run": bool(args.dry_run), **outcome}, default=str), file=out)
    return 0 if ok else 1


def _rollback_dream(args: argparse.Namespace) -> int:
    """``dream --rollback <run id>``: close the facts a run derived; calls no model (ADR-0012)."""
    from relatedb_memory import dream
    from relatedb_memory.config import resolve_config
    from relatedb_memory.embedder import get_embedder

    provider = getattr(args, "_provider", None)
    if provider is not None:
        store, owned = provider.store, False
    else:
        import dataclasses

        from relatedb_memory.schema import get_vector_index_dim
        from relatedb_memory.storage import connect_read_only

        config = resolve_config(dream.hermes_home())
        if args.path:
            config = dataclasses.replace(config, db_path=Path(args.path).expanduser().resolve())
        dim = None
        if config.db_path.exists():
            conn = connect_read_only(config.db_path)
            try:
                dim = get_vector_index_dim(conn)
            finally:
                conn.close()
        embedder = getattr(args, "_embedder", None)
        try:
            store = dream.open_store(config, dim or (embedder or get_embedder(config.embedding_model)).dim)
        except dream.StoreBusyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        owned = True
    try:
        outcome = dream.rollback_run(store, args.rollback)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if owned:
            store.close()
    print(json.dumps(outcome))
    return 0


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}")
    return value


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be zero or more, got {raw!r}")
    return value


def _positive_seconds(raw: str) -> float:
    value = float(raw)
    if not value > 0:
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds, got {raw!r}")
    return value


def register_cli(parser: argparse.ArgumentParser) -> None:
    """Register subcommands onto the ``hermes relatedb-memory`` parser Hermes hands us.

    Hermes looks for a handler named ``<provider>_command``, which is not a valid Python
    name when the provider name has a hyphen, so the dispatcher is set on the parser here.
    """
    parser.set_defaults(func=relatedb_command)
    subparser = parser.add_subparsers(dest="subcommand", required=True)
    p_init = subparser.add_parser("init-diffable", help="Initialize a diffable JSON RelateDB store")
    p_init.add_argument("path", nargs="?", default="./memory", help="Target store directory (default: ./memory)")
    p_init.set_defaults(_handler=_cmd_init_diffable)

    p_status = subparser.add_parser("status", help="Show RelateDB store status and counts")
    p_status.add_argument("--path", default=None, help="Store path override")
    p_status.set_defaults(_handler=_cmd_status)

    p_verify = subparser.add_parser("verify", help="Verify bi-temporal slot-uniqueness invariants")
    p_verify.add_argument("--path", default=None, help="Store path override")
    p_verify.set_defaults(_handler=_cmd_verify)

    p_dedupe = subparser.add_parser("dedupe", help="Flag near-duplicate open facts with DUPLICATE_OF edges")
    p_dedupe.add_argument("--path", default=None, help="Store path override")
    p_dedupe.add_argument("--threshold", type=float, default=None, help="Cosine threshold (default: dedupe_threshold)")
    p_dedupe.add_argument("--dry-run", action="store_true", help="List proposed links and write nothing")
    p_dedupe.set_defaults(_handler=_cmd_dedupe)

    p_mcp = subparser.add_parser("mcp", help="Output or launch Relate stdio MCP sidecar configuration")
    p_mcp.add_argument("--path", default=None, help="Store path override")
    p_mcp.add_argument("--read-only", action="store_true", help="Pass --read-only=live to relate serve")
    p_mcp.add_argument("--launch", action="store_true", help="Launch relate serve --mcp stdio directly")
    p_mcp.set_defaults(_handler=_cmd_mcp)

    p_cypher = subparser.add_parser("cypher", help="Run a read-only Cypher query against the store")
    p_cypher.add_argument("query", help="Read-only Cypher query")
    p_cypher.add_argument("--path", default=None, help="Store path override")
    p_cypher.set_defaults(_handler=_cmd_cypher)
    _register_dream(subparser)


def _dream_tasks() -> tuple[str, ...]:
    from relatedb_memory import dream

    return dream.TASKS


def _register_dream(subparser: Any) -> None:
    p_dream = subparser.add_parser("dream", help="Run a scheduled Dream task once, or inspect Dream Mode")
    p_dream.add_argument(
        "--task", choices=(*_dream_tasks(), LIFECYCLE_TASK), default=_dream_tasks()[0],
        help="The scheduled task to run: scoped (relatedb-dream, the default), maintenance "
        "(relatedb-dream-maintenance) or patterns (relatedb-dream-patterns); lifecycle runs the older ADR-0009 pass",
    )
    p_dream.add_argument(
        "--dry-run", action="store_true",
        help="Run the chosen task's real code, call the model and record a dry-run DreamRun, but write nothing else",
    )
    p_dream.add_argument(
        "--status", action="store_true",
        help="Print the model route, the last run, pending episodes and checkpoint; reads only, calls no model",
    )
    p_dream.add_argument(
        "--rollback", metavar="RUN_ID", default=None,
        help="Close the facts the given run derived; history is kept and nothing it superseded is reopened",
    )
    p_dream.add_argument("--path", default=None, help="Store path override")
    p_dream.add_argument("--limit", type=_positive_int, default=None, help="Episodes per batch (default: dream_batch_size)")
    p_dream.add_argument("--timeout", type=_positive_seconds, default=None, help="Seconds per model attempt (default: the slot timeout)")
    p_dream.add_argument(
        "--retries", type=_non_negative_int, default=0,
        help="Extra plugin retries of a transient model failure, on top of the Hermes retries (default: 0)",
    )
    p_dream.set_defaults(_handler=_cmd_dream)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes relatedb-memory", description="RelateDB memory store CLI")
    register_cli(parser)
    return parser


def relatedb_command(args: argparse.Namespace) -> int:
    handler = getattr(args, "_handler", None)
    if handler is None:
        return 1
    return int(handler(args))


def main(argv: Sequence[str] | None = None, *, ctx: Any = None, embedder: Any = None, provider: Any = None) -> int:
    """Run the CLI. ``ctx`` is the plugin context the host captured; ``embedder`` mirrors the provider's.

    ``provider`` is the memory provider that already holds the store: ``dream`` then writes through
    its store, the single writer, instead of opening a second handle (ADR-0012).
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    args._ctx = ctx
    args._embedder = embedder
    args._provider = provider
    return relatedb_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
