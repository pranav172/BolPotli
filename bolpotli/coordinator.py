"""Single-coordinator agent with typed tools and strict evidence validation.

Uses at most ONE structured LLM call per organise request (Sarvam 105B).
All evidence IDs, revisions, asset IDs, and timestamps are verified locally in code.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .config import ALLOWED_LLM_MODELS, get_llm_model
from .evidence import (
    deterministic_organise,
    fold_for_search,
    search_phrases,
    validate_evidence_span,
)
from .sarvam import ProviderError, SarvamClient

PERSONAL_NON_RECIPE_KINDS = ("story", "message", "sound", "plain")

VAGUE_EXPRESSIONS = (
    "थोड़ा", "थोड़ी", "थोड़े", "अंदाज़ से", "अंदाज से", "अंदाज़", "अंदाज",
    "एक चुटकी", "चुटकी", "स्वादानुसार", "अनुसार", "आधा कटोरी", "कटोरी",
    "a little", "to taste", "pinch",
)


def classify_memory(transcript_text: str, kind_hint: str = "plain") -> dict[str, Any]:
    """Tool 1: Classify memory kind deterministically (respects user's explicit choice)."""
    if kind_hint in ("recipe", "skill", "story", "phrase", "object", "message", "sound"):
        return {"kind": kind_hint, "source": "user_or_hint", "needs_structuring": kind_hint in ("recipe", "skill")}

    low = fold_for_search(transcript_text)
    recipe_cues = ("तेल", "जीरा", "नमक", "मिर्च", "आलू", "उबाल", "पकाओ", "भूनो", "हल्दी", "दही", "oil", "cumin", "potato", "salt", "boil", "fry")
    skill_cues = ("तरीका", "ट्रिक", "ठीक", "सीखा", "trick", "fix", "how to")
    story_cues = ("ट्रेन", "याद", "बचपन", "साल", "1985", "पटना", "train", "remember", "childhood", "story")
    message_cues = ("जन्मदिन", "शुभकामना", "प्यार", "birthday", "wish", "love")

    if any(c in low for c in recipe_cues):
        return {"kind": "recipe", "source": "heuristic", "needs_structuring": True}
    if any(c in low for c in skill_cues):
        return {"kind": "skill", "source": "heuristic", "needs_structuring": True}
    if any(c in low for c in message_cues):
        return {"kind": "message", "source": "heuristic", "needs_structuring": False}
    if any(c in low for c in story_cues):
        return {"kind": "story", "source": "heuristic", "needs_structuring": False}
    return {"kind": "plain", "source": "heuristic", "needs_structuring": False}


_NUM_WORDS = (
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+(?:\.\d+)?)\b"
)
_UNIT_WORDS = (
    r"\b(?:tbsp|tablespoon|tablespoons|tsp|teaspoon|teaspoons|cup|cups|ml|litre|liter|gram|grams|kg|gm)\b"
)
_TEMP_PATTERNS = (r"\b\d{2,3}\s*°?\s*[cf]\b", r"\bdegrees?\b", r"\bcelcius\b", r"\bcelsius\b", r"\bfahrenheit\b")
_DURATION_PATTERNS = (r"\b\d+\s*(?:min|mins|minute|minutes|sec|secs|second|seconds|hour|hours|hr|hrs)\b",)
_NEG_EN = (r"\bdo not\b", r"\bdon't\b", r"\bnever\b", r"\bwithout\b", r"\bno\b", r"\bavoid\b")
_NEG_HI = ("मत", "नहीं", "बिना", "ना ")
_ORDER_FIRST = ("पहले", "first")
_ORDER_LAST = ("आखिर", "अंत", "last", "finally", "end")


