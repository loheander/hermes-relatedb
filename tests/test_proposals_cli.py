"""``hermes relatedb-memory proposals``: list, approve, reject, reassign, approve-episode (#128, ADR-0023)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import cli
from relatedb_memory import scoped
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

PG = "Billing uses PostgreSQL 16"
TEA = "Likes tea"
COFFEE = "Drinks coffee"


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM_STRICT_PROVENANCE", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=4))
    yield p
    p.shutdown()


@pytest.fixture
def ctx():
    sys.path.insert(0, str(Path(__file__).parent / "e2e"))
    from dream_support import FakePluginContext

    fake = FakePluginContext()
    fake.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    return fake


def _profile(provider, pid, text, created):
    provider.store.submit(
        lambda conn: conn.execute(
            "MERGE (p:ProfileProposal {id: $id}) SET p.text = $t, p.status = 'pending', p.target = 'USER.md', "
            "p.createdAt = $c",
            {"id": pid, "t": text, "c": created},
        )
    )


def _held(provider, ctx, text=PG, scope="project-a", episode_project="project-b", n=1):
    provider.store.record_episode(
        episode_id=f"ep-{n}", session="s", kind="message", at=f"2026-03-0{n}T10:00:00Z", text="chat",
        project=episode_project,
    )
    ctx.llm.script({"observations": [{"scope": scope, "kind": "decision", "topic": "database", "text": text}]})
    scoped.run_scoped_pass(ctx, provider)
    return [h for h in provider.dream_held_back() if h["text"] == text][0]


def _run(provider, capsys, *argv):
    code = cli.main(["proposals", *argv], provider=provider)
    out = capsys.readouterr()
    return code, out.out, out.err


def _open(provider, slot):
    return [r["t"] for r in provider.store.run(
        "MATCH (f:Fact) WHERE f.slot = $s AND f.closedAt IS NULL RETURN f.text AS t", s=slot)]


def _facts(provider, text):
    return provider.store.run("MATCH (f:Fact) WHERE f.text = $t RETURN f.slot AS slot, f.closedAt AS closed", t=text)


def test_list_shows_both_kinds_pending_first_and_json_is_stable(provider, ctx, capsys):
    _profile(provider, "up-done", COFFEE, "2026-03-01T10:00:00Z")
    provider.approve_dream_proposal("up-done")
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    held = _held(provider, ctx)

    code, out, _ = _run(provider, capsys, "list", "--status", "all", "--json")
    assert code == 0
    rows = json.loads(out)["proposals"]
    assert [r["status"] for r in rows] == ["pending", "pending", "approved"]
    assert {r["kind"] for r in rows[:2]} == {"profile", "held-back"}
    assert out == json.dumps(json.loads(out), default=str, sort_keys=True) + "\n"
    by_id = {r["id"]: r for r in rows}
    assert by_id["up-1"]["lands_in"].endswith("USER.md")
    assert by_id[held["id"]]["lands_in"] == "dream/project-a/database"
    assert set(by_id["up-1"]) == {"id", "kind", "status", "text", "lands_in"}

    code, again, _ = _run(provider, capsys, "list", "--status", "all", "--json")
    assert again == out


def test_list_defaults_to_pending_and_hides_the_decision_unless_asked(provider, ctx, capsys):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    _held(provider, ctx)
    code, out, _ = _run(provider, capsys, "list")
    assert code == 0 and TEA in out and "held back" in out and PG not in out
    code, out, _ = _run(provider, capsys, "list", "--show-decision")
    assert PG in out
    rows = json.loads(_run(provider, capsys, "list", "--json")[1])["proposals"]
    assert all("decision" not in r for r in rows)
    rows = json.loads(_run(provider, capsys, "list", "--json", "--show-decision")[1])["proposals"]
    assert [r["decision"] for r in rows if r["kind"] == "held-back"] == [PG]


def test_list_status_filters(provider, ctx, capsys):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    _profile(provider, "up-2", COFFEE, "2026-03-03T10:00:00Z")
    provider.approve_dream_proposal("up-1")
    provider.reject_dream_proposal("up-2")
    ids = lambda status: [r["id"] for r in json.loads(_run(provider, capsys, "list", "--status", status, "--json")[1])["proposals"]]  # noqa: E731
    assert ids("pending") == [] and ids("approved") == ["up-1"] and ids("rejected") == ["up-2"]
    assert sorted(ids("all")) == ["up-1", "up-2"]
    assert "No proposals." in _run(provider, capsys, "list")[1]


def test_approve_profile_appends_to_user_md_mirrors_and_is_idempotent(provider, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    code, out, _ = _run(provider, capsys, "approve", "up-1")
    assert code == 0 and "USER.md" in out and "approved up-1" in out
    assert scoped.user_md_entries(tmp_path) == [TEA]
    assert len(_facts(provider, TEA)) == 1 and _facts(provider, TEA)[0]["closed"] is None
    assert provider.dream_proposals()[0]["status"] == "approved"

    code, out, _ = _run(provider, capsys, "approve", "up-1")
    assert code == 0 and "unchanged" in out
    assert scoped.user_md_entries(tmp_path) == [TEA]
    assert len(_facts(provider, TEA)) == 1


def test_reject_profile_writes_nothing_and_leaves_the_pending_list(provider, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    code, out, _ = _run(provider, capsys, "reject", "up-1")
    assert code == 0 and "USER.md is unchanged" in out
    assert scoped.user_md_entries(tmp_path) == []
    assert _facts(provider, TEA) == []
    assert provider.dream_proposals()[0]["status"] == "rejected"
    assert "No proposals." in _run(provider, capsys, "list")[1]
    # A second reject changes nothing, and a rejected proposal cannot be approved into USER.md.
    assert _run(provider, capsys, "reject", "up-1")[0] == 0
    assert _run(provider, capsys, "approve", "up-1")[0] == 0
    assert scoped.user_md_entries(tmp_path) == [] and provider.dream_proposals()[0]["status"] == "rejected"


def test_reject_an_approved_profile_proposal_fails(provider, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    provider.approve_dream_proposal("up-1")
    code, _, err = _run(provider, capsys, "reject", "up-1")
    assert code == 1 and "already approved" in err
    assert scoped.user_md_entries(tmp_path) == [TEA]


def test_a_rejected_preference_is_not_proposed_again(provider, ctx, capsys):
    provider.store.record_episode(
        episode_id="ep-1", session="s", kind="message", at="2026-03-01T10:00:00Z", text="chat", project=None
    )
    ctx.llm.script({"observations": [{"kind": "preference", "text": TEA}]})
    scoped.run_scoped_pass(ctx, provider)
    [proposal] = provider.dream_proposals()
    assert _run(provider, capsys, "reject", proposal["id"])[0] == 0
    provider.store.record_episode(
        episode_id="ep-2", session="s", kind="message", at="2026-03-02T10:00:00Z", text="chat", project=None
    )
    ctx.llm.script({"observations": [{"kind": "preference", "text": TEA}]})
    scoped.run_scoped_pass(ctx, provider)
    assert [(p["id"], p["status"]) for p in provider.dream_proposals()] == [(proposal["id"], "rejected")]


def test_held_back_approve_reassign_reject_use_the_provider_methods(provider, ctx, capsys):
    a = _held(provider, ctx, text="A decision", scope="project-a", n=1)
    b = _held(provider, ctx, text="B decision", scope="project-a", n=2)
    c = _held(provider, ctx, text="C decision", scope="project-a", n=3)

    code, out, _ = _run(provider, capsys, "approve", a["id"])
    assert code == 0 and "dream/project-a/database" in out
    assert _open(provider, "dream/project-a/database") == ["A decision"]

    code, out, _ = _run(provider, capsys, "reassign", b["id"], "--project", "project-z")
    assert code == 0 and "dream/project-z/database" in out
    assert _open(provider, "dream/project-z/database") == ["B decision"]

    code, out, _ = _run(provider, capsys, "reject", c["id"])
    assert code == 0 and "rejected" in out
    statuses = {h["id"]: h["status"] for h in provider.dream_held_back()}
    assert statuses == {a["id"]: "approved", b["id"]: "reassigned", c["id"]: "rejected"}

    code, _, err = _run(provider, capsys, "approve", a["id"])
    assert code == 1 and "already approved" in err


def test_reassign_json_and_invalid_project(provider, ctx, capsys):
    held = _held(provider, ctx)
    code, out, err = _run(provider, capsys, "reassign", held["id"], "--project", "a/b")
    assert code == 1 and err.strip() and provider.dream_held_back()[0]["status"] == "pending"
    code, out, _ = _run(provider, capsys, "reassign", held["id"], "--project", "project-z", "--json")
    assert json.loads(out)["results"] == [
        {"id": held["id"], "kind": "held-back", "status": "reassigned", "slot": "dream/project-z/database"}
    ]


def test_reassign_a_profile_proposal_is_refused(provider, capsys):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    code, _, err = _run(provider, capsys, "reassign", "up-1", "--project", "project-z")
    assert code == 1 and "only a held back decision" in err


def test_unknown_ids_exit_non_zero_with_a_clear_message_and_change_nothing(provider, ctx, capsys):
    held = _held(provider, ctx)
    for verb in ("approve", "reject"):
        code, out, err = _run(provider, capsys, verb, held["id"], "nope")
        assert code == 1 and "no proposal or held back decision 'nope'" in err and out == ""
    assert _run(provider, capsys, "reassign", "nope", "--project", "p")[0] == 1
    assert _run(provider, capsys, "approve-episode", "ep-none")[0] == 1
    assert provider.dream_held_back()[0]["status"] == "pending"


def test_approve_all_pending_by_kind_and_skips_items_naming_no_project(provider, ctx, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    held = _held(provider, ctx)
    code, out, _ = _run(provider, capsys, "approve", "--all-pending", "--kind", "profile")
    assert code == 0 and scoped.user_md_entries(tmp_path) == [TEA]
    assert provider.dream_held_back()[0]["status"] == "pending"
    code, out, _ = _run(provider, capsys, "approve", "--all-pending", "--kind", "held-back")
    assert code == 0 and provider.dream_held_back()[0]["status"] == "approved"
    assert held["id"] in out
    code, out, _ = _run(provider, capsys, "approve", "--all-pending")
    assert code == 0 and "Nothing pending" in out


def test_approve_all_pending_does_both_kinds(provider, ctx, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    _held(provider, ctx)
    code, out, _ = _run(provider, capsys, "approve", "--all-pending", "--json")
    assert code == 0
    assert sorted(r["kind"] for r in json.loads(out)["results"]) == ["held-back", "profile"]
    assert _open(provider, "dream/project-a/database") == [PG]
    assert scoped.user_md_entries(tmp_path) == [TEA]


def test_approve_needs_ids_or_all_pending(provider, capsys):
    code, _, err = _run(provider, capsys, "approve")
    assert code == 1 and "--all-pending" in err
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    code, _, err = _run(provider, capsys, "approve", "up-1", "--all-pending")
    assert code == 1 and "not both" in err


def test_approve_episode_approves_every_held_item_of_the_episode(provider, ctx, capsys):
    provider.store.record_episode(
        episode_id="ep-1", session="s", kind="message", at="2026-03-01T10:00:00Z", text="chat", project="project-b"
    )
    ctx.llm.script({"observations": [
        {"scope": "project-a", "kind": "decision", "topic": "database", "text": PG},
        {"scope": "project-a", "kind": "decision", "topic": "queue", "text": "Use Redis streams"},
    ]})
    scoped.run_scoped_pass(ctx, provider)
    code, out, _ = _run(provider, capsys, "approve-episode", "ep-1")
    assert code == 0 and "dream/project-a/database" in out and "dream/project-a/queue" in out
    assert {h["status"] for h in provider.dream_held_back()} == {"approved"}
    assert _run(provider, capsys, "approve-episode", "ep-1")[0] == 1  # nothing pending is left


def test_without_a_provider_the_cli_opens_the_store_itself_and_needs_no_context(provider, ctx, capsys, tmp_path):
    _profile(provider, "up-1", TEA, "2026-03-02T10:00:00Z")
    provider.flush_sync()
    provider.shutdown()  # the single writer: release the store as a stopped gateway would
    embedder = FakeEmbedder(dim=4)
    assert cli.main(["proposals", "approve", "up-1"], embedder=embedder) == 0
    assert "USER.md" in capsys.readouterr().out
    assert cli.main(["proposals", "list", "--status", "approved", "--json"], embedder=embedder) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["proposals"]] == ["up-1"]
    assert scoped.user_md_entries(tmp_path) == [TEA]


def test_parser_registers_the_subcommands():
    parser = cli.build_parser()
    for argv in (["proposals", "list"], ["proposals", "approve", "x"], ["proposals", "reject", "x"],
                 ["proposals", "reassign", "x", "--project", "p"], ["proposals", "approve-episode", "e"]):
        assert parser.parse_args(argv)._handler is cli._cmd_proposals
