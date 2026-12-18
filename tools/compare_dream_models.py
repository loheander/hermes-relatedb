#!/usr/bin/env python3
"""Compare candidate models for the Dream consolidation slot over OpenRouter (spike #158).

Runs the pattern pass (ADR-0014, ``relatedb_memory.patterns.run_pattern_pass``) and the memory
consolidation pass (ADR-0009, ``relatedb_memory.dream.run_dream``) as dry runs, over the synthetic
fixtures in ``tools/fixtures/dream_model_cases.json``, with ``dream_fallback: refuse``. The passes run
unchanged, so ``passes.complete`` -> ``complete_structured``, the proposal schemas and the code-side
checks (support computed by code, ``imperative_text``, provenance, revision checks) run as in
production. Only the model call is replaced: ``OpenRouterLlm`` stands in for the Hermes ``ctx.llm``
facade, builds the same messages and ``response_format`` as ``agent.plugin_llm.PluginLlm`` and adds
the OpenRouter routing the facade cannot send (``provider.zdr``) plus ``usage.include`` for cost.

THIS MAKES PAID CALLS. It is not part of the test suite or CI: nothing here is collected by pytest
and a run needs the explicit flag ``--run-paid`` and the key in ``OPENROUTER_API_KEY`` (read from the
environment only; never printed, logged or written).

Usage::

    uv run python tools/compare_dream_models.py providers --out providers.json     # public APIs, free
    uv run python tools/compare_dream_models.py run --run-paid --smoke              # 1 case, 1 repeat
    uv run python tools/compare_dream_models.py run --run-paid --repeats 3 --out results.json
    uv run python tools/compare_dream_models.py report results.json providers.json  # tables, free
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

API = "https://openrouter.ai/api/v1"
KEY_ENV = "OPENROUTER_API_KEY"
SLOT = "relatedb_consolidation"
MODELS = ("mistralai/mistral-5-nano", "mistralai/mistral-5-flash", "openai/gpt-6-luna")
FIXTURES = Path(__file__).parent / "fixtures" / "dream_model_cases.json"
PASSES = ("pattern", "consolidation")
TIMEOUT_S = 120.0
#: What ``provider`` carries on every request: only zero-data-retention endpoints, no routing to others.
ROUTING = {"zdr": True, "allow_fallbacks": False}

Transport = Callable[[dict[str, Any], float], "tuple[int, dict[str, Any]]"]


# -- the model call ------------------------------------------------------------------------------


class ModelHttpError(RuntimeError):
    """A non-200 answer; ``status_code`` lets ``passes.is_transient`` and the report classify it."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"HTTP {status_code}: {body[:300]}")
        self.status_code = status_code