def check_semantic_support(source_text: str, instruction: str) -> list[str]:
    """Detect unsupported numeric/unit/negation/temp/duration/order drift with zero model calls."""
    issues: list[str] = []
    src = (source_text or "").lower()
    ins = (instruction or "").lower()
    if not src or not ins:
        return issues

    src_nums = set(re.findall(_NUM_WORDS, src))
    ins_nums = set(re.findall(_NUM_WORDS, ins))
    if ins_nums - src_nums:
        # Check whether the source used a vague Hindi measure without exact digits
        if any(v.lower() in src for v in VAGUE_EXPRESSIONS) or not src_nums:
            issues.append("invented_quantity")

    src_units = set(re.findall(_UNIT_WORDS, src))
    ins_units = set(re.findall(_UNIT_WORDS, ins))
    if ins_units and not (ins_units & src_units):
        issues.append("changed_or_invented_unit")

    src_neg = any(m in src for m in _NEG_HI) or any(re.search(p, src) for p in _NEG_EN)
    ins_neg = any(m in ins for m in _NEG_HI) or any(re.search(p, ins) for p in _NEG_EN)
    if src_neg and not ins_neg:
        issues.append("removed_negation")

    if any(re.search(p, ins) for p in _TEMP_PATTERNS) and not any(re.search(p, src) for p in _TEMP_PATTERNS):
        issues.append("unsupported_temperature")

    if any(re.search(p, ins) for p in _DURATION_PATTERNS) and not any(re.search(p, src) for p in _DURATION_PATTERNS):
        issues.append("invented_duration")

    src_first = any(k in src for k in _ORDER_FIRST)
    src_last = any(k in src for k in _ORDER_LAST)
    ins_first = any(k in ins for k in _ORDER_FIRST)
    ins_last = any(k in ins for k in _ORDER_LAST)
    if (src_first and ins_last and not src_last) or (src_last and ins_first and not src_first):
        issues.append("reversed_ordering")

    return issues


