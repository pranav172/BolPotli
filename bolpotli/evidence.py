"""Evidence model, word IDs (ms), source validation, and grounded search."""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

MAX_SECONDS = 30.5

# Bilingual aliases for grounded lookup (no embeddings needed for v1)
ALIAS_GROUPS: list[set[str]] = [
    {"maa", "ma", "mummy", "mom", "mother", "माँ", "मां", "मम्मी", "अम्मा"},
    {"papa", "dad", "father", "पापा", "पिता", "अब्बू"},
    {"oil", "tel", "तेल"},
    {"mustard", "sarson", "सरसों"},
    {"cumin", "jeera", "jira", "जीरा"},
    {"chilli", "chili", "mirch", "mirchi", "मिर्च", "हरी"},
    {"green", "hari", "हरी"},
    {"salt", "namak", "नमक"},
    {"sugar", "cheeni", "shakkar", "चीनी", "शक्कर"},
    {"potato", "aloo", "alu", "आलू"},
    {"turmeric", "haldi", "हल्दी"},
    {"onion", "pyaz", "pyaaz", "प्याज़", "प्याज"},
    {"coriander", "dhaniya", "धनिया"},
    {"garlic", "lahsun", "लहसुन"},
    {"ginger", "adrak", "अदरक"},
    {"curd", "yogurt", "dahi", "दही"},
    {"water", "paani", "pani", "पानी"},
    {"heat", "flame", "gas", "आँच", "आंच", "गैस"},
    {"slow", "low", "simmer", "धीमी", "कम"},
    {"last", "end", "aakhir", "आखिर", "अंत"},
    {"first", "pehle", "पहले"},
    {"then", "phir", "fir", "फिर"},
    {"little", "thoda", "thodi", "थोड़ा", "थोड़ी", "अंदाज़"},
    {"boil", "ubal", "उबालकर", "उबाल"},
    {"mash", "मैश"},
    {"roast", "fry", "bhoono", "भूनो", "भून"},
    {"spoon", "chammach", "चम्मच"},
    {"bowl", "katori", "कटोरी"},
    {"train", "रेल", "ट्रेन", "यात्रा", "journey"},
    {"patna", "पटना"},
    {"rain", "baarish", "बारिश", "बरसात"},
]

# Common vague/household units that must be preserved verbatim
VAGUE_MARKERS = (
    "थोड़ा", "थोड़ी", "थोड़े", "अंदाज़", "अंदाज", "अनुसार", "चुटकी",
    "कटोरी", "चम्मच", "मुट्ठी", "कप", "a little", "pinch", "to taste",
)

NEGATION_MARKERS = ("मत", "नहीं", "बिना", "ना ", "do not", "don't", "never", "without", "no ")

ACTION_VERBS = (
    "मिला", "डाल", "काट", "उबाल", "मैश", "भून", "पका", "गरम", "उतार", "चला", "ढक", "छौंक", "पीस",
    "mix", "add", "cut", "chop", "boil", "mash", "fry", "roast", "cook", "heat", "simmer", "stir",
)

PERSONAL_ASIDE_CUES = (
    "पसंद है", "पसंद था", "पसंद थी", "बचपन", "याद है", "अच्छा,", "वैसे,",
    "we always", "dad likes", "papa likes", "maa likes", "everyone loves", "my favourite",
)


def is_personal_aside(text: str) -> bool:
    """Context-aware aside classifier: never marks an action step as an aside just for containing सबको/मुझे/पापा/माँ."""
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    has_action = any(v in t or v in low for v in ACTION_VERBS)
    has_aside_cue = any(c in t or c in low for c in PERSONAL_ASIDE_CUES)
    if has_action and not has_aside_cue:
        return False
    if has_aside_cue and not has_action:
        return True
    # Both present (e.g. "पापा को पसंद है"): treat explicit preference phrase as aside only if no imperative verb
    return has_aside_cue and not any(v in t for v in ("मिला दो", "डालो", "डालना", "काट लो", "उबाल", "भूनो", "पकाओ"))

