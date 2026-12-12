"""Structure of the package (#130): shared Dream pass pipeline, public helpers, table-driven tools."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from relatedb_memory import dream, heldback, maintenance, passes, patterns, scoped, store as store_module
from relatedb_memory.provider import RelateDBMemoryProvider

PACKAGE = Path(passes.__file__).parent
MODULES = sorted(PACKAGE.glob("*.py"))


def test_no_module_uses_an_underscore_name_of_another_module():
    names = {p.stem for p in MODULES}
    offenders: list[str] = []
    for path in MODULES:
        tree = ast.parse(path.read_text())
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level < 1:
                continue
            for alias in node.names:
                if node.module is None and alias.name in names:
                    aliases[alias.asname or alias.name] = alias.name
                if alias.name.startswith("_"):
                    offenders.append(f"{path.name}: imports {alias.name}")
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
                and node.attr.startswith("_")
                and not node.attr.startswith("__")
            ):
                offenders.append(f"{path.name}:{node.lineno}: {aliases[node.value.id]}.{node.attr}")
    assert offenders == []


@pytest.mark.parametrize("module", [dream, scoped, patterns, maintenance, heldback])
def test_passes_do_not_define_their_own_run_record_helpers(module):
    for name in ("_record_run", "_run_props", "_write_run_op", "_rows", "_slot_changed_since", "_now", "_text_or"):
        assert not hasattr(module, name), f"{module.__name__}.{name} duplicates relatedb_memory.passes"


def test_the_recall_row_query_is_defined_once():
    source = Path(store_module.__file__).read_text()
    assert len(re.findall(r"RETURN f\.id AS id, f\.text AS text, f\.slot AS slot, f\.origin AS origin", source)) == 1


def test_every_pass_publishes_through_one_store_operation():
    for module in (dream, scoped, patterns, heldback):
        source = Path(module.__file__).read_text()
        assert "store.transaction()" not in source, module.__name__


def test_the_tool_table_names_a_handler_for_every_tool():
    names = {s["function"]["name"] for s in RelateDBMemoryProvider().get_tool_schemas()}
    assert set(RelateDBMemoryProvider._TOOL_HANDLERS) == names
    for method in RelateDBMemoryProvider._TOOL_HANDLERS.values():
        assert callable(getattr(RelateDBMemoryProvider, method))


def test_an_unknown_tool_returns_the_json_error(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(tmp_path))
    try:
        assert json.loads(p.handle_tool_call("relatedb_nope", {})) == {"error": "Unknown tool: relatedb_nope"}
    finally:
        p.shutdown()
