"""Fictional, clearly-labelled sample memories so anyone can explore BolPotli safely."""
from __future__ import annotations

from .evidence import build_phrases, ingest_words


def sample_records() -> list[dict]:
    """Return fictional demo memories (zero real family data, zero API credits consumed)."""
    chokha_words_raw = [
        {"text": "हमारे", "start": 0.2, "end": 0.6},
        {"text": "यहाँ", "start": 0.6, "end": 0.9},
        {"text": "आलू", "start": 0.9, "end": 1.3},
        {"text": "का", "start": 1.3, "end": 1.5},
        {"text": "चोखा", "start": 1.5, "end": 1.9},
        {"text": "ऐसे", "start": 1.9, "end": 2.2},
        {"text": "बनता", "start": 2.2, "end": 2.6},
        {"text": "है।", "start": 2.6, "end": 2.9},
        {"text": "पहले", "start": 3.8, "end": 4.2},
        {"text": "आलू", "start": 4.2, "end": 4.6},
        {"text": "उबालकर", "start": 4.6, "end": 5.2},
        {"text": "मैश", "start": 5.2, "end": 5.6},
        {"text": "कर", "start": 5.6, "end": 5.8},
        {"text": "लो।", "start": 5.8, "end": 6.1},
        {"text": "फिर", "start": 7.0, "end": 7.3},
        {"text": "थोड़ा", "start": 7.3, "end": 7.8},
        {"text": "सरसों", "start": 7.8, "end": 8.3},
        {"text": "का", "start": 8.3, "end": 8.5},
        {"text": "तेल", "start": 8.5, "end": 8.9},
        {"text": "डालना।", "start": 8.9, "end": 9.4},
        {"text": "हरी", "start": 10.3, "end": 10.6},
        {"text": "मिर्च", "start": 10.6, "end": 11.1},
        {"text": "आखिर", "start": 11.1, "end": 11.5},
        {"text": "में", "start": 11.5, "end": 11.7},
        {"text": "डालना।", "start": 11.7, "end": 12.2},
        {"text": "पापा", "start": 13.1, "end": 13.5},
        {"text": "को", "start": 13.5, "end": 13.7},
        {"text": "ऐसे", "start": 13.7, "end": 14.0},
        {"text": "ही", "start": 14.0, "end": 14.2},
        {"text": "पसंद", "start": 14.2, "end": 14.6},
        {"text": "है।", "start": 14.6, "end": 14.9},
    ]
    chokha_words = ingest_words(chokha_words_raw)
    chokha_phrases = build_phrases(chokha_words)
    chokha_text = " ".join(w["text"] for w in chokha_words)

    story_words_raw = [
        {"text": "पहली", "start": 0.3, "end": 0.7},
        {"text": "बार", "start": 0.7, "end": 1.0},
        {"text": "पटना", "start": 1.0, "end": 1.4},
        {"text": "की", "start": 1.4, "end": 1.6},
        {"text": "ट्रेन", "start": 1.6, "end": 2.0},
        {"text": "शायद", "start": 2.0, "end": 2.4},
        {"text": "1985", "start": 2.4, "end": 3.0},
        {"text": "के", "start": 3.0, "end": 3.2},
        {"text": "आसपास", "start": 3.2, "end": 3.7},
        {"text": "पकड़ी", "start": 3.7, "end": 4.2},
        {"text": "थी।", "start": 4.2, "end": 4.5},
        {"text": "खिड़की", "start": 5.4, "end": 5.9},
        {"text": "के", "start": 5.9, "end": 6.1},
        {"text": "बाहर", "start": 6.1, "end": 6.5},
        {"text": "हल्की", "start": 6.5, "end": 7.0},
        {"text": "बारिश", "start": 7.0, "end": 7.5},
        {"text": "हो", "start": 7.5, "end": 7.7},
        {"text": "रही", "start": 7.7, "end": 8.0},
        {"text": "थी।", "start": 8.0, "end": 8.3},
    ]
    story_words = ingest_words(story_words_raw)
    story_phrases = build_phrases(story_words)
    story_text = " ".join(w["text"] for w in story_words)

    return [
        {
            "id": "sample_aloo_chokha",
            "title": "Sample · Aloo chokha (fictional)",
            "speaker_label": "Demo speaker (Maa example)",
            "kind": "recipe",
            "language": "hi-IN",
            "is_sample": True,
            "date_precision": "undated",
            "approx_date": None,
            "notes": "Saved fictional example from the BolPotli spec. No real family recording is stored here.",
            "transcript": chokha_text,
            "words": chokha_words,
            "phrases": chokha_phrases,
            "duration_ms": 15200,
        },
        {
            "id": "sample_patna_train",
            "title": "Sample · First train journey (fictional)",
            "speaker_label": "Demo speaker (Story example)",
            "kind": "story",
            "language": "hi-IN",
            "is_sample": True,
            "date_precision": "year_approx",
            "approx_date": "1985 (approx.)",
            "notes": "Saved fictional story showing how non-recipe memories use the exact same timeline without ingredient fields.",
            "transcript": story_text,
            "words": story_words,
            "phrases": story_phrases,
            "duration_ms": 8600,
        },
    ]