STOP_QUERY_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "do", "does", "did", "when", "what",
    "how", "much", "many", "to", "in", "on", "of", "for", "go", "goes", "say", "said",
    "put", "add", "did", "kya", "kab", "kitna", "kitni", "hai", "tha", "ko", "ke", "ki",
    "ne", "dalne", "daalne", "dalo", "kaha", "bola", "should", "maa", "ma", "mummy",
    "ने", "को", "में", "से", "कब", "कितना", "कितनी", "क्या", "है", "था", "थी", "थे", "का", "के", "की",
    "डालने", "डालते", "डालना", "डालें", "कहा", "बोला",
}


def time_ok(n: Any) -> bool:
    return type(n) in (float, int) and math.isfinite(n) and 0 <= n <= MAX_SECONDS


def normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").strip()


def fold_for_search(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "").lower()
    norm = re.sub(r"[।,.?!;:\"'()\[\]{}–—-]", " ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def ingest_words(raw_words: list[dict[str, Any]] | None, transcript_text: str = "") -> list[dict[str, Any]]:
    """Assign stable integer word_id values and millisecond timings (nullable)."""
    out: list[dict[str, Any]] = []
    if raw_words:
        for item in raw_words:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            start = item.get("start")
            end = item.get("end")
            valid_time = time_ok(start) and time_ok(end) and float(end) > float(start)
            out.append({
                "word_id": len(out),
                "text": text.strip(),
                "start_ms": int(round(float(start) * 1000)) if valid_time else None,
                "end_ms": int(round(float(end) * 1000)) if valid_time else None,
            })
    elif transcript_text.strip():
        for token in transcript_text.strip().split():
            out.append({
                "word_id": len(out),
                "text": token,
                "start_ms": None,
                "end_ms": None,
            })
    return out


def build_phrases(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group word tokens into playable phrase spans referencing first_word..last_word."""
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    prev_start_ms: int | None = None

    for w in words:
        wid = w.get("word_id")
        text = (w.get("text") or "").strip()
        if not text:
            continue
        start_ms = w.get("start_ms")
        end_ms = w.get("end_ms")
        timed = (
            isinstance(start_ms, int)
            and isinstance(end_ms, int)
            and end_ms > start_ms
            and (prev_start_ms is None or start_ms >= prev_start_ms)
        )

        if not timed:
            if current is not None and current.get("start_ms") is not None:
                current = None
            if current is None:
                current = {
                    "id": f"p{len(rows)}",
                    "first_word": wid,
                    "last_word": wid,
                    "start_ms": None,
                    "end_ms": None,
                    "start": None,
                    "end": None,
                    "text": text,
                }
                rows.append(current)
            else:
                current["last_word"] = wid
                current["text"] += " " + text
            if text.endswith(("।", ".", "?", "!")):
                current = None
            continue

        gap_ms = (start_ms - current["end_ms"]) if (current and current["end_ms"] is not None) else 0
        span_ms = (end_ms - current["start_ms"]) if (current and current["start_ms"] is not None) else 0
        if current is None or current["start_ms"] is None or gap_ms > 640 or span_ms > 5500:
            current = {
                "id": f"p{len(rows)}",
                "first_word": wid,
                "last_word": wid,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "start": round(start_ms / 1000.0, 3),
                "end": round(end_ms / 1000.0, 3),
                "text": text,
            }
            rows.append(current)
        else:
            current["last_word"] = wid
            current["end_ms"] = end_ms
            current["end"] = round(end_ms / 1000.0, 3)
            current["text"] += " " + text

        prev_start_ms = start_ms
        if text.endswith(("।", ".", "?", "!")):
            current = None

    return rows


def split_action_clauses(phrases: list[dict[str, Any]], words: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Split comma/conjunction-joined cooking instructions into atomic local phrase IDs before 105B/organise.

    Preserves chronological order and never invents timestamps — resolves bounds strictly from real words.
    """
    word_list = words or []
    result: list[dict[str, Any]] = []
    # Split clauses on commas followed by sequencing connectors (फिर / और / उसके बाद / तब / then / and)
    splitter = re.compile(r",\s*(?=(?:फिर|और|उसके बाद|तब|आखिर में|then|and)\b)|\s*।\s*")
    for p in phrases:
        text = (p.get("text") or "").strip()
        if not text:
            continue
        raw_parts = [part.strip(" ,।") for part in splitter.split(text) if part.strip(" ,।")]
        if len(raw_parts) <= 1:
            item = dict(p)
            item["id"] = f"p{len(result)}"
            result.append(item)
            continue
        # Map each split clause back to word indices inside this phrase's range
        fw = p.get("first_word")
        lw = p.get("last_word")
        if isinstance(fw, int) and isinstance(lw, int) and word_list and lw < len(word_list):
            cursor = fw
            for idx, part in enumerate(raw_parts):
                p_toks = part.split()
                c_fw = cursor
                c_lw = min(lw, cursor + max(0, len(p_toks) - 1)) if idx < len(raw_parts) - 1 else lw
                if c_fw > lw:
                    c_fw = lw
                if c_lw < c_fw:
                    c_lw = c_fw
                w_slice = word_list[c_fw : c_lw + 1]
                st = next((w.get("start_ms") for w in w_slice if isinstance(w.get("start_ms"), int)), p.get("start_ms"))
                en = next((w.get("end_ms") for w in reversed(w_slice) if isinstance(w.get("end_ms"), int)), p.get("end_ms"))
                display_text = part + ("।" if not part.endswith(("।", ".", "?", "!")) else "")
                result.append({
                    "id": f"p{len(result)}",
                    "first_word": c_fw,
                    "last_word": c_lw,
                    "start_ms": st,
                    "end_ms": en,
                    "start": round(st / 1000.0, 3) if isinstance(st, int) else None,
                    "end": round(en / 1000.0, 3) if isinstance(en, int) else None,
                    "text": display_text,
                })
                cursor = min(lw + 1, c_lw + 1)
        else:
            for part in raw_parts:
                display_text = part + ("।" if not part.endswith(("।", ".", "?", "!")) else "")
                result.append({
                    "id": f"p{len(result)}",
                    "first_word": fw,
                    "last_word": lw,
                    "start_ms": p.get("start_ms"),
                    "end_ms": p.get("end_ms"),
                    "start": p.get("start"),
                    "end": p.get("end"),
                    "text": display_text,
                })
    return result


def legacy_phrases_from_raw(raw_words: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Day 1 compatible phrase list (only timed phrases with float seconds)."""
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    previous = 0.0
    for word in raw_words or []:
        if not isinstance(word, dict):
            continue
        start, end = word.get("start"), word.get("end")
        t = word.get("text")
        if not isinstance(t, str) or not t.strip():
            continue
        if not time_ok(start) or not time_ok(end) or end <= start or start < previous:
            current = None
            continue
        if current is None or start - current["end"] > 0.64 or end - current["start"] > 5.5:
            current = dict(start=start, end=end, text=t)
            rows.append(current)
        else:
            current.update(end=end, text=current["text"] + " " + t)
        previous = start
        if t.endswith(("।", ".", "?", "!")):
            current = None
    return rows


def playback_window(start_ms: int | None, end_ms: int | None, duration_ms: int | None = None) -> dict[str, Any]:
    """Safe playback window with -180ms lead-in and +250ms tail (never invents missing bounds)."""
    if start_ms is None or end_ms is None or end_ms <= start_ms or start_ms < 0:
        return {"available": False, "start_ms": None, "end_ms": None, "label": "Exact position unavailable."}
    safe_start = max(0, start_ms - 180)
    safe_end = min(duration_ms, end_ms + 250) if (duration_ms and duration_ms > 0) else end_ms + 250
    return {
        "available": True,
        "start_ms": safe_start,
        "end_ms": safe_end,
        "start_s": round(safe_start / 1000.0, 3),
        "end_s": round(safe_end / 1000.0, 3),
    }


def validate_evidence_span(
    span: dict[str, Any],
    *,
    expected_asset_id: str | None,
    expected_revision: int,
    words: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Verify an evidence reference belongs to this asset/revision and has valid word bounds."""
    if not isinstance(span, dict):
        return False, "span_not_object"
    if span.get("transcript_version") != expected_revision:
        return False, "stale_revision"
    if expected_asset_id is not None and span.get("asset_id") not in (None, expected_asset_id):
        return False, "wrong_asset"
    fw = span.get("first_word")
    lw = span.get("last_word")
    if not isinstance(fw, int) or not isinstance(lw, int):
        return False, "invalid_word_id"
    if fw < 0 or lw < fw or lw >= len(words):
        return False, "out_of_bounds"
    return True, "ok"


def slice_quote(words: list[dict[str, Any]], first_word: int, last_word: int) -> str:
    return " ".join(w["text"] for w in words[first_word : last_word + 1]).strip()


def expand_token(token: str) -> set[str]:
    low = fold_for_search(token)
    if not low:
        return set()
    expanded = {low}
    for group in ALIAS_GROUPS:
        if low in group:
            expanded.update(group)
    return expanded


def extract_query_terms(query: str) -> list[str]:
    tokens = fold_for_search(query).split()
    terms = [t for t in tokens if len(t) > 1 and t not in STOP_QUERY_WORDS]
    return terms or tokens


def search_phrases(
    query: str,
    records: list[dict[str, Any]],
    *,
    speaker_filter: str | None = None,
) -> dict[str, Any]:
    """Permission-filtered keyword + Hindi/English alias search with honest abstention."""
    raw_query = (query or "").strip()
    if not raw_query:
        return {"status": "absent", "query": "", "matches": [], "message": "Enter a word or question to search."}

    terms = extract_query_terms(raw_query)
    if not terms:
        return {"status": "absent", "query": raw_query, "matches": [], "message": "Try a specific ingredient, person, or detail."}

    matches: list[dict[str, Any]] = []
    for rec in records:
        if speaker_filter and speaker_filter.lower() not in (rec.get("speaker_label") or "").lower():
            continue
        phrases = rec.get("phrases") or []
        if not phrases and rec.get("transcript"):
            words = ingest_words(None, rec["transcript"])
            phrases = build_phrases(words)

        for p in phrases:
            ptext = fold_for_search(p.get("text") or "")
            p_tokens = set(ptext.split())
            score = 0
            matched_terms: list[str] = []
            for t in terms:
                aliases = expand_token(t)
                if aliases & p_tokens or any(a in ptext for a in aliases if len(a) >= 3):
                    score += 1
                    matched_terms.append(t)
            if score > 0:
                matches.append({
                    "memory_id": rec["id"],
                    "title": rec.get("title") or "Untitled memory",
                    "speaker_label": rec.get("speaker_label") or "Unnamed speaker",
                    "kind": rec.get("kind") or "plain",
                    "is_sample": bool(rec.get("is_sample")),
                    "language": rec.get("language") or "",
                    "phrase_id": p.get("id"),
                    "first_word": p.get("first_word"),
                    "last_word": p.get("last_word"),
                    "start_ms": p.get("start_ms"),
                    "end_ms": p.get("end_ms"),
                    "excerpt": p.get("text") or "",
                    "score": score,
                    "coverage": round(score / max(1, len(terms)), 2),
                    "matched_terms": matched_terms,
                    "window": playback_window(p.get("start_ms"), p.get("end_ms"), rec.get("duration_ms")),
                })

    matches.sort(key=lambda m: (m["score"], m["coverage"]), reverse=True)
    # Require meaningful evidence when multiple specific terms are asked
    if not matches:
        return {
            "status": "absent",
            "query": raw_query,
            "matches": [],
            "message": f"I couldn't find '{raw_query}' in your saved recordings.",
            "suggested_followup": f"Want to ask about '{raw_query}' as a follow-up?",
        }

    # Check if two different speakers/memories match the top score
    top_score = matches[0]["score"]
    top_matches = [m for m in matches if m["score"] == top_score]
    distinct_memories = {m["memory_id"] for m in top_matches}
    status = "ambiguous" if len(distinct_memories) > 1 else "supported"

    return {
        "status": status,
        "query": raw_query,
        "matches": matches[:8],
        "distinct_memories": len(distinct_memories),
        "message": (
            f"Found in {len(distinct_memories)} different recordings. Pick the version you want to hear."
            if status == "ambiguous"
            else f"Found {len(matches)} matching {'moment' if len(matches) == 1 else 'moments'}."
        ),
    }


def deterministic_organise(
    memory: dict[str, Any],
    words: list[dict[str, Any]],
    phrases: list[dict[str, Any]],
    kind: str,
) -> dict[str, Any]:
    """Safe offline organizer that preserves spoken wording, vagueness, prohibitions, and asides."""
    steps: list[dict[str, Any]] = []
    asides: list[dict[str, Any]] = []
    ingredients: list[dict[str, Any]] = []
    rev = memory.get("revision", 1)
    asset_id = memory.get("asset_id")

    known_ingredients = [
        ("mustard oil", ("सरसों का तेल", "mustard oil")),
        ("oil", ("तेल", "oil")),
        ("cumin", ("जीरा", "cumin", "jeera")),
        ("potato", ("आलू", "potato", "aloo")),
        ("green chilli", ("हरी मिर्च", "green chilli", "green chili")),
        ("chilli", ("मिर्च", "chilli", "chili")),
        ("salt", ("नमक", "salt")),
        ("sugar", ("चीनी", "शक्कर", "sugar")),
        ("turmeric", ("हल्दी", "turmeric", "haldi")),
        ("onion", ("प्याज़", "प्याज", "onion")),
        ("curd", ("दही", "curd", "yogurt")),
    ]

    for p in split_action_clauses(phrases, words) if kind in ("recipe", "skill") else phrases:
        text = (p.get("text") or "").strip()
        if not text:
            continue
        low = text.lower()
        ev = [{
            "asset_id": asset_id,
            "transcript_version": rev,
            "first_word": p["first_word"],
            "last_word": p["last_word"],
        }]
        is_aside = is_personal_aside(text)
        if is_aside and kind in ("recipe", "skill"):
            asides.append({
                "id": f"aside_{len(asides) + 1}",
                "text": text,
                "start_ms": p.get("start_ms"),
                "end_ms": p.get("end_ms"),
                "evidence": ev,
            })
            continue

        step_id = f"s{len(steps) + 1}"
        flags = []
        if any(m in low or m in text for m in NEGATION_MARKERS):
            flags.append("prohibition")
        if any(m in low or m in text for m in VAGUE_MARKERS):
            flags.append("spoken_measure")

        steps.append({
            "id": step_id,
            "instruction": text,
            "quote": text,
            "start_ms": p.get("start_ms"),
            "end_ms": p.get("end_ms"),
            "evidence": ev,
            "flags": flags,
            "status": "draft",
        })

        if kind == "recipe":
            for label, triggers in known_ingredients:
                if any(tr in low or tr in text for tr in triggers):
                    spoken_amount = None
                    for vm in VAGUE_MARKERS:
                        if vm in text or vm in low:
                            spoken_amount = vm
                            break
                    # Avoid duplicate generic "oil" when "mustard oil" already captured
                    if label == "oil" and any(i["name"] == "mustard oil" and i["source_step"] == step_id for i in ingredients):
                        continue
                    if label == "chilli" and any(i["name"] == "green chilli" and i["source_step"] == step_id for i in ingredients):
                        continue
                    ingredients.append({
                        "name": label,
                        "amount_spoken": spoken_amount,
                        "normalized_amount": None,
                        "source_step": step_id,
                    })

    # Detect open gaps honestly (never invent salt/quantities)
    open_questions: list[dict[str, Any]] = []
    if kind == "recipe":
        all_text = " ".join(p.get("text", "") for p in phrases).lower()
        if "नमक" not in all_text and "salt" not in all_text:
            open_questions.append({
                "field": "salt",
                "reason": "absent_in_recording",
                "prompt_hi": "इसमें नमक कब और कितना डालते हैं?",
                "prompt_en": "When and how much salt goes in?",
                "step_id": None,
            })
        # Surface one crisp vague-measure follow-up for mustard oil when spoken vaguely
        for ing in ingredients:
            if ing.get("name") == "mustard oil" and ing.get("amount_spoken"):
                open_questions.insert(0, {
                    "field": "mustard oil",
                    "reason": "vague_measure",
                    "prompt_hi": "सरसों का तेल कितना डालना है?",
                    "prompt_en": "How much mustard oil should I use?",
                    "step_id": ing.get("source_step"),
                })
                break

    return {
        "kind": kind,
        "title": memory.get("title") or "Untitled memory",
        "language": memory.get("language") or "",
        "steps": steps if kind in ("recipe", "skill") else [],
        "ingredients": ingredients if kind == "recipe" else [],
        "asides": asides,
        "timeline": steps if kind not in ("recipe", "skill") else [],
        "open_questions": open_questions,
        "source_model": "offline-deterministic-v1",
        "status": "draft",
        "note": "Check names and spoken quantities against the original voice.",
    }