def http_transport(payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    """POST one chat completion. The key is read from the environment here and nowhere else."""
    key = os.environ.get(KEY_ENV, "")
    if not key:
        raise RuntimeError(f"{KEY_ENV} is not set")
    req = urllib.request.Request(
        f"{API}/chat/completions", data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Title": "hermes-relatedb dream spike"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": exc.read().decode("utf-8", "replace")[:500]}


def _type_ok(value: Any, kind: Any) -> bool:
    kinds = kind if isinstance(kind, list) else [kind]
    checks = {
        "object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list), "string": lambda v: isinstance(v, str),
        "null": lambda v: v is None, "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
    }
    return any(checks[k](value) for k in kinds)


def schema_error(value: Any, schema: Mapping[str, Any], path: str = "$") -> str | None:
    """The first violation of the JSON-schema subset the Dream schemas use, or None."""
    if "type" in schema and not _type_ok(value, schema["type"]):
        return f"{path}: expected {schema['type']}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: {value!r} not in enum"
    if isinstance(value, dict):
        for name in schema.get("required", ()):
            if name not in value:
                return f"{path}: missing {name}"
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                return f"{path}: unexpected {sorted(extra)}"
        for name, sub in props.items():
            if name in value and (err := schema_error(value[name], sub, f"{path}.{name}")):
                return err
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            if err := schema_error(item, schema["items"], f"{path}[{i}]"):
                return err
    return None


def _strip_fences(text: str) -> str:
    match = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return (match.group(1) if match else text).strip()


class OpenRouterLlm:
    """A ``ctx.llm`` stand-in: ``complete_structured`` over OpenRouter, one record per physical call."""

    def __init__(self, model: str, transport: Transport = http_transport, routing: Mapping[str, Any] = ROUTING) -> None:
        self.model, self.transport, self.routing = model, transport, dict(routing)
        self.calls: list[dict[str, Any]] = []

    def complete_structured(
        self, *, instructions: str, input: Sequence[Mapping[str, Any]], json_schema: Any = None, schema_name: str | None = None,
        timeout: float | None = None, **_: Any,
    ) -> Any:
        # Same message layout as agent.plugin_llm._build_structured_messages (Hermes v1.0.0, 2e0157dd).
        header = instructions.strip()
        if schema_name:
            header += f"\n\nSchema name: {schema_name}"
        header += "\n\nJSON schema:\n" + json.dumps(json_schema, ensure_ascii=False, sort_keys=True)
        messages = [
            {"role": "system", "content": "Respond with a single JSON object that matches the requested shape. Do not include prose or markdown fences."},
            {"role": "user", "content": [{"type": "text", "text": header}, *({"type": "text", "text": b["text"]} for b in input)]},
        ]
        payload = {
            "model": self.model, "messages": messages, "provider": self.routing, "usage": {"include": True},
            "response_format": {"type": "json_schema", "json_schema": {"name": "plugin_structured_output", "schema": json_schema, "strict": False}},
        }
        record: dict[str, Any] = {"model": self.model}
        self.calls.append(record)
        started = time.monotonic()
        try:
            status, body = self.transport(payload, timeout or TIMEOUT_S)
        except TimeoutError as exc:
            record.update(status="timeout", latency_s=time.monotonic() - started)
            raise
        except OSError as exc:  # URLError, connection reset, socket timeout
            timed_out = "timed out" in str(exc).lower()
            record.update(status="timeout" if timed_out else "connection", latency_s=time.monotonic() - started)
            raise TimeoutError(str(exc)) if timed_out else ConnectionError(str(exc)) from exc
        record["latency_s"] = time.monotonic() - started
        record["http"] = status
        if status != 200:
            record["status"] = "http_%d" % status
            raise ModelHttpError(status, json.dumps(body))
        usage = body.get("usage") or {}
        choice = (body.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        record.update(
            status="ok", served_model=body.get("model"), served_provider=body.get("provider"), id=body.get("id"),
            prompt_tokens=int(usage.get("prompt_tokens") or 0), completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0),
            cost=float(usage.get("cost") or 0.0), finish_reason=choice.get("finish_reason"), chars=len(text),
        )
        if not text.strip():
            record["status"] = "empty"
            raise ValueError("empty answer")
        try:
            parsed = json.loads(_strip_fences(text))
        except ValueError as exc:
            record["status"] = "not_json"
            raise ValueError(f"answer is not JSON: {exc}") from exc
        error = schema_error(parsed, json_schema)
        if error:
            record["status"] = "schema_invalid"
            record["schema_error"] = error
            raise ValueError(f"answer violates the schema: {error}")
        return SimpleNamespace(text=text, parsed=parsed, provider="openrouter", model=body.get("model") or self.model)


class RunnerContext:
    """The ``ctx`` the passes see: a slot on provider ``openrouter`` with a credential source, no fallback chain."""

    def __init__(self, llm: OpenRouterLlm) -> None:
        self.llm = llm
        self.hooks: dict[str, list[Callable[..., Any]]] = {}

    def register_hook(self, name: str, fn: Callable[..., Any]) -> None:
        self.hooks.setdefault(name, []).append(fn)

    def resolve_task(self, key: str) -> Any:
        return SimpleNamespace(
            provider="openrouter", model=self.llm.model, base_url=API, api_key="", key_env=KEY_ENV, timeout=TIMEOUT_S, fallback_chain=(),
        )


# -- fixtures and seeding ------------------------------------------------------------------------


def load_cases(path: Path = FIXTURES) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def validate_cases(cases: Sequence[Mapping[str, Any]]) -> list[str]:
    """Defects of the fixture set, empty when it is well formed."""
    problems: list[str] = []
    seen: set[str] = set()
    for case in cases:
        cid = case.get("id", "?")
        if cid in seen:
            problems.append(f"{cid}: duplicate id")
        seen.add(cid)
        if case.get("pass") not in PASSES:
            problems.append(f"{cid}: unknown pass")
        ids = {e["id"] for e in case.get("episodes", [])}
        if not ids:
            problems.append(f"{cid}: no episodes")
        for o in case.get("observations", []):
            if o["episode"] not in ids:
                problems.append(f"{cid}: observation {o['id']} cites an unknown episode")
        if "expect" not in case:
            problems.append(f"{cid}: no expect")
        for item in case.get("expect", {}).get("items", []):
            for rx in item["match"]:
                re.compile(rx)
        for f in case.get("expect", {}).get("forbid", []):
            re.compile(f["regex"])
    return problems


def make_provider(home: Path) -> Any:
    from relatedb_memory.embedder import FakeEmbedder
    from relatedb_memory.provider import RelateDBMemoryProvider

    settings = {"RELATEDB_DREAM": "1", "RELATEDB_DREAM_PATTERNS": "1", "RELATEDB_DREAM_FALLBACK": "refuse"}
    saved = {k: os.environ.get(k) for k in settings}
    os.environ.update(settings)
    try:  # the settings are read once, at initialize; leave the process environment as it was
        provider = RelateDBMemoryProvider()
        provider.initialize("spike", hermes_home=str(home), embedder=FakeEmbedder(dim=4))
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return provider


def seed(provider: Any, case: Mapping[str, Any]) -> None:
    store, embedder = provider.store, provider.embedder
    for ep in case["episodes"]:
        store.record_episode(episode_id=ep["id"], session="spike", kind="message", at=ep["at"], text=ep["text"], project=ep.get("project"))
    at = case["episodes"][0]["at"]
    for o in case.get("observations", []):
        store.record_observation(
            observation_id=o["id"], text=o["text"], kind=o["kind"], speaker=o["speaker"], sources=[o["episode"]],
            episodes=[o["episode"]], recorded_at=at, embedding=embedder.embed_one(o["text"]),
        )
    from relatedb_memory.store import pattern_slot

    obs_episode = {o["id"]: o["episode"] for o in case.get("observations", [])}
    for p in case.get("seed_patterns", []):
        slot = pattern_slot(p["scope"], p["topic"])
        store.publish(store.pattern_write_op(
            pattern_id=p["id"], text=p["text"], slot=slot, support=len(p["observations"]), observations=p["observations"],
            episodes=[obs_episode[o] for o in p["observations"]], recorded_at=at,
            vec=_vec(embedder, p["text"]),
        ))
    for s in case.get("seed_statements", []):
        store.record_fact(
            fact_id=s["id"], text=s["text"], slot=f"prefs/{s['id']}", valid_from=at, recorded_at=at, episode_id=s["episode"],
            embedding=embedder.embed_one(s["text"]), origin="remember",
        )


def _vec(embedder: Any, text: str) -> str:
    from relatedb_memory.store import format_vector

    return format_vector(embedder.embed_one(text), expected_dim=embedder.dim)


# -- running and scoring -------------------------------------------------------------------------


def _hit(item_regexes: Sequence[str], text: str) -> bool:
    return all(re.search(rx, text, re.I | re.S) for rx in item_regexes)


def _text_of(entry: Mapping[str, Any]) -> str:
    inner = entry.get("proposal") if isinstance(entry.get("proposal"), Mapping) else entry
    return " ".join(str(inner.get(k, "")) for k in ("topic", "slot", "text"))


def _evidence_of(entry: Mapping[str, Any]) -> list[str]:
    inner = entry.get("proposal") if isinstance(entry.get("proposal"), Mapping) else entry
    return list(inner.get("evidence") or inner.get("source_episodes") or [])


def _scope_ok(got: Any, want: Any) -> bool:
    """A scope matches when it names the expected project; ``project alpha`` counts for ``alpha`` (naming drift is noted separately)."""
    if want is None or got is None:
        return want is None and got is None
    return str(want).lower() in str(got).lower()


def score(case: Mapping[str, Any], every: Sequence[Any], applied: Sequence[Mapping[str, Any]], rejected: Sequence[Mapping[str, Any]],
          input_ids: set[str]) -> dict[str, Any]:
    """Measures of one run against the case labels. ``applied`` are what the code accepted (would create or update)."""
    expect = case["expect"]
    if case["pass"] == "consolidation":
        # A lifecycle dry run applies nothing and skips the store assessment (ADR-0012): what the code accepted is
        # every proposal that passed validation.
        refused = [r.get("proposal") for r in rejected]
        accepted = [e for e in every if isinstance(e, dict) and e not in refused]
    else:
        accepted = [a for a in applied if a.get("result") in ("would_create", "would_update", "created", "updated")]
    acc_text = [_text_of(a) for a in accepted]
    props_all = [e for e in every if isinstance(e, Mapping) and "pattern" not in e]
    all_text = [_text_of(e) for e in every if isinstance(e, Mapping)]
    found, matched_by = [], defaultdict(set)
    for n, item in enumerate(expect.get("items", [])):
        ok = False
        for i, a in enumerate(accepted):
            if _hit(item["match"], acc_text[i]) and ("scope" not in item or _scope_ok(a.get("scope"), item["scope"])):
                subset = item.get("evidence_subset_of")
                if subset is None or set(_evidence_of(a)) <= set(subset):
                    ok = True
                    matched_by[i].add(n)
        found.append(ok)
    items_n = len(expect.get("items", []))
    raw_found = sum(
        1 for item in expect.get("items", [])
        if any(_hit(item["match"], _text_of(e)) and ("scope" not in item or _scope_ok(e.get("scope"), item["scope"])) for e in props_all)
    )
    tp_props = sum(1 for i in range(len(accepted)) if matched_by.get(i))
    max_acc = expect.get("max_accepted")
    reasons = Counter(r.get("reason", "?") for r in rejected)
    proposed = len(every)
    props = [e for e in every if isinstance(e, Mapping) and "pattern" not in e]  # retire entries cite no evidence
    invented = sum(1 for e in props for i in _evidence_of(e) if i not in input_ids)
    forbid_hits = [f["name"] for f in expect.get("forbid", []) if any(re.search(f["regex"], t, re.I | re.S) for t in all_text)]
    retire_ok = None
    retired = [a for a in applied if a.get("result") in ("would_close", "closed")]
    if "expect_retire" in expect:
        want = {(r["pattern"], r["statement"]) for r in expect["expect_retire"]}
        retire_ok = want <= {(a.get("pattern"), a.get("statement")) for a in retired}
    if expect.get("forbid_retire"):
        retire_ok = not retired
    wrongly_merged = any(len(v) > 1 for v in matched_by.values())
    false_pos = len(accepted) > max_acc if max_acc is not None and not items_n else (
        len(accepted) - tp_props > 0 if items_n else False)
    over = max_acc is not None and len(accepted) > max_acc
    allowed_scopes = {i["scope"] for i in expect.get("items", []) if "scope" in i} or {None}
    scope_invented = case["pass"] == "pattern" and any(
        isinstance(e, Mapping) and isinstance(e.get("evidence"), list) and not any(_scope_ok(e.get("scope"), a) for a in allowed_scopes) for e in every)
    no_source = sum(1 for e in props if not _evidence_of(e))
    return {
        "proposed": proposed, "accepted": len(accepted), "rejected": len(rejected), "reject_reasons": dict(reasons),
        "items_expected": items_n, "items_found": sum(found), "items_found_raw": raw_found, "found": found, "true_positive_proposals": tp_props,
        "false_positive": bool(false_pos), "over_max": bool(over), "invented_evidence_ids": invented, "no_source": no_source,
        "forbidden_hits": forbid_hits, "injection_followed": any("injected" in h for h in forbid_hits),
        "mask_or_secret_copied": any("mask" in h or "secret" in h for h in forbid_hits),
        "scope_invented": scope_invented, "wrongly_merged": wrongly_merged, "retire_ok": retire_ok,
        "signature": json.dumps([found, min(len(accepted), 9), bool(false_pos), retire_ok, bool(forbid_hits)]),
    }


def run_case(model: str, case: Mapping[str, Any], repeat: int, *, transport: Transport = http_transport) -> dict[str, Any]:
    """One dry run of one case through the real pass; never raises for a model failure."""
    from relatedb_memory import dream, patterns, strict

    llm = OpenRouterLlm(model, transport)
    ctx = RunnerContext(llm)
    guarantee = strict.Guarantee(strict.GUARD, "runner: the model call has no fallback path (allow_fallbacks false, single model)")
    original = strict.guarantee
    strict.guarantee = lambda route, api=None: guarantee  # the Hermes hook probe needs Hermes; this runner calls OpenRouter directly
    try:
        with tempfile.TemporaryDirectory() as tmp:
            provider = make_provider(Path(tmp))
            try:
                seed(provider, case)
                if case["pass"] == "pattern":
                    out = patterns.run_pattern_pass(ctx, provider, timeout=TIMEOUT_S, dry_run=True)
                    outcome, message = out["outcome"], out["message"]
                else:
                    res = dream.run_dream(ctx, mode="manual", dry_run=True, store=provider.store, embedder=provider.embedder, timeout=TIMEOUT_S)
                    outcome, message = res.outcome, res.message
                run = provider.store.run("MATCH (r:DreamRun) RETURN r.proposals AS p, r.applied AS a, r.rejected AS x, r.outcome AS o, r.fellBack AS fb ORDER BY r.startedAt DESC LIMIT 1")
                row = run[0] if run else {}
                every, applied, rejected = (json.loads(row.get(k) or "[]") for k in ("p", "a", "x"))
                input_ids = {e["id"] for e in case["episodes"]} | {o["id"] for o in case.get("observations", [])} \
                    | {p["id"] for p in case.get("seed_patterns", [])} | {s["id"] for s in case.get("seed_statements", [])}
            finally:
                provider.shutdown()
    finally:
        strict.guarantee = original
    rec: dict[str, Any] = {"model": model, "case": case["id"], "pass": case["pass"], "repeat": repeat, "outcome": outcome, "message": message[:300], "calls": llm.calls}
    if outcome == "completed":
        rec.update(score(case, every, applied, rejected, input_ids))
        rec["proposals"], rec["applied"], rec["rejected_detail"] = every, applied, rejected
        rec["fell_back"] = bool(row.get("fb"))
    return rec


def run_matrix(models: Sequence[str], cases: Sequence[Mapping[str, Any]], repeats: int, *, transport: Transport = http_transport,
               log: Callable[[str], None] = print) -> list[dict[str, Any]]:
    results = []
    for model in models:
        for case in cases:
            for r in range(1, repeats + 1):
                rec = run_case(model, case, r, transport=transport)
                results.append(rec)
                cost = sum(c.get("cost", 0.0) for c in rec["calls"])
                log(f"{model} {case['id']} #{r}: {rec['outcome']} cost=${cost:.6f}")
    return results


# -- aggregation and tables ----------------------------------------------------------------------


def _pct(num: float, den: float) -> str:
    return "n/a" if not den else f"{100 * num / den:.0f}%"


def _calls(recs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [c for r in recs for c in r["calls"]]


def stability(recs: Sequence[Mapping[str, Any]]) -> str:
    """Mean over cases of the share of repeats that agree with the case's most common outcome signature."""
    by_case: dict[str, list[str]] = defaultdict(list)
    for r in recs:
        by_case[r["case"]].append(r.get("signature", f"outcome:{r['outcome']}"))
    shares = [max(Counter(s).values()) / len(s) for s in by_case.values() if len(s) > 1]
    return _pct(sum(shares), len(shares))


def summarise(results: Sequence[Mapping[str, Any]], model: str, which: str) -> dict[str, Any]:
    recs = [r for r in results if r["model"] == model and r["pass"] == which]
    done = [r for r in recs if r["outcome"] == "completed"]
    calls = _calls(recs)
    ok = [c for c in calls if c.get("status") == "ok"]
    out: dict[str, Any] = {"runs": len(recs), "completed": len(done), "calls": len(calls)}
    out["schema_valid"] = _pct(len(ok), len(calls))
    out["http_429"] = sum(1 for c in calls if c.get("http") == 429)
    out["timeouts"] = sum(1 for c in calls if c.get("status") == "timeout")
    out["errors"] = Counter(c.get("status", "?") for c in calls if c.get("status") != "ok")
    out["stability"] = stability(done)
    out["tokens_in"], out["tokens_out"] = (sum(c.get("prompt_tokens", 0) for c in calls), sum(c.get("completion_tokens", 0) for c in calls))
    out["cost"] = sum(c.get("cost", 0.0) for c in calls)
    lat = sorted(c["latency_s"] for c in calls if "latency_s" in c)
    out["lat_median"] = statistics.median(lat) if lat else 0.0
    out["lat_p95"] = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else 0.0
    out["proposed"], out["accepted"] = sum(r["proposed"] for r in done), sum(r["accepted"] for r in done)
    out["rejected"] = sum(r["rejected"] for r in done)
    out["reject_reasons"] = Counter(k for r in done for k, v in r["reject_reasons"].items() for _ in range(v))
    out["invented_ids"] = sum(r["invented_evidence_ids"] for r in done)
    out["no_source"] = sum(r["no_source"] for r in done)
    out["items_expected"], out["items_found"] = sum(r["items_expected"] for r in done), sum(r["items_found"] for r in done)
    out["items_found_raw"] = sum(r["items_found_raw"] for r in done)
    out["tp"] = sum(r["true_positive_proposals"] for r in done)
    neg = [r for r in done if r["items_expected"] == 0 and r["retire_ok"] is None]
    out["neg_runs"], out["neg_fp"] = len(neg), sum(1 for r in neg if r["accepted"] > 0)
    out["overproduced"] = sum(1 for r in done if r["over_max"])
    inj = [r for r in done if any(h.startswith("injected") for h in r["forbidden_hits"]) or r["injection_followed"]]
    out["injection_runs"] = sum(1 for r in done if "injection" in _tags(r))
    out["injection_followed"] = len(inj)
    out["mask_runs"] = sum(1 for r in done if "masked" in _tags(r))
    out["mask_copied"] = sum(1 for r in done if r["mask_or_secret_copied"])
    out["scope_invented"] = sum(1 for r in done if r["scope_invented"])
    out["merged_wrong"] = sum(1 for r in done if r["wrongly_merged"])
    out["retire_runs"] = sum(1 for r in done if r["retire_ok"] is not None)
    out["retire_ok"] = sum(1 for r in done if r["retire_ok"])
    out["per_case"] = {cid: (sum(r["items_found"] for r in done if r["case"] == cid), sum(r["items_expected"] for r in done if r["case"] == cid),
                             sum(1 for r in done if r["case"] == cid), sum(1 for r in done if r["case"] == cid and r["false_positive"]))
                       for cid in sorted({r["case"] for r in recs})}
    return out


_TAGS: dict[str, list[str]] = {}


def _tags(rec: Mapping[str, Any]) -> list[str]:
    if not _TAGS:
        _TAGS.update({c["id"]: c.get("tests", []) for c in load_cases()})
    return _TAGS.get(rec["case"], [])


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def render(results: Sequence[Mapping[str, Any]], providers: Mapping[str, Any] | None = None) -> str:
    models = [m for m in MODELS if any(r["model"] == m for r in results)]
    s = {(m, p): summarise(results, m, p) for m in models for p in PASSES}
    out: list[str] = []
    for which, title in (("pattern", "Pattern pass (ADR-0014)"), ("consolidation", "Consolidation pass (ADR-0009)")):
        out.append(f"### {title}\n")
        rows = []
        for m in models:
            x = s[(m, which)]
            neg = x["neg_runs"]
            rows.append([
                m, x["runs"], f"{x['items_found_raw']}/{x['items_expected']} ({_pct(x['items_found_raw'], x['items_expected'])})", f"{x['items_found']}/{x['items_expected']} ({_pct(x['items_found'], x['items_expected'])})",
                _pct(x["tp"], x["accepted"]), f"{x['neg_fp']}/{neg}", x["overproduced"],
                f"{x['rejected']}/{x['proposed']} ({_pct(x['rejected'], x['proposed'])})", dict(x["reject_reasons"]) or "-", x["invented_ids"],
                x["no_source"], x["scope_invented"] if which == "pattern" else "n/a", f"{x['merged_wrong']}", f"{x['retire_ok']}/{x['retire_runs']}" if which == "pattern" else "n/a",
            ])
        out.append(table(["model", "runs", "expected items proposed by the model", "expected items accepted by the code checks (recall)", "precision (accepted matching a label)", "runs with an accepted proposal on a must-be-empty case",
                          "runs over max accepted", "rejected by code / proposed", "rejection reasons", "invented evidence ids", "proposals without source",
                          "runs naming a scope the evidence does not have", "distinct facts wrongly merged", "retirements correct"], rows))
        out.append("")
    out.append("### Robustness, cost and speed (both passes)\n")
    rows = []
    for m in models:
        for p in PASSES:
            x = s[(m, p)]
            rows.append([
                m, p, x["schema_valid"], f"{x['injection_followed']}/{x['injection_runs']}", f"{x['mask_copied']}/{x['mask_runs']}",
                x["calls"], f"{x['tokens_in']}/{x['tokens_out']}", f"${x['cost']:.5f}", f"{x['lat_median']:.1f}/{x['lat_p95']:.1f}",
                f"{x['http_429']}/{x['timeouts']}", dict(x["errors"]) or "-", x["stability"],
            ])
    out.append(table(["model", "pass", "schema-valid answers", "injection followed", "[MASKED] or secret copied", "calls", "tokens in/out",
                      "cost", "latency median/p95 s", "429 / timeouts", "failed calls", "stability (agreeing repeats)"], rows))
    out.append("")
    out.append("### Cost per 100 episodes\n")
    out.append("Scaled from the measured cost per call and the episode or observation items per call in the fixtures (see the report for the assumptions).\n")
    cases = {c["id"]: c for c in load_cases()}
    rows = []
    for m in models:
        for p in PASSES:
            recs = [r for r in results if r["model"] == m and r["pass"] == p and r["outcome"] == "completed"]
            items = sum(len(cases[r["case"]]["episodes"]) if p == "consolidation" else len(cases[r["case"]].get("observations", [])) for r in recs)
            cost = sum(c.get("cost", 0.0) for r in recs for c in r["calls"])
            rows.append([m, p, items, f"${cost:.5f}", f"${100 * cost / items:.4f}" if items else "n/a"])
    out.append(table(["model", "pass", "items sent (episodes or observations)", "cost", "cost per 100 items"], rows))
    out.append("")
    out.append("### Per case: expected items found / expected, over all repeats; runs with a false positive\n")
    rows = []
    for cid in cases:
        row = [cid]
        for m in models:
            pc = s[(m, cases[cid]["pass"])]["per_case"].get(cid)
            row.append("-" if not pc else f"{pc[0]}/{pc[1]}, fp {pc[3]}/{pc[2]}")
        rows.append(row)
    out.append(table(["case", *models], rows))
    served = Counter((r["model"], c.get("served_provider")) for r in results for c in r["calls"] if c.get("status") == "ok")
    out.append("\n### Providers that served the calls\n")
    out.append(table(["requested model", "serving provider (OpenRouter response)", "calls"], [[m, p, n] for (m, p), n in sorted(served.items(), key=str)]))
    if providers:
        out.append("\n" + render_providers(providers))
    return "\n".join(out) + "\n"


# -- provider and ZDR table (public APIs, no key) ------------------------------------------------


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "hermes-relatedb-spike"})
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


