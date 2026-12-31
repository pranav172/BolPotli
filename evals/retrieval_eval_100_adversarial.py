"""100-case adversarial retrieval & evidence-eligibility evaluation for BolPotli Ask.

Covers the exact production failure ("When should I add cumin?" returning a sugar
follow-up from a coffee recipe), wrong-ingredient/same-recipe, timing-vs-quantity,
multilingual/Hinglish paraphrases, duplicate evidence, stale context override,
conflicting quantities, negations, and completely unrelated questions.

Zero paid API calls. Uses an isolated temporary SQLite database.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bolpotli.db import Database
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


def build_corpus(svc: BolPotliService, owner: str = "u1") -> dict[str, str]:
    ids: dict[str, str] = {}
    m_coffee = svc.create_memory(
        title="Morning Coffee",
        speaker_label="Myself",
        kind="recipe",
        language="hi-IN",
        transcript_text="पहले पानी गर्म करो और कॉफी डालो।",
        owner_id=owner,
    )
    ids["coffee"] = m_coffee["id"]
    # Linked follow-up answer memory (reproduces exact duplicate bug)
    m_coffee_ans = svc.create_memory(
        title="Sugar answer",
        speaker_label="Myself",
        kind="plain",
        language="hi-IN",
        transcript_text="2 चम्मच चीनी डालनी है।",
        owner_id=owner,
    )
    ids["coffee_ans"] = m_coffee_ans["id"]
    with svc.db.session(owner_id=owner):
        svc.db.execute(
            """INSERT INTO followups(id, memory_id, field_name, question_text, status, answer_text, answer_memory_id, created_at, updated_at)
               VALUES('fu_coffee_sugar', ?, 'sugar', 'How much sugar should I add?', 'answered', '2 चम्मच चीनी डालनी है।', ?, 1000, 1000)""",
            (m_coffee["id"], m_coffee_ans["id"]),
            owner_id=owner,
        )

    m_chai = svc.create_memory(
        title="Maa ki Chai",
        speaker_label="Maa",
        kind="recipe",
        language="hi-IN",
        transcript_text="पहले पानी और 1 टुकड़ा अदरक उबालें। फिर 2 कप दूध डालकर 5 मिनट धीमी आंच पर पकाएं।",
        owner_id=owner,
    )
    ids["chai"] = m_chai["id"]

    m_chai_papa = svc.create_memory(
        title="Papa ki Chai",
        speaker_label="Papa",
        kind="recipe",
        language="en-IN",
        transcript_text="Add 1 cup of milk for tea. Actually, add 3 cups of milk.",
        owner_id=owner,
    )
    ids["chai_papa"] = m_chai_papa["id"]

    m_aloo = svc.create_memory(
        title="Aloo Chokha",
        speaker_label="Dadi",
        kind="recipe",
        language="hi-IN",
        transcript_text="पहले आलू उबालो। फिर थोड़ा सरसों का तेल डालो। अंत में हरी मिर्च और नमक मिलाओ।",
        owner_id=owner,
    )
    ids["aloo"] = m_aloo["id"]

    m_dal = svc.create_memory(
        title="Tadka Dal",
        speaker_label="Maa",
        kind="recipe",
        language="hi-IN",
        transcript_text="जब तेल गर्म हो जाए तब 1 चम्मच जीरा डालना।",
        owner_id=owner,
    )
    ids["dal"] = m_dal["id"]

    m_kheer = svc.create_memory(
        title="Festival Kheer",
        speaker_label="Nani",
        kind="recipe",
        language="en-IN",
        transcript_text="Simmer 4 cups of milk with rice and add cardamom at the end.",
        owner_id=owner,
    )
    ids["kheer"] = m_kheer["id"]

    m_doc = svc.create_memory(
        title="Nani Halwa Page",
        speaker_label="Nani Notebook",
        kind="document",
        language="hi-IN",
        transcript_text="2 चम्मच घी और 1 कप आटा। नमक बिल्कुल मत डालना।",
        owner_id=owner,
    )
    ids["doc"] = m_doc["id"]

    # Private memory belonging to another user (must NEVER leak)
    svc.create_memory(
        title="Bob Secret Recipe",
        speaker_label="Bob",
        kind="recipe",
        language="en-IN",
        transcript_text="Add 7 spoons of honey to lemon tea.",
        owner_id="u2_other",
    )
    return ids


def generate_cases(ids: dict[str, str]) -> list[tuple[str, str, str, str | None, dict | None]]:
    """Returns list of (category, query, expected_status, expected_mem_id_or_None, optional_ctx)."""
    cases: list[tuple[str, str, str, str | None, dict | None]] = [
        # 1. Exact production failure (cumin without cumin -> absent, NOT sugar!)
        ("prod_cumin_no_dal", "When should I add garlic?", "absent", None, None),
        ("timing_cumin_dal", "When should I add cumin?", "supported", ids["dal"], None),
        ("timing_cumin_hinglish", "jeera kab dalna hai?", "supported", ids["dal"], None),
        ("timing_cumin_hindi", "जीरा कब डालना है?", "supported", ids["dal"], None),
        ("qty_cumin_dal", "How much cumin?", "supported", ids["dal"], None),
        # 2. Wrong ingredient, same recipe
        ("wrong_ing_coffee_turmeric", "How much turmeric in coffee?", "absent", None, None),
        ("wrong_ing_coffee_salt", "When to add salt to coffee?", "absent", None, None),
        ("wrong_ing_chai_garlic", "How much garlic in chai?", "absent", None, None),
        ("wrong_ing_aloo_sugar", "How much sugar in aloo chokha?", "absent", None, None),
        ("wrong_ing_kheer_chilli", "When to add chilli in kheer?", "absent", None, None),
        # 3. Correct ingredient, WRONG question intent (timing vs quantity)
        ("wrong_intent_timing_for_sugar", "When should I add sugar?", "absent", None, None),
        ("wrong_intent_timing_for_ghee", "When should I add ghee?", "absent", None, None),
        ("wrong_intent_timing_for_flour", "When should I add flour?", "absent", None, None),
        ("wrong_intent_timing_for_salt_doc", "When should I add salt in halwa?", "absent", None, None),
        ("wrong_intent_qty_for_chilli", "How much chilli in aloo chokha?", "absent", None, None),
        ("wrong_intent_qty_for_potato", "How many potatoes in aloo chokha?", "absent", None, None),
        ("wrong_intent_qty_for_cardamom", "How much cardamom in kheer?", "absent", None, None),
        ("wrong_intent_qty_for_water_coffee", "How much water in coffee?", "absent", None, None),
        # 4. Valid timing & quantity hits across EN / HI / Hinglish
        ("valid_sugar_qty", "How much sugar?", "supported", ids["coffee"], None),
        ("valid_sugar_qty_coffee", "How much sugar in coffee?", "supported", ids["coffee"], None),
        ("valid_sugar_hindi", "चीनी कितनी डालनी है?", "supported", ids["coffee"], None),
        ("valid_ginger_chai", "When to add ginger in chai?", "supported", ids["chai"], None),
        ("valid_ginger_hindi", "अदरक कब डालें?", "supported", ids["chai"], None),
        ("valid_ginger_qty", "How much ginger?", "supported", ids["chai"], None),
        ("valid_milk_chai", "How much milk in chai?", "contradictory", ids["chai"], None),
        ("valid_milk_kheer", "How much milk in kheer?", "supported", ids["kheer"], None),
        ("valid_ghee_doc", "How much ghee in halwa?", "supported", ids["doc"], None),
        ("valid_flour_doc", "How much flour in halwa?", "supported", ids["doc"], None),
        ("valid_chilli_timing", "When to add chilli in aloo?", "supported", ids["aloo"], None),
        ("valid_mustard_oil", "When to add mustard oil in aloo?", "supported", ids["aloo"], None),
        # 5. Cross-owner privacy leaks (MUST all be absent!)
        ("leak_honey", "How much honey?", "absent", None, None),
        ("leak_lemon", "When to add lemon?", "absent", None, None),
        ("leak_bob", "Bob Secret Recipe", "absent", None, None),
        ("leak_ctx_override", "And honey?", "absent", None, {"last_memory_id": "fake", "last_title": "Bob Secret Recipe"}),
        # 6. Stale conversational context override (explicit new ingredient overrides old context!)
        ("stale_ctx_sugar_to_garlic", "When should I add garlic?", "absent", None, {"last_memory_id": ids["coffee"], "last_title": "Morning Coffee"}),
        ("stale_ctx_coffee_to_cumin", "When should I add cumin?", "supported", ids["dal"], {"last_memory_id": ids["coffee"], "last_title": "Morning Coffee"}),
        ("stale_ctx_chai_to_ghee", "How much ghee?", "supported", ids["doc"], {"last_memory_id": ids["chai"], "last_title": "Maa ki Chai"}),
        # 7. Completely unrelated questions (abstention)
        ("unrelated_weather", "What is the weather tomorrow?", "absent", None, None),
        ("unrelated_oven", "What oven temperature for pizza?", "absent", None, None),
        ("unrelated_flight", "When does my flight leave?", "absent", None, None),
    ]

    # Expand with adversarial variations to reach 100+ cases
    missing_ingredients = [
        "coriander", "onion", "tomato", "butter", "lemon", "honey", "garlic", "turmeric",
        "धनिया", "प्याज", "टमाटर", "मक्खन", "नींबू", "शहद", "लहसुन", "हल्दी",
        "pyaaz", "tamatar", "lahsun", "haldi", "nimbu", "shahad",
    ]
    for ing in missing_ingredients:
        cases.append((f"absent_timing_{ing}", f"When should I add {ing}?", "absent", None, None))
        cases.append((f"absent_qty_{ing}", f"How much {ing} should I use?", "absent", None, None))

    # Add timing vs quantity + paraphrases for real ingredients
    extra_valid = [
        ("para_cumin_1", "When do I put cumin in tadka?", "supported", ids["dal"], None),
        ("para_cumin_2", "जीरा कब डालना चाहिए?", "supported", ids["dal"], None),
        ("para_cumin_3", "jeera kab dalna hai dal mein?", "supported", ids["dal"], None),
        ("para_sugar_1", "cheeni kitni dalni hai coffee mein?", "supported", ids["coffee"], None),
        ("para_sugar_2", "How much sugar for morning coffee?", "supported", ids["coffee"], None),
        ("para_ginger_1", "adrak kab dalna hai chai mein?", "supported", ids["chai"], None),
        ("para_ginger_2", "How much ginger goes into chai?", "supported", ids["chai"], None),
        ("para_chilli_1", "mirch kab dalni hai aloo mein?", "supported", ids["aloo"], None),
        ("para_chilli_2", "When does chilli go in aloo chokha?", "supported", ids["aloo"], None),
        ("para_ghee_1", "ghī kitna dalna hai halwa mein?", "supported", ids["doc"], None),
        ("para_ghee_2", "घी कितना डालना है?", "supported", ids["doc"], None),
        ("para_milk_kheer", "दूध कितना डालना है kheer mein?", "supported", ids["kheer"], None),
        ("para_oil_aloo", "सरसों का तेल कब डालें?", "supported", ids["aloo"], None),
        ("para_cardamom_kheer", "When to add cardamom in kheer?", "supported", ids["kheer"], None),
        ("para_potato_aloo", "When do we boil potato in aloo chokha?", "supported", ids["aloo"], None),
        ("para_water_coffee", "When to heat water in coffee?", "supported", ids["coffee"], None),
        ("para_coffee_steps", "How to make morning coffee?", "supported", ids["coffee"], None),
        ("para_salt_doc", "नमक डालना है क्या?", "supported", ids["doc"], None),
    ]
    cases.extend(extra_valid)
    return cases


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(str(Path(td) / "adv.db"))
        svc = BolPotliService(db=db, blobs=LocalBlobStore(str(Path(td) / "m")))
        ids = build_corpus(svc)
        cases = generate_cases(ids)

        total = len(cases)
        passed = 0
        failures = []
        unsupported_accepted = 0
        abs_expected = 0
        abs_correct = 0
        pos_expected = 0
        pos_recall5 = 0
        pos_prec1 = 0
        dup_count = 0
        leaks = 0

        for name, query, exp_status, exp_mem_id, ctx in cases:
            res = svc.intelligent_ask(query, owner_id="u1", conversation_context=ctx)
            act_status = res["status"]
            matches = res.get("matches") or []
            # Check for duplicate answer_memory_id / (memory_id, segment_id)
            keys = [(m.get("memory_id"), m.get("segment_id"), m.get("answer_memory_id")) for m in matches]
            if len(keys) != len(set(keys)):
                dup_count += 1
            # Check cross-owner leak
            if any(m.get("owner_id") != "u1" for m in matches):
                leaks += 1

            if exp_status == "absent":
                abs_expected += 1
                if act_status == "absent":
                    abs_correct += 1
                    passed += 1
                else:
                    unsupported_accepted += 1
                    failures.append((name, query, exp_status, act_status, res.get("answer")))
            else:
                pos_expected += 1
                mids = [m.get("memory_id") for m in matches]
                r5 = exp_mem_id in mids[:5] if exp_mem_id else bool(mids)
                p1 = bool(mids) and (exp_mem_id is None or mids[0] == exp_mem_id)
                if r5:
                    pos_recall5 += 1
                if p1:
                    pos_prec1 += 1
                if act_status == exp_status and r5:
                    passed += 1
                else:
                    failures.append((name, query, exp_status, act_status, f"mids={mids[:3]} exp={exp_mem_id}"))

        db._conn.close()

        # Exact production bug check: cumin absent when NO cumin memory exists
        with tempfile.TemporaryDirectory() as td2:
            db2 = Database(str(Path(td2) / "prod_bug.db"))
            svc2 = BolPotliService(db=db2, blobs=LocalBlobStore(str(Path(td2) / "m")))
            mc = svc2.create_memory(
                title="Morning Coffee",
                speaker_label="Myself",
                kind="recipe",
                language="hi-IN",
                transcript_text="कॉफी बनाओ।",
                owner_id="u1",
            )
            ma = svc2.create_memory(
                title="Sugar follow-up",
                speaker_label="Myself",
                kind="plain",
                language="hi-IN",
                transcript_text="2 चम्मच चीनी डालनी है।",
                owner_id="u1",
            )
            with db2.session(owner_id="u1"):
                db2.execute(
                    """INSERT INTO followups(id, memory_id, field_name, question_text, status, answer_text, answer_memory_id, created_at, updated_at)
                       VALUES('fu_1', ?, 'sugar', 'How much sugar should I add?', 'answered', '2 चम्मच चीनी डालनी है।', ?, 1000, 1000)""",
                    (mc["id"], ma["id"]),
                    owner_id="u1",
                )
            prod_res = svc2.intelligent_ask("When should I add cumin?", owner_id="u1")
            sugar_res = svc2.intelligent_ask("How much sugar?", owner_id="u1")
            assert prod_res["status"] == "absent", f"PROD BUG STILL PRESENT: {prod_res}"
            assert "cumin" in prod_res["answer"].lower()
            assert sugar_res["status"] == "supported"
            assert len(sugar_res["matches"]) == 1, f"DUPLICATE SUGAR MATCH: {sugar_res['matches']}"
            assert sugar_res["answer"].startswith("You mentioned:"), f"AWKWARD SPEAKER LABEL: {sugar_res['answer']}"
            db2._conn.close()

        print(f"ADVERSARIAL_EVAL_100: {passed}/{total} passed")
        print(f"  Positive cases:     {pos_expected} | Recall@5: {pos_recall5}/{pos_expected} ({pos_recall5/max(1,pos_expected):.3f}) | Precision@1: {pos_prec1}/{pos_expected} ({pos_prec1/max(1,pos_expected):.3f})")
        print(f"  Abstention cases:   {abs_expected} | Accuracy: {abs_correct}/{abs_expected} ({abs_correct/max(1,abs_expected):.3f})")
        print(f"  Unsupported rate:   {unsupported_accepted}/{abs_expected} ({unsupported_accepted/max(1,abs_expected):.3f})")
        print(f"  Duplicate results:  {dup_count}")
        print(f"  Cross-owner leaks:  {leaks}")
        print(f"  Exact cumin/sugar regression: PASS (absent + zero duplicates + 'You mentioned')")
        if failures:
            print("FAILURES:")
            for f in failures[:15]:
                print(" ", f)
            sys.exit(1)


if __name__ == "__main__":
    main()
