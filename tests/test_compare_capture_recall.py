"""The ADR-0021 recall comparison script runs offline with the fake embedder (#149)."""

from __future__ import annotations

from relatedb_memory.embedder import FakeEmbedder
from tools import compare_capture_recall as cmp


def test_comparison_runs_with_fake_embedder_and_renders_table(capsys):
    assert cmp.main(["--embedder", "fake"]) == 0
    out = capsys.readouterr().out
    assert "| user | 16 |" in out
    assert "| assistant | 16 |" in out
    assert "| tail | 3 |" in out


def test_regressed_flags_a_worse_after():
    ok = cmp.Row("user", 0.5, 0.5, 4, "higher")
    bad = cmp.Row("assistant", 0.1, 0.4, 4, "lower")
    assert not cmp.regressed([ok])
    assert cmp.regressed([ok, bad])


def test_evaluate_returns_one_row_per_group():
    rows = cmp.evaluate(FakeEmbedder(dim=64))
    assert [r.group for r in rows] == ["user", "assistant", "tail"]