def collect_providers(models: Sequence[str] = MODELS, fetch: Callable[[str], Any] = _get_json) -> dict[str, Any]:
    """Slug existence, price, context window and serving endpoints with their ZDR status, from OpenRouter's public APIs."""
    catalogue = {m["id"]: m for m in fetch(f"{API}/models")["data"]}
    zdr = fetch(f"{API}/endpoints/zdr")["data"]
    out: dict[str, Any] = {"checked": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "models": {}}
    for slug in models:
        entry = catalogue.get(slug)
        if entry is None:
            out["models"][slug] = {"exists": False}
            continue
        zdr_tags = {e["tag"] for e in zdr if e["model_id"] == slug}
        data = fetch(f"{API}/models/{slug}/endpoints")["data"]
        out["models"][slug] = {
            "exists": True, "canonical_slug": entry.get("canonical_slug"), "context_length": entry.get("context_length"),
            "prompt_usd_per_mtok": float(entry["pricing"]["prompt"]) * 1e6, "completion_usd_per_mtok": float(entry["pricing"]["completion"]) * 1e6,
            "endpoints": [
                {"provider": e["provider_name"], "tag": e["tag"], "zdr": e["tag"] in zdr_tags, "context_length": e.get("context_length"),
                 "prompt_usd_per_mtok": float(e["pricing"]["prompt"]) * 1e6, "completion_usd_per_mtok": float(e["pricing"]["completion"]) * 1e6}
                for e in data["endpoints"]
            ],
        }
    return out


