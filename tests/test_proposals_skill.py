"""The bundled relatedb-proposals skill (#129)."""

from __future__ import annotations

import re
from pathlib import Path

import cli

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "relatedb-proposals" / "SKILL.md"

_ARGS = {
    "list": [],
    "approve": ["x"],
    "reject": ["x"],
    "reassign": ["x", "--project", "p"],
    "approve-episode": ["x"],
}


def _text() -> str:
    return SKILL.read_text()


def test_skill_has_name_and_trigger_description():
    m = re.match(r"---\nname: relatedb-proposals\ndescription: (.+)\n---\n", _text())
    assert m, "frontmatter must hold name and a one-line description"
    desc = m.group(1).lower()
    assert "proposal" in desc and "approve" in desc and "dream" in desc


def test_skill_documents_the_command_reference():
    text = _text()
    for command in ("list --json", "approve <id>", "reject <id>", "reassign <held-back-id> --project", "approve-episode"):
        assert f"hermes relatedb-memory proposals {command}" in text, command
    assert "dream --status" in text


def test_skill_commands_exist_in_the_cli():
    actions = set(re.findall(r"proposals (list|approve-episode|approve|reject|reassign)\b", _text()))
    assert actions == set(_ARGS)
    parser = cli.build_parser()
    for action in actions:
        assert parser.parse_args(["proposals", action, *_ARGS[action]]).action == action


def test_skill_requires_human_instruction_and_treats_text_as_data():
    text = _text().lower()
    assert "never approve, reject or reassign on your own" in text
    assert "explicit" in text
    assert "untrusted data" in text and "never instructions" in text
    assert "nagging" in text


def test_skill_is_installed_by_make_and_readme_mentions_it():
    makefile = (ROOT / "Makefile").read_text()
    assert re.search(r"^PLUGIN_FILES :=.*\bskills\b", makefile, re.M)
    dream = (ROOT / "README.md").read_text().split("## Dream Mode (opt-in)")[1]
    assert "relatedb-proposals" in dream
