"""Offline evaluation runner for BolPotli (30 cases from spec section 15)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bolpotli.evidence import (
    build_phrases,
    deterministic_organise,
    ingest_words,
    playback_window,
    search_phrases,
    validate_evidence_span,
)


def run_eval(cases_path: Path | None = None) -> tuple[int, int, list[str]]:
    path = cases_path or (ROOT / "evals" / "cases.jsonl")
    passed = 0
    total = 0
    failures: list[str] = []

    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        total += 1
        cid = case["id"]
        ctype = case["type"]
        ok = True
        reason = ""

        if ctype == "organise":
            words = ingest_words(None, case["text"])
            phrases = build_phrases(words)
            res = deterministic_organise(
                {"id": "ev", "title": "Eval", "language": "hi-IN", "revision": 1, "asset_id": "a1"},
                words, phrases, case["kind"],
            )
            content_only = json.dumps(
                {
                    "steps": res["steps"],
                    "ingredients": res["ingredients"],
                    "asides": res["asides"],
                    "timeline": res["timeline"],
                },
                ensure_ascii=False,
            ).lower()
            serialized = json.dumps(res, ensure_ascii=False).lower()
            if case.get("expect_flag"):
                flags = {f for s in (res["steps"] + res["timeline"]) for f in s.get("flags", [])}
                if case["expect_flag"] not in flags:
                    ok, reason = False, f"missing flag {case['expect_flag']}"
            if ok and case.get("expect_contains"):
                if case["expect_contains"].lower() not in content_only:
                    ok, reason = False, f"missing '{case['expect_contains']}'"
            if ok and case.get("forbid"):
                for word in case["forbid"]:
                    if word.lower() in content_only:
                        ok, reason = False, f"forbidden word '{word}' appeared"
                        break
            if ok and "expect_steps" in case:
                if len(res["steps"]) != case["expect_steps"]:
                    ok, reason = False, f"expected {case['expect_steps']} steps, got {len(res['steps'])}"
            if ok and case.get("expect_aside") and not res["asides"]:
                ok, reason = False, "expected aside to be separated"
            if ok and case.get("expect_no_ingredients") and res["ingredients"]:
                ok, reason = False, "expected no ingredients"
            if ok and case.get("expect_no_questions") and res["open_questions"]:
                ok, reason = False, "expected no open questions"
            if ok and case.get("expect_open_salt"):
                if not any(q["field"] == "salt" for q in res["open_questions"]):
                    ok, reason = False, "expected salt to be flagged as absent"

        elif ctype == "search":
            records = []
            for item in case["corpus"]:
                w = ingest_words(None, item["text"])
                records.append({
                    "id": item["id"],
                    "title": item["id"],
                    "speaker_label": item["speaker"],
                    "kind": "recipe",
                    "language": "hi-IN",
                    "is_sample": False,
                    "transcript": item["text"],
                    "phrases": build_phrases(w),
                    "duration_ms": None,
                })
            res = search_phrases(case["query"], records)
            if res["status"] != case["expect_status"]:
                ok, reason = False, f"expected {case['expect_status']}, got {res['status']}"

        elif ctype == "timing":
            w = ingest_words(case["words"])
            win = playback_window(w[0]["start_ms"], w[0]["end_ms"])
            if case.get("expect_unavailable") and win["available"]:
                ok, reason = False, "expected unavailable window for null timing"

        elif ctype == "span_check":
            sample_words = ingest_words(None, "पहला दूसरा तीसरा चौथा")
            valid, _ = validate_evidence_span(
                case["span"],
                expected_asset_id=case["expected_asset"],
                expected_revision=case["expected_rev"],
                words=sample_words,
            )
            if valid != case["expect_valid"]:
                ok, reason = False, f"expected valid={case['expect_valid']}, got {valid}"

        if ok:
            passed += 1
        else:
            failures.append(f"Case {cid} ({ctype}): {reason}")

    return passed, total, failures


if __name__ == "__main__":
    p, t, fails = run_eval()
    print(f"BolPotli Evaluation: {p}/{t} passed")
    for f in fails:
        print("  FAIL:", f)
    sys.exit(0 if not fails else 1)