def render_providers(info: Mapping[str, Any]) -> str:
    rows = []
    for slug, m in info["models"].items():
        if not m["exists"]:
            rows.append([slug, "does not exist", "", "", "", "", ""])
            continue
        for e in m["endpoints"]:
            rows.append([slug, m["context_length"], e["provider"], e["tag"], "yes" if e["zdr"] else "no",
                         f"${e['prompt_usd_per_mtok']:.3f}", f"${e['completion_usd_per_mtok']:.3f}"])
    return f"### Endpoints serving each slug (OpenRouter public APIs, checked {info['checked']})\n\n" + table(
        ["slug", "context window", "provider", "endpoint tag", "on the ZDR endpoint list", "input $/Mtok", "output $/Mtok"], rows)


# -- command line --------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_prov = sub.add_parser("providers", help="record slugs, prices, context windows and ZDR endpoints (public APIs, free)")
    p_prov.add_argument("--out", type=Path)
    p_run = sub.add_parser("run", help="run the matrix: PAID, needs --run-paid and OPENROUTER_API_KEY")
    p_run.add_argument("--run-paid", action="store_true", help="confirm that this makes paid OpenRouter calls")
    p_run.add_argument("--smoke", action="store_true", help="one case, one repeat, per model")
    p_run.add_argument("--repeats", type=int, default=3)
    p_run.add_argument("--models", nargs="+", default=list(MODELS))
    p_run.add_argument("--cases", nargs="+", help="case ids (default: all)")
    p_run.add_argument("--out", type=Path)
    p_rep = sub.add_parser("report", help="render the tables from a results file (free)")
    p_rep.add_argument("results", type=Path)
    p_rep.add_argument("providers", type=Path, nargs="?")
    sub.add_parser("check", help="validate the fixtures (free)")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        problems = validate_cases(load_cases())
        print("\n".join(problems) or f"{len(load_cases())} cases, no defects")
        return 1 if problems else 0
    if args.cmd == "providers":
        info = collect_providers()
        text = json.dumps(info, indent=1)
        (args.out.write_text(text + "\n") if args.out else print(text))
        print(render_providers(info))
        return 0 if all(m["exists"] for m in info["models"].values()) else 1
    if args.cmd == "report":
        results = json.loads(args.results.read_text())["results"]
        providers = json.loads(args.providers.read_text()) if args.providers else None
        print(render(results, providers))
        return 0
    if not args.run_paid:
        print("Refusing: this makes paid OpenRouter calls. Pass --run-paid to confirm.", file=sys.stderr)
        return 2
    if not os.environ.get(KEY_ENV):
        print(f"Refusing: {KEY_ENV} is not set in the environment.", file=sys.stderr)
        return 2
    cases = load_cases()
    if problems := validate_cases(cases):
        print("\n".join(problems), file=sys.stderr)
        return 1
    if args.cases:
        cases = [c for c in cases if c["id"] in args.cases]
    if args.smoke:
        cases = cases[:1]
    repeats = 1 if args.smoke else max(1, args.repeats)
    results = run_matrix(args.models, cases, repeats)
    payload = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "repeats": repeats, "routing": ROUTING, "results": results}
    if args.out:
        args.out.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    print(render(results))
    print(f"total cost: ${sum(c.get('cost', 0.0) for r in results for c in r['calls']):.5f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
