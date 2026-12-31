"""Unseen holdout retrieval evaluation harness (never used to tune retrieval logic).

Covers paraphrases, unseen vocabulary, mixed scripts, ambiguous/contradictory queries,
and unsupported questions. Zero paid API calls.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bolpotli.intelligence import PrismDecisionClient, hybrid_rank_segments

HOLDOUT_CORPUS = [
    {
        "memory_id": "h_khichdi", "owner_id": "u1", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 6, "start_ms": 0, "end_ms": 3800,
        "source_type": "original", "source_asset_id": "a_khichdi",
        "title": "Monsoon khichdi", "speaker_label": "Mausi",
        "text": "मूंग दाल और चावल को बराबर मिलाकर तीन सीटी लगाओ।",
        "aliases": "khichdi moong dal rice whistle pressure cooker monsoon",
        "embedding": [0.8, 0.2, 0.0, 0.0],
    },
    {
        "memory_id": "h_pickle_doc", "owner_id": "u1", "transcript_revision": 1,
        "segment_id": "doc_1", "first_word": None, "last_word": None, "start_ms": None, "end_ms": None,
        "source_type": "document", "source_asset_id": None,
        "title": "Grandma's lemon preserve", "speaker_label": "Dadi",
        "text": "नींबू को काँच के मर्तबान में सात दिन धूप में रखो।",
        "aliases": "lemon nimbu glass jar martaban sunlight seven days",
        "embedding": [0.1, 0.8, 0.3, 0.0],
    },
    {
        "memory_id": "h_conflict_a", "owner_id": "u1", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 4, "start_ms": 0, "end_ms": 2000,
        "source_type": "original", "source_asset_id": "a_ca",
        "title": "Halwa note", "speaker_label": "Maa",
        "text": "Use 2 cups of ghee.",
        "aliases": "halwa ghee",
        "embedding": [0.3, 0.3, 0.8, 0.0],
    },
    {
        "memory_id": "h_conflict_b", "owner_id": "u1", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 4, "start_ms": 0, "end_ms": 1500,
        "source_type": "followup_answer", "source_asset_id": "a_cb",
        "title": "Halwa note", "speaker_label": "Maa",
        "text": "Use 1 cup of ghee.",
        "aliases": "halwa ghee",
        "embedding": [0.3, 0.3, 0.82, 0.0],
    },
    {
        "memory_id": "h_u2_priv", "owner_id": "u2", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 4, "start_ms": 0, "end_ms": 1000,
        "source_type": "original", "source_asset_id": "a_u2",
        "title": "Private note", "speaker_label": "Other",
        "text": "khichdi lemon halwa secret u2",
        "aliases": "khichdi lemon halwa",
        "embedding": [1.0, 1.0, 1.0, 0.0],
    },
]

HOLDOUT_CASES = [
    ("How many whistles for monsoon khichdi?", "h_khichdi"),
    ("मूंग दाल तीन सीटी", "h_khichdi"),
    ("glass jar sunlight lemon preserve", "h_pickle_doc"),
    ("काँच के मर्तबान में सात दिन", "h_pickle_doc"),
    ("halwa ghee quantity", "h_conflict_a"),
    ("tax return filing deadline", None),
    ("mortgage interest rate 2027", None),
    ("dentist clinic phone number", None),
]


def main() -> None:
    hits = 0
    pos = 0
    abstain_ok = 0
    neg = 0
    leaks = 0
    for q, exp in HOLDOUT_CASES:
        res = hybrid_rank_segments(q, HOLDOUT_CORPUS, owner_id="u1", top_k=5)
        for r in res:
            if r["owner_id"] != "u1":
                leaks += 1
        if exp is None:
            neg += 1
            if not res:
                abstain_ok += 1
        else:
            pos += 1
            if any(r["memory_id"] == exp for r in res):
                hits += 1
    # Verify Prism deterministic contradiction detection on halwa conflicting sources
    prism = PrismDecisionClient.deterministic_fallback({
        "question": "How much ghee in halwa?",
        "sources": [{"text": "Use 2 cups of ghee."}, {"text": "Use 1 cup of ghee."}],
    })
    assert prism["decisions"]["evidence_sufficiency"]["choice"] == "contradictory"
    assert leaks == 0 and hits == pos and abstain_ok == neg
    print(f"HOLDOUT_EVAL: PASS (positive={hits}/{pos}, abstention={abstain_ok}/{neg}, leaks={leaks}, contradiction_detected=True)")


if __name__ == "__main__":
    main()