def validate_evidence(
    draft: dict[str, Any],
    *,
    memory_id: str,
    asset_id: str | None,
    transcript_revision: int,
    words: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Tool 3: Strictly validate every evidence span and resolve timestamps from real words."""
    rejected: list[dict[str, Any]] = []

    def check_item_list(items: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
        clean: list[dict[str, Any]] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            spans = item.get("evidence") or []
            if not spans:
                rejected.append({"section": label, "reason": "missing_evidence"})
                continue
            valid_spans = []
            first_start_ms: int | None = None
            last_end_ms: int | None = None
            for sp in spans:
                # Reject cross-recording references explicitly
                if sp.get("memory_id") not in (None, memory_id):
                    rejected.append({"section": label, "reason": "wrong_memory"})
                    continue
                ok, why = validate_evidence_span(
                    sp,
                    expected_asset_id=asset_id,
                    expected_revision=transcript_revision,
                    words=words,
                )
                if not ok:
                    rejected.append({"section": label, "reason": why})
                    continue
                fw, lw = sp["first_word"], sp["last_word"]
                w_slice = words[fw : lw + 1]
                slice_text = " ".join(w.get("text", "") for w in w_slice).strip()
                # Semantic grounding guard: if a model supplies a quote, it must match the real word slice
                claimed_quote = str(item.get("quote") or "").strip()
                if claimed_quote and fold_for_search(claimed_quote) not in fold_for_search(slice_text):
                    rejected.append({"section": label, "reason": "quote_mismatch"})
                    continue
                st = next((w.get("start_ms") for w in w_slice if isinstance(w.get("start_ms"), int)), None)
                en = next((w.get("end_ms") for w in reversed(w_slice) if isinstance(w.get("end_ms"), int)), None)
                if first_start_ms is None and st is not None:
                    first_start_ms = st
                if en is not None:
                    last_end_ms = en
                valid_spans.append({
                    "memory_id": memory_id,
                    "asset_id": asset_id,
                    "transcript_revision": transcript_revision,
                    "first_word": fw,
                    "last_word": lw,
                })
            if not valid_spans:
                continue
            copied = dict(item)
            copied["evidence"] = valid_spans
            # Programmatically resolved timestamps (never trusted from model)
            copied["start_ms"] = first_start_ms
            copied["end_ms"] = last_end_ms
            # Semantic drift check (preserves original quote and marks for review when unsupported)
            joined_source = " ".join(
                " ".join(w.get("text", "") for w in words[sp["first_word"] : sp["last_word"] + 1])
                for sp in valid_spans
            ).strip()
            sem_issues = check_semantic_support(joined_source, str(item.get("instruction") or item.get("text") or ""))
            if sem_issues:
                copied["quote"] = joined_source
                copied["instruction"] = joined_source
                copied["status"] = "needs_review"
                copied["semantic_warnings"] = sem_issues
                rejected.append({"section": label, "reason": "semantic_unsupported", "issues": sem_issues})
            clean.append(copied)
        return clean

    sanitized = dict(draft)
    sanitized["steps"] = check_item_list(draft.get("steps") or [], "steps")
    sanitized["asides"] = check_item_list(draft.get("asides") or [], "asides")
    sanitized["timeline"] = check_item_list(draft.get("timeline") or [], "timeline")
    return sanitized, rejected


_ING_EN_MAP = {
    "तेल": "oil",
    "सरसों का तेल": "mustard oil",
    "घी": "ghee",
    "मक्खन": "butter",
    "नमक": "salt",
    "चीनी": "sugar",
    "शक्कर": "sugar",
    "गुड़": "jaggery",
    "जीरा": "cumin",
    "राई": "mustard seeds",
    "हींग": "asafoetida",
    "हल्दी": "turmeric",
    "हरी मिर्च": "green chillies",
    "लाल मिर्च": "red chilli",
    "मिर्च": "chilli",
    "आलू": "potatoes",
    "प्याज़": "onion",
    "प्याज": "onion",
    "टमाटर": "tomato",
    "लहसुन": "garlic",
    "अदरक": "ginger",
    "धनिया": "coriander",
    "दही": "curd",
    "दूध": "milk",
    "पानी": "water",
    "मसाले": "spices",
    "मसाला": "spices",
    "चावल": "rice",
    "आटा": "flour",
    "दाल": "lentils",
}


def _is_pure_ascii(text: str) -> bool:
    return all(ord(ch) < 128 for ch in text)


def identify_missing_information(
    draft: dict[str, Any],
    phrases: list[dict[str, Any]],
    kind: str,
) -> list[dict[str, Any]]:
    """Tool 4: Detect vague measures or absent essentials ONLY for recipe/skill memories."""
    if kind in PERSONAL_NON_RECIPE_KINDS:
        return []
    if kind != "recipe":
        return []

    gaps: list[dict[str, Any]] = []
    ingredients = draft.get("ingredients") or []
    for ing in ingredients:
        amt = str(ing.get("amount_spoken") or "").strip().lower()
        name = str(ing.get("name") or "").strip()
        en_name = _ING_EN_MAP.get(name) or (name if _is_pure_ascii(name) else None)
        if amt and any(v.lower() in amt for v in VAGUE_EXPRESSIONS):
            if en_name and "mustard oil" in en_name.lower():
                gaps.append({
                    "field": "mustard oil",
                    "reason": "vague_measure",
                    "prompt_hi": "सरसों का तेल कितना डालना है?",
                    "prompt_en": "How much mustard oil should I add?",
                    "step_id": ing.get("source_step"),
                })
            elif en_name:
                gaps.append({
                    "field": en_name,
                    "reason": "vague_measure",
                    "prompt_hi": f"{name} कितना डालना है?",
                    "prompt_en": f"How much {en_name} should I add?",
                    "step_id": ing.get("source_step"),
                })
            else:
                # Unknown non-ASCII ingredient: natural language-neutral English fallback (never fabricate translation)
                gaps.append({
                    "field": name,
                    "reason": "vague_measure",
                    "prompt_hi": f"{name} कितना डालना है?",
                    "prompt_en": "How much should I add?",
                    "step_id": ing.get("source_step"),
                })

    all_text = " ".join(p.get("text", "") for p in phrases).lower()
    if "नमक" not in all_text and "salt" not in all_text:
        gaps.append({
            "field": "salt",
            "reason": "absent_in_recording",
            "prompt_hi": "इसमें नमक कब और कितना डालते हैं?",
            "prompt_en": "When and how much salt goes in?",
            "step_id": None,
        })
    return gaps


def generate_followup(
    missing: list[dict[str, Any]],
    kind: str,
    existing_followups: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Tool 5: Return AT MOST ONE useful follow-up question; never repeat answered/skipped fields."""
    if kind in PERSONAL_NON_RECIPE_KINDS or not missing:
        return None
    suppressed = {
        (f.get("field_name") or "").strip().lower()
        for f in (existing_followups or [])
        if f.get("status") in ("answered", "skipped")
    }
    for gap in missing:
        fld = (gap.get("field") or "").strip().lower()
        if fld and fld not in suppressed:
            return dict(gap)
    return None


def retrieve_memory(
    query: str,
    records: list[dict[str, Any]],
    *,
    speaker_filter: str | None = None,
) -> dict[str, Any]:
    """Tool 6: Zero-cost local grounded search returning supported, ambiguous, or absent."""
    return search_phrases(query, records, speaker_filter=speaker_filter)


def extract_structured_knowledge(
    memory: dict[str, Any],
    words: list[dict[str, Any]],
    phrases: list[dict[str, Any]],
    kind: str,
    *,
    sarvam_client: SarvamClient | None = None,
    use_live_llm: bool = False,
) -> tuple[dict[str, Any], str, int, str | None]:
    """Tool 2: Run at most ONE structured LLM call (Sarvam 105B) or deterministic offline fallback."""
    asset_id = memory.get("asset_id")
    revision = memory.get("revision", 1)
    if use_live_llm and sarvam_client and sarvam_client.configured and not memory.get("is_sample"):
        selected_model = get_llm_model()
        try:
            payload, latency_ms = sarvam_client.organise_with_105b(
                kind=kind,
                title=memory.get("title") or "Untitled memory",
                language=memory.get("language") or "",
                phrases=phrases,
                words=words,
                asset_id=asset_id,
                revision=revision,
                model=selected_model,
            )
            return payload, selected_model, latency_ms, None
        except ProviderError as e:
            fallback = deterministic_organise(
                {"id": memory["id"], "title": memory.get("title"), "language": memory.get("language"), "revision": revision, "asset_id": asset_id},
                words, phrases, kind,
            )
            p_diag = dict(e.diagnostics or {})
            p_diag["error_code"] = e.code
            fallback["provider_diagnostics"] = p_diag
            lat = int(p_diag.get("latency_ms") or 0)
            return fallback, "offline-deterministic-v1", lat, e.message
        except Exception:
            fallback = deterministic_organise(
                {"id": memory["id"], "title": memory.get("title"), "language": memory.get("language"), "revision": revision, "asset_id": asset_id},
                words, phrases, kind,
            )
            return fallback, "offline-deterministic-v1", 0, "Invalid model output; fell back to local organiser."

    payload = deterministic_organise(
        {"id": memory["id"], "title": memory.get("title"), "language": memory.get("language"), "revision": revision, "asset_id": asset_id},
        words, phrases, kind,
    )
    return payload, "offline-deterministic-v1", 0, None


def make_cache_key(
    operation: str,
    transcript_text: str,
    model: str,
    kind: str,
    revision: int,
    *,
    prompt_version: str = "ORGANISE_v4",
    reasoning_effort: str = "none",
    schema_version: str = "atomic_bilingual_v2",
) -> str:
    raw = json.dumps(
        {
            "op": operation,
            "text": transcript_text,
            "model": model,
            "kind": kind,
            "rev": revision,
            "prompt_version": prompt_version,
            "reasoning_effort": reasoning_effort,
            "schema_version": schema_version,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AgentCoordinator:
    """Orchestrates classification, single-call extraction, evidence validation, and follow-up selection."""

    def __init__(self, sarvam_client: SarvamClient | None = None):
        self.sarvam = sarvam_client

    def coordinate_memory(
        self,
        *,
        memory: dict[str, Any],
        words: list[dict[str, Any]],
        phrases: list[dict[str, Any]],
        transcript_text: str,
        kind_hint: str = "plain",
        existing_followups: list[dict[str, Any]] | None = None,
        use_live_llm: bool = False,
    ) -> dict[str, Any]:
        cls = classify_memory(transcript_text, kind_hint)
        kind = cls["kind"]

        raw_draft, model_used, latency_ms, fallback_reason = extract_structured_knowledge(
            memory,
            words,
            phrases,
            kind,
            sarvam_client=self.sarvam,
            use_live_llm=use_live_llm,
        )

        # Normalize legacy 'transcript_version' keys from deterministic/LLM output into canonical shape
        for section in ("steps", "asides", "timeline"):
            for item in raw_draft.get(section) or []:
                for sp in item.get("evidence") or []:
                    if "transcript_version" not in sp and "transcript_revision" in sp:
                        sp["transcript_version"] = sp["transcript_revision"]

        validated, rejected = validate_evidence(
            raw_draft,
            memory_id=memory["id"],
            asset_id=memory.get("asset_id"),
            transcript_revision=memory.get("revision", 1),
            words=words,
        )

        missing = identify_missing_information(validated, phrases, kind)
        followup = generate_followup(missing, kind, existing_followups)

        validated["open_questions"] = [followup] if followup else []
        validated["missing_fields"] = missing
        validated["source_model"] = model_used
        if fallback_reason:
            validated["fallback_reason"] = fallback_reason

        decision = "clarify" if followup else ("structure" if cls["needs_structuring"] else "none")
        return {
            "decision": decision,
            "classification": cls,
            "derivative": validated,
            "missing": missing,
            "followup": followup,
            "rejected_spans": rejected,
            "model_used": model_used,
            "latency_ms": latency_ms,
            "fallback_reason": fallback_reason,
        }
