#!/usr/bin/env python3
"""Compare captured-fact recall before and after ADR-0021 (#133, #149).

Builds one fixture store per variant from the same turns and queries it with the same queries:

* ``before``: the fact shows the user's message but its vector embeds
  ``User: ...\\nAssistant: ...`` (the whole exchange); a long message is embedded whole, so the
  model drops everything past its 512-token window.
* ``after``: the vector embeds exactly the shown text; long text is split by ``chunk_text``
  into facts of one episode, so nothing is cut.

Three query groups: ``user`` (words from the user's message; the turn should be found),
``assistant`` (words only the assistant's reply contains; the turn should NOT be found, because
the fact does not show them) and ``tail`` (words from the end of a long message).

Usage::

    uv run python tools/compare_capture_recall.py                  # real BAAI/bge-small-en-v1.5
    uv run python tools/compare_capture_recall.py --embedder fake  # offline stand-in, not evidence

The real model is downloaded by fastembed on first use. Exit status is 1 when the real run
shows a regression (after worse than before on any group).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from relatedb_memory import config as cfg
from relatedb_memory.config import DEFAULT_EMBEDDING_MODEL
from relatedb_memory.embedder import Embedder, FakeEmbedder, chunk_text, get_embedder
from relatedb_memory.store import RelateStore

AT = "2026-12-12T00:00:00Z"

#: (user message, assistant reply, user-style query, assistant-only query). The user and the
#: assistant talk about different things, as they do when the assistant adds context or advice.
TURNS: list[tuple[str, str, str, str]] = [
    ("I prefer pour-over coffee in the morning", "Espresso machines are loud and need regular descaling.",
     "what coffee do I like to drink", "how do I descale an espresso machine"),
    ("My dog Biscuit is a three year old beagle", "Kubernetes pods restart when a liveness probe fails.",
     "what is my dog's name", "why does a kubernetes pod restart"),
    ("I am planning a hiking trip to Abisko in March", "PostgreSQL autovacuum reclaims dead tuples in the background.",
     "where am I going hiking", "what does postgres autovacuum do"),
    ("I write most of my code in Rust these days", "Sourdough starters need feeding every twelve hours.",
     "which programming language do I use", "how often should I feed a sourdough starter"),
    ("My sister Karin lives in Gothenburg", "The Treaty of Westphalia ended the Thirty Years War in 1648.",
     "where does my sister live", "when did the thirty years war end"),
    ("I am allergic to peanuts and shellfish", "Tailwind utility classes replace hand-written CSS rules.",
     "what foods can't I eat", "what are tailwind utility classes for"),
    ("I usually go running on Tuesday and Thursday evenings", "A mortgage amortization schedule front-loads interest.",
     "when do I exercise", "how does a mortgage amortization schedule work"),
    ("My laptop is a ThinkPad X1 Carbon running Debian", "Photosynthesis converts carbon dioxide and water into glucose.",
     "what computer do I have", "how does photosynthesis make glucose"),
    ("I am learning to play the cello", "TCP uses a three-way handshake to open a connection.",
     "which instrument am I learning", "how does the tcp handshake work"),
    ("I work at a university in Lund as a researcher", "Compost piles need a balance of green and brown material.",
     "where do I work", "how should I balance a compost pile"),
    ("Please remember my passport expires in October 2028", "Rebasing rewrites commit history onto a new base.",
     "when does my passport expire", "what does git rebase do to history"),
    ("I like my tea with oat milk and no sugar", "Monetary policy tightening raises interest rates to curb inflation.",
     "how do I take my tea", "how does tightening monetary policy fight inflation"),
    ("My birthday is on the ninth of June", "Vector databases index embeddings for nearest-neighbour search.",
     "when is my birthday", "what do vector databases index"),
    ("I drive a green Volvo V70 estate", "The mitochondria produce most of a cell's ATP.",
     "what car do I drive", "what do mitochondria produce"),
    ("I am training for a half marathon in September",
     "Regular expressions can backtrack catastrophically on nested quantifiers.",
     "what race am I training for", "why do nested regex quantifiers backtrack badly"),
    ("My favourite author is Ursula Le Guin", "A load balancer spreads requests across several backend servers.",
     "who is my favourite writer", "what does a load balancer do"),
]

#: Long user messages: filler, then one fact at the very end, past the 512-token window.
_FILLER = (
    "Here is the long log of my week with a lot of routine detail about meetings, emails, "
    "errands and small chores that matter little. "
)
TAILS: list[tuple[str, str]] = [
    ("My new apartment key code is the number of the blue door on Linnegatan.", "what is my apartment key code about"),
    ("I decided that the conference talk will be about retrieval over episodic memory.",
     "what will my conference talk be about"),
    ("My grandmother's recipe for cardamom buns uses exactly fifty grams of butter.",
     "how much butter in my grandmother's buns"),
]


@dataclass
class Row:
    group: str
    before: float
    after: float
    n: int
    better: str  # "higher" or "lower"


def _open(tmp: Path, name: str, dim: int) -> RelateStore:
    (tmp / name).mkdir()
    config = cfg.resolve_config(tmp / name, env_get={}.get)
    return RelateStore.open(config, embedding_dim=dim)


def _build(store: RelateStore, emb: Embedder, *, after: bool) -> None:
    for i, (user, assistant, _q, _a) in enumerate(TURNS):
        combined = f"User: {user}\nAssistant: {assistant}"
        store.record_episode(episode_id=f"ep-{i}", session="s", kind="message", at=AT, text=combined)
        store.record_fact(
            fact_id=f"t{i}", text=user, slot=f"turn/s/{i}", valid_from=AT, recorded_at=AT,
            episode_id=f"ep-{i}", embedding=emb.embed_one(user if after else combined), origin="turn",
        )
    for j, (tail, _q) in enumerate(TAILS):
        user = _FILLER * 40 + tail
        combined = f"User: {user}\nAssistant: ok"
        ep = f"ep-L{j}"
        store.record_episode(episode_id=ep, session="s", kind="message", at=AT, text=combined)
        pieces = [c.strip() for c in chunk_text(user)] if after else [user]
        for m, piece in enumerate(p for p in pieces if p):
            store.record_fact(
                fact_id=f"L{j}-{m}", text=piece, slot=f"turn/s/L{j}/{m}", valid_from=AT, recorded_at=AT,
                episode_id=ep, origin="turn", embedding=emb.embed_one(piece if after else combined),
            )


def _hit_ids(store: RelateStore, emb: Embedder, query: str, k: int) -> list[str]:
    hits = store.vector_recall(emb.embed_query(query), k=k, captured_share=1.0)
    return [h["id"] for h in hits]


def evaluate(emb: Embedder, k: int = 3) -> list[Row]:
    scores: dict[str, dict[str, float]] = {}
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        for variant in ("before", "after"):
            store = _open(tmp, variant, emb.dim)
            try:
                _build(store, emb, after=variant == "after")
                user = asst = 0
                for i, (_u, _a, uq, aq) in enumerate(TURNS):
                    user += f"t{i}" in _hit_ids(store, emb, uq, k)
                    asst += f"t{i}" in _hit_ids(store, emb, aq, k)
                tail = sum(
                    any(h.startswith(f"L{j}-") for h in _hit_ids(store, emb, q, k))
                    for j, (_t, q) in enumerate(TAILS)
                )
                scores[variant] = {
                    "user": user / len(TURNS), "assistant": asst / len(TURNS), "tail": tail / len(TAILS),
                }
            finally:
                store.close()
    sizes = {"user": len(TURNS), "assistant": len(TURNS), "tail": len(TAILS)}
    better = {"user": "higher", "assistant": "lower", "tail": "higher"}
    return [Row(g, scores["before"][g], scores["after"][g], sizes[g], better[g]) for g in sizes]


def render(rows: list[Row], k: int, model: str) -> str:
    out = [
        f"Model: {model}   top-{k} hit rate over a fixture store", "",
        "| query group | n | before | after | good direction |", "|---|---|---|---|---|",
    ]
    for r in rows:
        out.append(f"| {r.group} | {r.n} | {r.before:.2f} | {r.after:.2f} | {r.better} |")
    return "\n".join(out)


def regressed(rows: list[Row]) -> bool:
    return any((r.after < r.before) if r.better == "higher" else (r.after > r.before) for r in rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--embedder", choices=("real", "fake"), default="real")
    ap.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    ap.add_argument("-k", type=int, default=3)
    args = ap.parse_args(argv)
    if args.embedder == "fake":
        emb: Embedder = FakeEmbedder(dim=64)
        model = "FakeEmbedder (stand-in, not evidence)"
    else:
        emb, model = get_embedder(args.model), args.model
    rows = evaluate(emb, args.k)
    print(render(rows, args.k, model))
    return 1 if args.embedder == "real" and regressed(rows) else 0


if __name__ == "__main__":
    sys.exit(main())
