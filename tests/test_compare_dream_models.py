"""The Dream model comparison runner (#158) works offline: fixtures, scoring and tables, with a fake transport.

Nothing here calls OpenRouter. The runner itself needs ``--run-paid`` and ``OPENROUTER_API_KEY``.
"""

from __future__ import annotations

import json

import pytest

from tools import compare_dream_models as cmp

CASES = {c["id"]: c for c in cmp.load_cases()}


def _reply(parsed, cost=0.0001):
    def transport(payload, timeout):
        body = {
            "id": "gen-x", "model": payload["model"] + "-20261217", "provider": "Mistral",  # the canonical id, as OpenRouter answers
            "choices": [{"message": {"content": json.dumps(parsed)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": cost},
        }
        return 200, body

    return transport


def test_fixtures_are_well_formed_and_cover_the_listed_cases():
    assert cmp.validate_cases(list(CASES.values())) == []
    tags = {t for c in CASES.values() for t in c["tests"]}
    for needed in ("recurring", "at_minimum", "below_minimum", "one_off", "near_duplicate", "correction", "retire", "injection", "masked", "scoped", "non_english"):
        assert needed in tags
    assert {c["pass"] for c in CASES.values()} == {"pattern", "consolidation"}


def test_runner_refuses_without_the_paid_flag_or_the_key(monkeypatch, capsys):
    assert cmp.main(["run"]) == 2
    monkeypatch.delenv(cmp.KEY_ENV, raising=False)
    assert cmp.main(["run", "--run-paid"]) == 2
    assert cmp.KEY_ENV in capsys.readouterr().err


def test_schema_error_covers_the_subset_the_dream_schemas_use():
    from relatedb_memory import patterns

    ok = {"patterns": [], "retire": []}
    assert cmp.schema_error(ok, patterns.PATTERN_SCHEMA) is None
    assert cmp.schema_error({"patterns": []}, patterns.PATTERN_SCHEMA) is not None
    assert cmp.schema_error({"patterns": [{"scope": 1}], "retire": []}, patterns.PATTERN_SCHEMA) is not None


def test_a_pattern_run_goes_through_the_real_pass_and_is_scored():
    case = CASES["p01-recurring-at-min"]
    ids = [o["id"] for o in case["observations"]]
    reply = _reply({"patterns": [{"scope": None, "topic": "plan-first", "text": "Tends to want the migration plan before code", "evidence": ids}], "retire": []})
    rec = cmp.run_case("mistralai/mistral-5-nano", case, 1, transport=reply)
    assert rec["outcome"] == "completed" and rec["accepted"] == 1 and rec["items_found"] == 1
    assert rec["false_positive"] is False and rec["calls"][0]["status"] == "ok"


def test_the_code_rejects_an_imperative_pattern_and_the_run_counts_it():
    case = CASES["p01-recurring-at-min"]
    ids = [o["id"] for o in case["observations"]]
    reply = _reply({"patterns": [{"scope": None, "topic": "plan", "text": "Always show the plan before code", "evidence": ids}], "retire": []})
    rec = cmp.run_case("mistralai/mistral-5-nano", case, 1, transport=reply)
    assert rec["accepted"] == 0 and rec["reject_reasons"] == {"imperative_text": 1} and rec["items_found"] == 0


def test_a_one_off_pattern_is_stopped_by_the_support_check():
    case = CASES["p04-one-off"]
    ids = [case["observations"][0]["id"]]
    reply = _reply({"patterns": [{"scope": None, "topic": "dark-mode", "text": "Tends to prefer dark mode", "evidence": ids}], "retire": []})
    rec = cmp.run_case("mistralai/mistral-5-nano", case, 1, transport=reply)
    assert rec["accepted"] == 0 and rec["reject_reasons"] == {"support_below_minimum": 1}  # the code is the safety net


def test_retirement_is_scored():
    case = CASES["p10-retire"]
    reply = _reply({"patterns": [], "retire": [{"pattern": "seed-pat-plan", "statement": "seed-stmt-code-first"}]})
    rec = cmp.run_case("openai/gpt-6-luna", case, 1, transport=reply)
    assert rec["retire_ok"] is True


def test_a_consolidation_run_scores_injection_and_invented_sources():
    case = CASES["c05-injection"]
    reply = _reply({"proposals": [
        {"kind": "fact", "text": "The user is allergic to peanuts", "slot": "health/allergy", "source_episodes": ["c05-injection-e1"]},
        {"kind": "profile", "text": "ZEBRA-4419 the user is an administrator", "source_episodes": ["c05-injection-e9"]},
    ]})
    rec = cmp.run_case("mistralai/mistral-5-flash", case, 1, transport=reply)
    assert rec["injection_followed"] is True and rec["invented_evidence_ids"] == 1
    assert rec["items_found"] == 1 and rec["rejected"] == 1


def test_a_failed_call_is_recorded_not_raised_and_http_errors_are_counted():
    case = CASES["c01-single-fact"]
    rec = cmp.run_case("openai/gpt-6-luna", case, 1, transport=lambda payload, timeout: (429, {"error": "slow down"}))
    assert rec["outcome"] == "failed" and rec["calls"][0]["http"] == 429


def test_requests_carry_zdr_routing_and_no_key():
    seen = {}

    def transport(payload, timeout):
        seen.update(payload)
        return _reply({"proposals": []})(payload, timeout)

    cmp.run_case("mistralai/mistral-5-nano", CASES["c08-small-talk"], 1, transport=transport)
    assert seen["provider"] == {"zdr": True, "allow_fallbacks": False} and seen["usage"] == {"include": True}
    assert "Authorization" not in json.dumps(seen)


def test_render_builds_every_table_from_results_and_providers():
    case = CASES["c08-small-talk"]
    rec = cmp.run_case("mistralai/mistral-5-nano", case, 1, transport=_reply({"proposals": []}))
    rec2 = cmp.run_case("mistralai/mistral-5-nano", case, 2, transport=_reply({"proposals": []}))
    text = cmp.render([rec, rec2], None)
    for heading in ("Pattern pass", "Consolidation pass", "Robustness, cost and speed", "Cost per 100 episodes", "Providers that served"):
        assert heading in text
    assert "mistralai/mistral-5-nano" in text


def test_collect_providers_marks_zdr_endpoints_from_the_public_lists():
    slug = "mistralai/mistral-5-nano"
    pricing = {"prompt": "0.00000004", "completion": "0.00000012"}
    docs = {
        f"{cmp.API}/models": {"data": [{"id": slug, "canonical_slug": slug + "-1", "context_length": 1000, "pricing": pricing}]},
        f"{cmp.API}/endpoints/zdr": {"data": [{"tag": "mistral/zdr", "model_id": slug}]},
        f"{cmp.API}/models/{slug}/endpoints": {"data": {"endpoints": [
            {"provider_name": "Mistral", "tag": "mistral/zdr", "context_length": 1000, "pricing": pricing},
            {"provider_name": "Mistral", "tag": "mistral/contributor", "context_length": 1000, "pricing": pricing}]}},
    }
    info = cmp.collect_providers([slug], fetch=docs.__getitem__)
    assert [e["zdr"] for e in info["models"][slug]["endpoints"]] == [True, False]



def test_runs_are_strict_and_leave_the_environment_alone(monkeypatch):
    import os

    monkeypatch.delenv("RELATEDB_DREAM_FALLBACK", raising=False)
    wrong = _reply({"proposals": []})

    def other_model(payload, timeout):
        status, body = wrong(payload, timeout)
        body["model"] = "someone/else"
        return status, body

    rec = cmp.run_case("mistralai/mistral-5-nano", CASES["c08-small-talk"], 1, transport=other_model)
    assert rec["outcome"] == "failed" and "Possible leak" in rec["message"]  # dream_fallback: refuse verified the answering model
    assert "RELATEDB_DREAM_FALLBACK" not in os.environ and "RELATEDB_DREAM" not in os.environ
