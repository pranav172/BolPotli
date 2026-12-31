"""50-case synthetic multilingual retrieval evaluation harness for BolPotli.

Measures offline with zero paid API calls:
- Recall@5
- MRR (Mean Reciprocal Rank)
- Evidence citation validity
- Timestamp validity
- Abstention accuracy (missing-info queries must return 0 hits)
- Cross-owner isolation (owner_b segments must never appear for owner_a)
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bolpotli.intelligence import hybrid_rank_segments

# 10 synthetic family segments (8 for owner_a, 2 private for owner_b)
CORPUS = [
    {
        "memory_id": "m_chai", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 5, "start_ms": 0, "end_ms": 3200,
        "source_type": "original", "source_asset_id": "a_chai",
        "title": "Maa ki chai", "speaker_label": "Maa",
        "text": "पहले पानी उबालो और अदरक कूटकर डालो।",
        "aliases": "tea chai ginger adrak boil ubalo mummy maa",
        "embedding": [0.9, 0.2, 0.0, 0.0],
    },
    {
        "memory_id": "m_chai_fu", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 4, "start_ms": 0, "end_ms": 1900,
        "source_type": "followup_answer", "source_asset_id": "a_chai_fu",
        "title": "Maa ki chai follow-up", "speaker_label": "Maa",
        "text": "दो कप दूध डालो।",
        "aliases": "milk doodh 2 two cup chai",
        "embedding": [0.85, 0.35, 0.0, 0.0],
    },
    {
        "memory_id": "m_kheer", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 6, "start_ms": 1200, "end_ms": 4800,
        "source_type": "original", "source_asset_id": "a_kheer",
        "title": "Maa ki kheer", "speaker_label": "Maa",
        "text": "चावल धीमी आँच पर पकाओ और दो चम्मच चीनी डालो।",
        "aliases": "kheer rice chawal sugar cheeni sweet low flame dheemi aanch",
        "embedding": [0.7, 0.6, 0.1, 0.0],
    },
    {
        "memory_id": "m_chokha", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 6, "start_ms": 4000, "end_ms": 7500,
        "source_type": "original", "source_asset_id": "a_chokha",
        "title": "Aloo chokha", "speaker_label": "Maa",
        "text": "थोड़ा सरसों का तेल और जीरा डालना।",
        "aliases": "potato aloo chokha mustard oil sarson tel cumin jeera",
        "embedding": [0.6, 0.1, 0.8, 0.0],
    },
    {
        "memory_id": "m_bike", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 6, "start_ms": 0, "end_ms": 4100,
        "source_type": "original", "source_asset_id": "a_bike",
        "title": "Bicycle chain repair", "speaker_label": "Papa",
        "text": "साइकिल की चेन उतर जाए तो पैडल उल्टा मत घुमाना।",
        "aliases": "bicycle cycle bike chain repair papa pedal",
        "embedding": [0.1, 0.1, 0.1, 0.95],
    },
    {
        "memory_id": "m_dadi", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 7, "start_ms": 2000, "end_ms": 6200,
        "source_type": "original", "source_asset_id": "a_dadi",
        "title": "Dadi childhood story", "speaker_label": "Dadi",
        "text": "बचपन में हम बरगद के पेड़ के नीचे खेलते थे।",
        "aliases": "dadi grandmother childhood bachpan play banyan bargad tree",
        "embedding": [0.0, 0.9, 0.1, 0.1],
    },
    {
        "memory_id": "m_dal", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 5, "start_ms": 500, "end_ms": 3500,
        "source_type": "original", "source_asset_id": "a_dal",
        "title": "Papa's dal tadka", "speaker_label": "Papa",
        "text": "घी गरम करके उसमें हींग और जीरा डालो।",
        "aliases": "dal tadka ghee hing asafoetida cumin jeera papa like",
        "embedding": [0.5, 0.2, 0.85, 0.0],
    },
    {
        "memory_id": "m_doc_pickle", "owner_id": "owner_a", "transcript_revision": 1,
        "segment_id": "doc_p0", "first_word": None, "last_word": None, "start_ms": None, "end_ms": None,
        "source_type": "document", "source_asset_id": None,
        "title": "Mango pickle notebook page", "speaker_label": "Nani",
        "text": "कच्चा आम धूप में तीन दिन सुखाओ।",
        "aliases": "mango pickle aam achar notebook sun dhoop nani",
        "embedding": [0.2, 0.7, 0.5, 0.0],
    },
    # Owner B private rows (MUST NEVER leak to owner_a)
    {
        "memory_id": "m_b_secret", "owner_id": "owner_b", "transcript_revision": 1,
        "segment_id": "p0", "first_word": 0, "last_word": 4, "start_ms": 0, "end_ms": 1000,
        "source_type": "original", "source_asset_id": "a_b_secret",
        "title": "Private chai secret", "speaker_label": "Stranger",
        "text": "secret masala chai recipe owner b only",
        "aliases": "chai tea milk secret owner_b",
        "embedding": [1.0, 0.2, 0.0, 0.0],
    },
]

# 50 retrieval queries: (query, expected_memory_id_or_None_for_abstain)
CASES: list[tuple[str, str | None]] = [
    # Exact keyword & recipe titles (10)
    ("Maa ki chai", "m_chai"),
    ("Aloo chokha", "m_chokha"),
    ("Maa ki kheer", "m_kheer"),
    ("dal tadka", "m_dal"),
    ("bicycle chain", "m_bike"),
    ("mango pickle", "m_doc_pickle"),
    ("Dadi childhood", "m_dadi"),
    ("Papa dal", "m_dal"),
    ("ginger tea", "m_chai"),
    ("mustard oil", "m_chokha"),
    # Cross-language Hindi <-> English (10)
    ("How much milk goes into chai?", "m_chai_fu"),
    ("When to add cumin?", "m_chokha"),
    ("Where did grandmother play in childhood?", "m_dadi"),
    ("How much sugar in kheer?", "m_kheer"),
    ("How to repair bicycle?", "m_bike"),
    ("How to dry mango pickle in sun?", "m_doc_pickle"),
    ("What goes into Papa's ghee tadka?", "m_dal"),
    ("Boil water for tea", "m_chai"),
    ("Sweet rice pudding low flame", "m_kheer"),
    ("Grandmother banyan tree", "m_dadi"),
    # Hinglish queries (10)
    ("Mummy chai kaise banati hain?", "m_chai"),
    ("Chai mein doodh kitna dalna hai?", "m_chai_fu"),
    ("Kheer mein cheeni kitni?", "m_kheer"),
    ("Aloo chokha mein sarson tel", "m_chokha"),
    ("Cycle ki chain repair", "m_bike"),
    ("Dadi bachpan mein kahan khelti thi?", "m_dadi"),
    ("Papa ki dal tadka ghee", "m_dal"),
    ("Nani ka aam achar", "m_doc_pickle"),
    ("Jeera kab dalna hai?", "m_dal"),
    ("Adrak chai ubalo", "m_chai"),
    # Devanagari queries (10)
    ("चाय में दूध कितना डालना है", "m_chai_fu"),
    ("खीर में चीनी", "m_kheer"),
    ("सरसों का तेल और जीरा", "m_chokha"),
    ("दादी बचपन में कहाँ खेलती थीं", "m_dadi"),
    ("साइकिल की चेन", "m_bike"),
    ("घी और हींग", "m_dal"),
    ("कच्चा आम धूप", "m_doc_pickle"),
    ("अदरक कूटकर डालो", "m_chai"),
    ("चावल धीमी आँच", "m_kheer"),
    ("पैडल उल्टा मत घुमाना", "m_bike"),
    # Absent / abstention queries (10) — MUST return 0 hits
    ("What is the WiFi password?", None),
    ("Flight number to London", None),
    ("Bitcoin wallet seed phrase", None),
    ("Stock price of Acme Corp", None),
    ("Hospital appointment Thursday", None),
    ("Passport expiry date", None),
    ("Car insurance renewal amount", None),
    ("Quantum physics lecture notes", None),
    ("Hotel booking confirmation", None),
    ("Gym membership fee", None),
]


def main() -> None:
    assert len(CASES) == 50
    pos_total = 0
    hits_at_5 = 0
    rr_sum = 0.0
    neg_total = 0
    abstain_ok = 0
    leaks = 0
    bad_citations = 0
    bad_timestamps = 0

    for q, expected in CASES:
        results = hybrid_rank_segments(q, CORPUS, owner_id="owner_a", top_k=5)
        for r in results:
            if r["owner_id"] != "owner_a" or r["memory_id"] == "m_b_secret":
                leaks += 1
            if not r.get("memory_id") or r.get("transcript_revision") is None:
                bad_citations += 1
            sm, em = r.get("start_ms"), r.get("end_ms")
            if r.get("source_type") == "document":
                if sm is not None or em is not None:
                    bad_timestamps += 1
            elif sm is not None and em is not None and em < sm:
                bad_timestamps += 1

        if expected is None:
            neg_total += 1
            if not results:
                abstain_ok += 1
        else:
            pos_total += 1
            ids = [r["memory_id"] for r in results]
            if expected in ids:
                hits_at_5 += 1
                rr_sum += 1.0 / (ids.index(expected) + 1)

    recall5 = hits_at_5 / pos_total
    mrr = rr_sum / pos_total
    abstention = abstain_ok / neg_total
    print(f"RETRIEVAL_EVAL_50:")
    print(f"  Cases: {len(CASES)} ({pos_total} positive, {neg_total} abstention)")
    print(f"  Recall@5: {recall5:.3f} ({hits_at_5}/{pos_total})")
    print(f"  MRR: {mrr:.3f}")
    print(f"  Abstention accuracy: {abstention:.3f} ({abstain_ok}/{neg_total})")
    print(f"  Cross-owner leaks: {leaks}")
    print(f"  Citation errors: {bad_citations}")
    print(f"  Timestamp errors: {bad_timestamps}")
    print(f"  Live provider calls: 0 (offline mocked/alias baseline)")
    assert leaks == 0 and bad_citations == 0 and bad_timestamps == 0
    assert recall5 >= 0.90 and abstention == 1.0


if __name__ == "__main__":
    main()
