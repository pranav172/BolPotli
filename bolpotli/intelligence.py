"""Modular Sarvam AI advanced intelligence adapters for BolPotli.

All adapters follow verified official docs.sarvam.ai REST contracts:
- Token Factory Embeddings: POST https://api.sarvam.ai/v2/embeddings (model: embeddinggemma-2)
- Sarvam Prism Decisions:   POST https://api.sarvam.ai/v2/systemone (model: sarvam-prism)
- Document AI (async job):  POST https://api.sarvam.ai/doc-ai/v1/job/parse
- Sarvam Dictate:           POST https://api.sarvam.ai/v2/dictate (multipart/form-data)

Design principles:
- Explicit opt-in consent required before any external network request.
- Zero automatic retries on paid calls.
- Deterministic local fallbacks when disabled, unconfigured, or unreachable.
- Never log API keys, raw transcripts, or private document contents.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from typing import Any

from .config import ALLOWED_MIME, get_api_key
from .perf import get_tracker
from .sarvam import ProviderError, _friendly_http_error

ALLOWED_DOC_MIME = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
}
MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MiB


def feature_enabled(env_name: str) -> bool:
    return os.environ.get(env_name, "").strip().lower() in ("1", "true", "yes")


def make_embedding_cache_key(
    owner_id: str,
    text: str,
    *,
    model: str = "embeddinggemma-2",
    model_version: str = "v1",
    transcript_revision: int = 1,
) -> str:
    content_hash = hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()[:24]
    raw = f"{owner_id}|{content_hash}|{model}|{model_version}|rev{transcript_revision}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity for unit-normalized or general vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def estimate_embedding_inr(token_count: int) -> float:
    """Conservative local estimate for embedding calls (not official billing)."""
    return round(max(0.005, (max(1, token_count) / 1000.0) * 0.02), 4)


def estimate_prism_inr(token_count: int) -> float:
    """Conservative local estimate for Prism System-1 calls (output_tokens=0)."""
    return round(max(0.01, (max(1, token_count) / 1000.0) * 0.05), 4)


# ---------------------------------------------------------------------------
# Phase 1: Token Factory Embeddings (embeddinggemma-2)
# ---------------------------------------------------------------------------
class TokenFactoryEmbeddingsClient:
    MODEL = "embeddinggemma-2"
    ENDPOINT = "https://api.sarvam.ai/v2/embeddings"

    def __init__(self, api_key: str = "", timeout: int = 20):
        self.api_key = get_api_key(api_key)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def format_document(text: str) -> str:
        return f"title: none | text: {(text or '').strip()}"

    @staticmethod
    def format_query(query: str) -> str:
        return f"task: search result | query: {(query or '').strip()}"

    def embed(self, inputs: list[str], *, consent_granted: bool = False) -> dict[str, Any]:
        if not consent_granted:
            raise ProviderError(403, "Explicit consent required before sending text for embeddings.", False, code="consent_required")
        if not inputs:
            return {"model": self.MODEL, "embeddings": [], "prompt_tokens": 0, "latency_ms": 0}
        if not self.api_key:
            raise ProviderError(503, "Sarvam API key is not configured.", False, code="missing_key")
        payload = {
            "model": self.MODEL,
            "input": inputs,
            "encoding_format": "float",
        }
        req = urllib.request.Request(
            self.ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "api-subscription-key": self.api_key},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            msg, retryable = _friendly_http_error(e.code)
            raise ProviderError(e.code, f"Token Factory HTTP {e.code}. {msg}", retryable, code="embeddings_http_error") from e
        except Exception as e:
            raise ProviderError(502, "Embedding service unavailable.", True, code="embeddings_unavailable") from e
        latency_ms = int((time.monotonic() - t0) * 1000)
        tr = get_tracker()
        if tr is not None:
            tr.provider_ms += latency_ms
        raw_items = sorted(data.get("data") or [], key=lambda x: int(x.get("index", 0)))
        embeddings = [item.get("embedding") or [] for item in raw_items]
        usage = data.get("usage") or {}
        return {
            "model": data.get("model") or self.MODEL,
            "embeddings": embeddings,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
            "latency_ms": latency_ms,
        }


_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "in", "on", "at", "to", "of",
    "for", "and", "or", "what", "when", "where", "how", "who", "did", "does",
    "do", "my", "me", "into", "about", "with", "from", "this", "that", "it",
    "should", "would", "could", "can", "will", "shall", "please", "tell",
    "say", "said", "add", "put", "use", "make", "give", "need", "want", "much",
    "many", "more", "some", "any", "there", "here", "then", "also", "just",
    "goes", "go", "going", "got", "been", "being", "have", "has", "had",
    "daalo", "dalo", "dalna", "daalna", "dalni", "daalni", "dalne", "daalne",
    "batao", "karna", "karni", "karo", "kaha", "bola", "boli", "mein", "ne",
    "kitna", "kitni", "kitne", "kab", "kaise", "kahan", "kaun", "kya",
    "की", "के", "का", "को", "में", "से", "है", "हैं", "था", "थी", "थे", "पर",
    "कब", "कितना", "कितनी", "कितने", "कैसे", "कहाँ", "कौन", "क्या", "ने",
    "और", "डालना", "डालनी", "डालने", "डालो", "बताओ", "कहा", "बोला",
}


def hybrid_rank_segments(
    query: str,
    segments: list[dict[str, Any]],
    *,
    owner_id: str,
    query_embedding: list[float] | None = None,
    keyword_weight: float = 0.45,
    semantic_weight: float = 0.55,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Owner-filtered hybrid ranker combining keyword overlap and embedding cosine similarity.

    Strictly enforces owner_id filtering before scoring to prevent cross-owner leakage.
    """
    q_tokens = {
        t for t in (query or "").lower().replace("?", " ").replace("।", " ").replace("'", " ").split()
        if len(t) >= 2 and t not in _STOPWORDS
    }
    scored: list[dict[str, Any]] = []
    for seg in segments:
        if str(seg.get("owner_id") or "") != str(owner_id):
            continue
        text = str(seg.get("text") or "")
        hay = " ".join([text, str(seg.get("title") or ""), str(seg.get("speaker_label") or ""), str(seg.get("aliases") or "")]).lower()
        kw_hits = sum(1 for tok in q_tokens if tok in hay)
        kw_score = (kw_hits / len(q_tokens)) if q_tokens else 0.0
        emb = seg.get("embedding")
        if query_embedding and isinstance(emb, list) and emb:
            sem_score = max(0.0, cosine_similarity(query_embedding, emb))
            combined = (keyword_weight * kw_score) + (semantic_weight * sem_score)
        else:
            sem_score = 0.0
            combined = kw_score
        if combined <= 0.0:
            continue
        entry = {
            "memory_id": seg.get("memory_id"),
            "owner_id": seg.get("owner_id"),
            "transcript_revision": seg.get("transcript_revision"),
            "segment_id": seg.get("segment_id"),
            "first_word": seg.get("first_word"),
            "last_word": seg.get("last_word"),
            "start_ms": seg.get("start_ms"),
            "end_ms": seg.get("end_ms"),
            "source_type": seg.get("source_type") or "original",
            "source_asset_id": seg.get("source_asset_id"),
            "title": seg.get("title"),
            "speaker_label": seg.get("speaker_label"),
            "text": text,
            "score": round(combined, 4),
            "keyword_score": round(kw_score, 4),
            "semantic_score": round(sem_score, 4),
        }
        scored.append(entry)
    scored.sort(key=lambda x: (-x["score"], -len(str(x.get("text") or "")), str(x.get("title") or "").lower(), str(x.get("memory_id") or "")))
    return scored[:max(1, top_k)]


# ---------------------------------------------------------------------------
# Phase 2: Sarvam Prism Decision Engine (/v2/systemone)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Query-aware contradiction & ambiguity detection (zero paid calls)
# ---------------------------------------------------------------------------
_ENTITY_GROUPS: dict[str, tuple[str, ...]] = {
    "milk": ("milk", "doodh", "dudh", "दूध"),
    "sugar": ("sugar", "cheeni", "chini", "shakkar", "चीनी", "शक्कर"),
    "water": ("water", "paani", "pani", "पानी"),
    "ginger": ("ginger", "adrak", "अदरक"),
    "tea": ("tea", "chai", "चाय"),
    "cumin": ("cumin", "jeera", "jira", "जीरा"),
    "mustard_oil": ("mustard oil", "sarson ka tel", "sarson", "सरसों का तेल", "सरसों"),
    "oil": ("oil", "tel", "तेल"),
    "salt": ("salt", "namak", "नमक"),
    "potato": ("potato", "potatoes", "aloo", "alu", "आलू"),
    "chilli": ("chilli", "chillies", "chili", "mirch", "मिर्च"),
    "ghee": ("ghee", "ghī", "घी"),
    "rice": ("rice", "chawal", "चावल"),
    "flour": ("flour", "atta", "maida", "आटा", "मैदा"),
    "turmeric": ("turmeric", "haldi", "हल्दी"),
    "cardamom": ("cardamom", "elaichi", "इलायची"),
    "coriander": ("coriander", "dhania", "धनिया"),
    "onion": ("onion", "pyaaz", "pyaz", "प्याज"),
    "garlic": ("garlic", "lahsun", "लहसुन"),
    "tomato": ("tomato", "tamatar", "टमाटर"),
    "butter": ("butter", "makkhan", "मक्खन"),
    "lemon": ("lemon", "nimbu", "नींबू"),
    "honey": ("honey", "shahad", "शहद"),
    "coffee": ("coffee", "कॉफी", "कॉफ़ी"),
}

_RECIPE_NAMES: tuple[str, ...] = (
    "chai", "tea", "coffee", "kheer", "halwa", "lassi", "aloo", "chokha",
    "dal", "sabji", "sabzi", "khichdi", "roti", "paratha", "pulao", "biryani",
    "upma", "poha", "maggi", "pasta", "cake", "pizza",
)

_TIMING_CUES: tuple[str, ...] = (
    "before", "after", "when", "first", "then", "next", "last", "finally",
    "end", "start", "begin", "boil", "boiling", "simmer", "hot", "warm",
    "minute", "minutes", "min", "mins", "second", "seconds", "hour", "hours",
    "until", "while", "once", "pehle", "pahle", "phir", "baad", "bad", "ant",
    "aakhir", "shuru", "garam", "ubal", "pak", "jab", "tak",
    "पहले", "फिर", "बाद", "अंत", "आखिर", "शुरू", "गर्म", "गरम", "उबल", "उबाल",
    "जब", "तक", "मिनट", "घंटे", "तब", "तुरंत",
)

_QTY_CUES: tuple[str, ...] = (
    "cup", "cups", "spoon", "spoons", "tsp", "tbsp", "tablespoon", "tablespoons",
    "teaspoon", "teaspoons", "pinch", "little", "few", "half", "quarter", "some",
    "gm", "gram", "grams", "kg", "ml", "litre", "liter", "piece", "pieces",
    "katori", "chammach", "thoda", "thodi", "aadha", "adha", "chutki", "ek", "do",
    "teen", "char", "paanch", "panch", "six", "one", "two", "three", "four", "five",
    "कप", "चम्मच", "थोड़ा", "थोड़ी", "आधा", "चुटकी", "कटोरी", "ग्राम", "टुकड़ा",
    "एक", "दो", "तीन", "चार", "पांच", "पाँच", "छह", "दस",
)

_PERSON_CUES: tuple[str, ...] = (
    "who", "taught", "from whom", "kaun", "kisne", "किसने", "कौन", "सिखाया", "सिखाई",
)

_SPEAKER_TERMS: tuple[str, ...] = (
    "maa", "mom", "mother", "papa", "dad", "father", "dadi", "nani", "bua",
    "masi", "chachi", "mausi", "didi", "bhai", "myself", "माँ", "मां", "पापा", "दादी", "नानी",
)


def natural_speaker_name(speaker_label: str | None) -> str:
    s = (speaker_label or "").strip()
    if not s or s.lower() in ("myself", "self", "me", "i"):
        return "You"
    return s


def parse_query_intent(query: str) -> dict[str, Any]:
    """Extract structured query intent across English, Hindi, and Hinglish."""
    raw = (query or "").strip()
    low = raw.lower()
    entities = _match_entities(raw)
    recipes = [r for r in _RECIPE_NAMES if re.search(rf"\b{re.escape(r)}\b", low)]
    # Remove broad dish names ('tea', 'coffee', or 'potato' when asking about 'aloo chokha')
    # whenever the user asks about a specific ingredient
    dish_ents = {"tea", "coffee"}
    if "aloo" in recipes or "chokha" in recipes:
        dish_ents.add("potato")
    ingredients = [e for e in entities if e not in dish_ents]
    if not ingredients and entities:
        ingredients = list(entities)

    # Detect intent
    if any(k in low for k in ("when ", "when?", "kab ", "kab?", "at what step", "order ", "before ", "after ", "कब")):
        intent = "timing"
    elif any(k in low for k in ("how much", "how many", "quantity", "amount", "kitna", "kitni", "kitne", "कितना", "कितनी", "कितने")):
        intent = "quantity"
    elif any(k in low for k in _PERSON_CUES):
        intent = "person"
    elif any(k in low for k in ("how to", "how do", "steps", "recipe", "kaise", "कैसे", "विधि")):
        intent = "instruction"
    else:
        intent = "general"

    speakers = [sp for sp in _SPEAKER_TERMS if sp in low]
    is_incomplete_followup = (
        not recipes
        and not speakers
        and low.startswith(("and ", "what about ", "how about ", "और ", "इसमें "))
    )
    return {
        "raw": raw,
        "entities": ingredients,
        "all_entities": entities,
        "intent": intent,
        "recipes": recipes,
        "speakers": speakers,
        "is_incomplete_followup": is_incomplete_followup,
    }


def _segment_has_entity(seg: dict[str, Any], entity: str) -> bool:
    terms = _ENTITY_GROUPS.get(entity, (entity,))
    hay = (str(seg.get("text") or "") + " " + str(seg.get("aliases") or "")).lower()
    return any(t in hay for t in terms)


def _segment_has_timing_cue(seg: dict[str, Any]) -> bool:
    txt = str(seg.get("text") or "").lower()
    return any(cue in txt for cue in _TIMING_CUES)


def _segment_has_quantity_cue(seg: dict[str, Any], entities: list[str] | None = None) -> bool:
    txt = str(seg.get("text") or "").lower()
    if not entities:
        if re.search(r"\d+(?:\.\d+)?", txt):
            return True
        return any(cue in txt for cue in _QTY_CUES)
    # When specific ingredient(s) are queried, check the local window around each mention
    # so "4 cups of milk and add cardamom at the end" does NOT count as a cardamom quantity!
    for ent in entities:
        for term in _ENTITY_GROUPS.get(ent, (ent,)):
            idx = txt.find(term)
            if idx == -1:
                continue
            win = txt[max(0, idx - 26): min(len(txt), idx + len(term) + 26)]
            if re.search(r"\d+(?:\.\d+)?", win) or any(cue in win for cue in _QTY_CUES):
                return True
    # Follow-up answer segments with bare numeric quantities (e.g. "2 spoons.")
    if seg.get("source_type") == "followup_answer":
        if re.search(r"\d+(?:\.\d+)?", txt) or any(cue in txt for cue in _QTY_CUES):
            return True
    return False


def check_evidence_eligibility(
    intent_info: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Separate retrieval from answer eligibility.

    Returns:
      eligible: list[dict] — candidates that genuinely answer the query
      entity_only_matches: list[dict] — matched entity but missing requested intent (e.g. timing/quantity)
      abstention_message: str | None — honest, natural message when not eligible
      status_override: "absent" | None
    """
    entities = intent_info.get("entities") or []
    intent = intent_info.get("intent") or "general"
    recipes = intent_info.get("recipes") or []

    # Step 1: Recipe context filter (if user explicitly named a recipe like 'coffee' or 'chai')
    # Treat English/Hindi/Hinglish equivalents for tea/chai identically.
    pool = candidates
    if recipes:
        recipe_terms: set[str] = set()
        for r in recipes:
            if r in ("tea", "chai"):
                recipe_terms.update(("tea", "chai", "चाय"))
            else:
                recipe_terms.add(r)
        filtered = []
        for c in candidates:
            hay = (str(c.get("title") or "") + " " + str(c.get("text") or "")).lower()
            if any(rt in hay for rt in recipe_terms):
                filtered.append(c)
        pool = filtered

    # Step 2: Ingredient/entity gate (MUST match ALL queried ingredient entities)
    if entities:
        entity_matches = [
            c for c in pool if all(_segment_has_entity(c, ent) for ent in entities)
        ]
    else:
        entity_matches = list(pool)

    if not entity_matches:
        if entities:
            ent_label = entities[0].replace("_", " ")
            if intent == "timing":
                msg = f"I couldn't find when to add {ent_label} in your saved memories."
            elif intent == "quantity":
                msg = f"I couldn't find how much {ent_label} to use in your saved memories."
            else:
                msg = f"I couldn't find {ent_label} in your saved memories."
        else:
            msg = "I couldn't find that in your saved memories."
        return {
            "eligible": [],
            "entity_only_matches": [],
            "abstention_message": msg,
            "status_override": "absent",
        }

    # Step 3: Intent gate (quantity-only evidence must NOT answer a timing question!)
    eligible: list[dict[str, Any]] = []
    for c in entity_matches:
        if intent == "timing":
            if _segment_has_timing_cue(c):
                eligible.append(c)
        elif intent == "quantity":
            if _segment_has_quantity_cue(c, entities):
                eligible.append(c)
        else:
            eligible.append(c)

    if not eligible:
        ent_label = entities[0].replace("_", " ") if entities else "that"
        if intent == "timing":
            msg = f"I found {ent_label} in your memories, but the recording doesn't mention when to add it."
        elif intent == "quantity":
            msg = f"I found {ent_label} in your memories, but the recording doesn't mention how much to use."
        else:
            msg = f"I couldn't find enough detail about {ent_label} in your saved memories."
        return {
            "eligible": [],
            "entity_only_matches": entity_matches,
            "abstention_message": msg,
            "status_override": "absent",
        }

    return {
        "eligible": eligible,
        "entity_only_matches": entity_matches,
        "abstention_message": None,
        "status_override": None,
    }


def deduplicate_evidence(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate repeated evidence using asset/answer/segment identity without merging distinct recordings."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for m in matches:
        src_type = str(m.get("source_type") or "original")
        asset_id = str(m.get("source_asset_id") or "")
        ans_mem_id = str(m.get("answer_memory_id") or "")
        mem_id = str(m.get("memory_id") or "")
        seg_id = str(m.get("segment_id") or "")
        rev = str(m.get("transcript_revision") or "1")
        if ans_mem_id:
            key = f"fu_ans:{ans_mem_id}"
        elif asset_id and seg_id:
            key = f"asset:{asset_id}:{seg_id}"
        else:
            txt_sig = hashlib.sha256(str(m.get("text") or "").strip().lower().encode("utf-8")).hexdigest()[:16]
            key = f"mem:{mem_id}:{rev}:{src_type}:{txt_sig}"
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return out


_FRIENDLY_STATUS_LABELS: dict[str, str] = {
    "supported": "Found in your memories",
    "absent": "I couldn't find that",
    "ambiguous": "Which memory did you mean?",
    "contradictory": "I found different answers",
}

_UNIT_MAP: dict[str, str] = {
    "cup": "cup", "cups": "cup", "कप": "cup",
    "spoon": "spoon", "spoons": "spoon", "tsp": "tsp", "tbsp": "tbsp",
    "tablespoon": "tbsp", "tablespoons": "tbsp", "teaspoon": "tsp", "teaspoons": "tsp",
    "चम्मच": "spoon",
    "piece": "piece", "pieces": "piece", "टुकड़ा": "piece",
    "minute": "minute", "minutes": "minute", "min": "minute", "mins": "minute", "मिनट": "minute",
    "hour": "hour", "hours": "hour", "hr": "hour", "घंटे": "hour",
    "gram": "g", "grams": "g", "g": "g", "ग्राम": "g",
    "pinch": "pinch", "चुटकी": "pinch",
}

_NUM_WORDS: dict[str, float] = {
    "half": 0.5, "aadha": 0.5, "आधा": 0.5,
    "one": 1.0, "ek": 1.0, "एक": 1.0,
    "two": 2.0, "do": 2.0, "दो": 2.0,
    "three": 3.0, "teen": 3.0, "तीन": 3.0,
    "four": 4.0, "char": 4.0, "चार": 4.0,
    "five": 5.0, "paanch": 5.0, "panch": 5.0, "पांच": 5.0, "पाँच": 5.0,
    "six": 6.0, "chhah": 6.0, "छह": 6.0,
    "ten": 10.0, "das": 10.0, "दस": 10.0,
}

_CORRECTION_RE = re.compile(
    r"\b(?:wait\s+no|actually|sorry|rather|instead|nahi\s+balki)\b|नहीं\s+बल्कि|नहीं,",
    re.IGNORECASE,
)

_QTY_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?|half|aadha|आधा|one|ek|एक|two|do|दो|three|teen|तीन|four|char|चार|five|paanch|panch|पांच|पाँच|six|chhah|छह|ten|das|दस)"
    r"\s*(?P<unit>cups?|कप|spoons?|tbsp|tsp|tablespoons?|teaspoons?|चम्मच|pieces?|टुकड़ा|minutes?|mins?|मिनट|hours?|hr|घंटे|grams?|g|ग्राम|pinch|चुटकी)?"
    r"\s*(?:of\s+)?(?P<tail>[a-zA-Z\u0900-\u097F]+(?:\s+[a-zA-Z\u0900-\u097F]+){0,2})?",
    re.IGNORECASE,
)


def _match_entities(text: str) -> list[str]:
    low = (text or "").lower()
    hits = []
    for canon, terms in _ENTITY_GROUPS.items():
        if any(t in low for t in terms):
            hits.append(canon)
    # Prefer mustard_oil over generic oil when both match
    if "mustard_oil" in hits and "oil" in hits:
        hits.remove("oil")
    return hits


def _parse_num(raw: str) -> float | None:
    r = (raw or "").strip().lower()
    try:
        return float(r)
    except ValueError:
        return _NUM_WORDS.get(r)


def _extract_quantity_claims(text: str) -> list[dict[str, Any]]:
    """Extract structured (entity, value, unit, corrected) mentions from a single text."""
    s = (text or "").strip()
    if not s:
        return []
    # Split on self-correction markers; keep only the final corrected segment if present
    corr_parts = _CORRECTION_RE.split(s)
    is_corrected_utterance = len(corr_parts) > 1
    active_text = corr_parts[-1] if is_corrected_utterance else s
    claims: list[dict[str, Any]] = []
    for m in _QTY_RE.finditer(active_text):
        val = _parse_num(m.group("num") or "")
        if val is None:
            continue
        unit_raw = (m.group("unit") or "").lower()
        unit = _UNIT_MAP.get(unit_raw, unit_raw)
        tail = (m.group("tail") or "").lower()
        # Look in trailing words first; if empty, check immediate surrounding window
        ents = _match_entities(tail)
        if not ents:
            start = max(0, m.start() - 28)
            end = min(len(active_text), m.end() + 28)
            ents = _match_entities(active_text[start:end])
        if not ents:
            continue
        # Only bind to the closest/most-specific matched entity (first hit after specificity rule)
        claims.append({
            "entity": ents[0],
            "value": val,
            "unit": unit,
            "corrected": is_corrected_utterance,
        })
    return claims


def _recipe_topic_key(source: dict[str, Any]) -> str:
    """Normalize a recipe/memory context key so different recipes aren't treated as the same fact."""
    title = str(source.get("title") or "").lower()
    # Strip speaker qualifiers like 'maa ki ', 'papa ki ', 'dadi ', 'handwritten ', 'page', 'note'
    for noise in ("maa ki", "maa's", "papa ki", "papa's", "dadi", "nani", "notebook", "handwritten", "page", "note", "recipe"):
        title = title.replace(noise, " ")
    toks = [t for t in re.sub(r"[^a-z0-9\u0900-\u097F\s]", " ", title).split() if len(t) >= 2]
    return " ".join(sorted(toks)) if toks else str(source.get("memory_id") or "")


def detect_query_aware_contradictions(query: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare quantities ONLY when referring to the same queried entity, compatible unit, and context.

    Returns:
      status: "sufficient" | "contradictory" | "ambiguous" | "insufficient" | "partially_sufficient"
      conflicts: list of structured conflict details
      queried_entities: list of canonical entities detected in the query
      ambiguity_reason: optional explanation when different recipes/speakers match
    """
    if not sources:
        return {"status": "insufficient", "conflicts": [], "queried_entities": [], "ambiguity_reason": None}

    q_ents = _match_entities(query)
    # Remove broad dish entity ('tea') when the user asks about a specific ingredient ('milk', 'sugar', 'ginger')
    q_ingredients = [e for e in q_ents if e != "tea"]
    target_ents = q_ingredients if q_ingredients else q_ents

    # Extract claims per source tagged with context
    by_entity_unit: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for src in sources:
        txt = str(src.get("text") or "")
        ctx = _recipe_topic_key(src)
        for c in _extract_quantity_claims(txt):
            if target_ents and c["entity"] not in target_ents:
                continue
            key = (c["entity"], c["unit"])
            by_entity_unit.setdefault(key, []).append({
                "value": c["value"],
                "unit": c["unit"],
                "entity": c["entity"],
                "memory_id": src.get("memory_id"),
                "title": src.get("title"),
                "speaker_label": src.get("speaker_label"),
                "source_type": src.get("source_type"),
                "context": ctx,
            })

    conflicts: list[dict[str, Any]] = []
    ambiguous_contexts: set[str] = set()
    for (ent, unit), items in by_entity_unit.items():
        if not unit:
            continue
        distinct_vals = {it["value"] for it in items}
        if len(distinct_vals) <= 1:
            continue
        # Group by recipe/topic context AND memory_id so a conflict within the SAME recipe
        # is still detected even if a different recipe (e.g. Kheer vs Chai) also matched.
        by_context_vals: dict[str, set[float]] = {}
        same_mem_vals: dict[str, set[float]] = {}
        for it in items:
            by_context_vals.setdefault(it["context"], set()).add(it["value"])
            same_mem_vals.setdefault(str(it["memory_id"] or ""), set()).add(it["value"])
        intra_mem_conflict = any(len(vs) > 1 for vs in same_mem_vals.values())
        same_ctx_conflict = any(len(vs) > 1 for vs in by_context_vals.values())

        if same_ctx_conflict or intra_mem_conflict:
            conflicts.append({
                "entity": ent,
                "unit": unit,
                "values": sorted(distinct_vals),
                "sources": items,
            })
        else:
            # Different recipe topics legitimately have different quantities → mark ambiguous for clarification
            ambiguous_contexts.update(by_context_vals.keys())

    if conflicts:
        return {
            "status": "contradictory",
            "conflicts": conflicts,
            "queried_entities": target_ents,
            "ambiguity_reason": None,
        }
    if ambiguous_contexts and len(ambiguous_contexts) >= 2:
        return {
            "status": "ambiguous",
            "conflicts": [],
            "queried_entities": target_ents,
            "ambiguity_reason": "Different recipes mention different measurements. Please specify which recipe or speaker you mean.",
        }
    return {
        "status": "sufficient",
        "conflicts": [],
        "queried_entities": target_ents,
        "ambiguity_reason": None,
    }


def validate_generated_answer(generated: str, sources: list[dict[str, Any]]) -> tuple[bool, str]:
    """Deterministic guard verifying an LLM-generated Ask answer introduces zero unsupported numbers or negations."""
    g = (generated or "").strip()
    if not g:
        return False, "empty_generation"
    src_text = " ".join(str(s.get("text") or "") for s in sources)
    # 1. Verify every numeric digit token in generated text appears in source evidence (allowing word-to-digit equivalents)
    src_nums = set()
    for m in re.finditer(r"\d+(?:\.\d+)?", src_text):
        src_nums.add(float(m.group(0)))
    for word, val in _NUM_WORDS.items():
        if word in src_text.lower():
            src_nums.add(val)
    for m in re.finditer(r"\d+(?:\.\d+)?", g):
        v = float(m.group(0))
        if v not in src_nums:
            return False, f"unsupported_number:{m.group(0)}"
    # 2. Verify negation preservation: if a source contains strong negation and generated claims positive without negation
    neg_terms = ("don't", "do not", "never", "without", "no ", "मत", "नहीं", "बिना")
    g_low = g.lower()
    s_low = src_text.lower()
    if any(n in s_low for n in neg_terms) and not any(n in g_low for n in neg_terms):
        # Only fail when short single-source answer likely dropped a negation
        if len(sources) == 1:
            return False, "dropped_negation"
    return True, "ok"


class PrismDecisionClient:
    MODEL = "sarvam-prism"
    ENDPOINT = "https://api.sarvam.ai/v2/systemone"

    def __init__(self, api_key: str = "", timeout: int = 20):
        self.api_key = get_api_key(api_key)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def build_memory_questions() -> dict[str, Any]:
        return {
            "evidence_sufficiency": {
                "type": "choice",
                "instructions": "Is the provided evidence enough to answer the user's question accurately?",
                "criteria": {
                    "sufficient": "Directly and completely answers the question",
                    "partially_sufficient": "Answers part of the question but misses a key detail",
                    "insufficient": "Does not contain enough evidence to answer",
                    "contradictory": "Two sources disagree on a quantity, ingredient, or fact",
                },
            },
            "followup_necessity": {
                "type": "choice",
                "instructions": "What should the app do next regarding follow-up clarification?",
                "criteria": {
                    "ask_clarification": "Ask one focused question to resolve missing or conflicting detail",
                    "accept_existing": "Existing evidence is complete enough; no follow-up needed",
                    "defer": "Low priority; let the user revisit later",
                    "user_review": "Preserve both sources and ask the user to choose",
                },
            },
            "answer_resolved": {
                "type": "noul",
                "instructions": "Does the new follow-up answer resolve the original missing or ambiguous detail?",
            },
            "has_contradiction": {
                "type": "noul",
                "instructions": "Do the retrieved sources mention conflicting quantities, steps, or facts?",
            },
        }

    def evaluate(
        self,
        state: dict[str, Any],
        *,
        questions: dict[str, Any] | None = None,
        consent_granted: bool = False,
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ProviderError(403, "Explicit consent required before calling Sarvam Prism.", False, code="consent_required")
        if not self.api_key:
            return self.deterministic_fallback(state)
        payload = {
            "model": self.MODEL,
            "state": state,
            "questions": questions or self.build_memory_questions(),
        }
        req = urllib.request.Request(
            self.ENDPOINT,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "api-subscription-key": self.api_key},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            msg, retryable = _friendly_http_error(e.code)
            raise ProviderError(e.code, f"Sarvam Prism HTTP {e.code}. {msg}", retryable, code="prism_http_error") from e
        except Exception as e:
            raise ProviderError(502, "Sarvam Prism unavailable.", True, code="prism_unavailable") from e
        latency_ms = int((time.monotonic() - t0) * 1000)
        tr = get_tracker()
        if tr is not None:
            tr.provider_ms += latency_ms
        return {
            "model": data.get("model") or self.MODEL,
            "decisions": data.get("answers") or data.get("decisions") or data,
            "latency_ms": latency_ms,
            "fallback": False,
            "note": "Probabilities are decision signals, not guaranteed factual accuracy.",
        }

    @staticmethod
    def deterministic_fallback(state: dict[str, Any]) -> dict[str, Any]:
        """Zero-cost query-aware deterministic fallback when Prism is disabled or unavailable."""
        sources = state.get("sources") or []
        question = str(state.get("question") or "")
        followup_text = str(state.get("followup_answer") or "").strip()
        if not sources:
            suff = "insufficient"
            nxt = "ask_clarification"
        else:
            qc = detect_query_aware_contradictions(question, sources)
            st_status = qc["status"]
            if st_status == "contradictory":
                suff = "contradictory"
                nxt = "user_review"
            elif st_status == "ambiguous":
                suff = "ambiguous"
                nxt = "ask_clarification"
            else:
                suff = "sufficient"
                nxt = "accept_existing"
        return {
            "model": "deterministic-fallback-v1",
            "decisions": {
                "evidence_sufficiency": {"type": "choice", "choice": suff},
                "followup_necessity": {"type": "choice", "choice": nxt},
                "answer_resolved": {"type": "noul", "noul": 1.0 if followup_text else 0.0},
                "has_contradiction": {"type": "noul", "noul": 1.0 if suff == "contradictory" else 0.0},
            },
            "latency_ms": 0,
            "fallback": True,
            "note": "Deterministic query-aware check used; no external model called.",
        }


# ---------------------------------------------------------------------------
# Phase 3: Document AI Notebook Scanner (/doc-ai/v1/job/parse)
# ---------------------------------------------------------------------------
class DocumentAIClient:
    BASE = "https://api.sarvam.ai/doc-ai/v1/job"

    def __init__(self, api_key: str = "", timeout: int = 30):
        self.api_key = get_api_key(api_key)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def validate_document(data: bytes, mime_type: str) -> str:
        clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
        if clean_mime not in ALLOWED_DOC_MIME:
            raise ProviderError(415, "Use PDF, JPEG, or PNG document files.", False, code="unsupported_document")
        if not data or len(data) > MAX_DOC_BYTES:
            raise ProviderError(413, "Document must be between 1 byte and 10 MiB.", False, code="document_too_large")
        # Verify actual file signature (magic bytes) to prevent spoofed Content-Type uploads
        sig_ok = (
            (clean_mime == "application/pdf" and data[:5] == b"%PDF-")
            or (clean_mime == "image/jpeg" and data[:3] == b"\xff\xd8\xff")
            or (clean_mime == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n")
        )
        if not sig_ok:
            raise ProviderError(415, "File contents do not match the declared PDF, JPEG, or PNG format.", False, code="invalid_file_signature")
        return clean_mime

    def submit_parse_job(self, data: bytes, mime_type: str, *, consent_granted: bool = False) -> dict[str, Any]:
        if not consent_granted:
            raise ProviderError(403, "Explicit consent required before sending a document to Document AI.", False, code="consent_required")
        clean_mime = self.validate_document(data, mime_type)
        if not self.api_key:
            raise ProviderError(503, "Sarvam API key is not configured.", False, code="missing_key")
        ext = ALLOWED_DOC_MIME[clean_mime]
        boundary = secrets.token_hex(20)
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="page.{ext}"\r\n'
            f"Content-Type: {clean_mime}\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{self.BASE}/parse",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "api-subscription-key": self.api_key,
            },
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                res = json.load(resp)
        except urllib.error.HTTPError as e:
            msg, retryable = _friendly_http_error(e.code)
            raise ProviderError(e.code, f"Document AI HTTP {e.code}. {msg}", retryable, code="doc_ai_http_error") from e
        except Exception as e:
            raise ProviderError(502, "Document AI unavailable.", True, code="doc_ai_unavailable") from e
        latency_ms = int((time.monotonic() - t0) * 1000)
        tr = get_tracker()
        if tr is not None:
            tr.provider_ms += latency_ms
        return {
            "job_id": res.get("job_id") or "",
            "status": res.get("status") or "submitted",
            "latency_ms": latency_ms,
            "source_type": "document",
        }

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        if not job_id or not self.api_key:
            raise ProviderError(400, "Valid job_id and API key required.", False)
        req = urllib.request.Request(
            f"{self.BASE}/{job_id}/status",
            headers={"api-subscription-key": self.api_key},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)

    def get_job_results(self, job_id: str) -> dict[str, Any]:
        if not job_id or not self.api_key:
            raise ProviderError(400, "Valid job_id and API key required.", False)
        req = urllib.request.Request(
            f"{self.BASE}/{job_id}/results",
            headers={"api-subscription-key": self.api_key},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)


# ---------------------------------------------------------------------------
# Phase 4: Sarvam Dictate Voice Journal (/v2/dictate)
# ---------------------------------------------------------------------------
class DictateClient:
    ENDPOINT = "https://api.sarvam.ai/v2/dictate"

    def __init__(self, api_key: str = "", timeout: int = 35):
        self.api_key = get_api_key(api_key)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def dictate(
        self,
        data: bytes,
        mime_type: str,
        *,
        language_code: str = "auto",
        mode: str = "transcribe",
        consent_granted: bool = False,
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ProviderError(403, "Explicit consent required before sending audio to Dictate.", False, code="consent_required")
        clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
        if clean_mime not in ALLOWED_MIME:
            raise ProviderError(415, "Unsupported audio format for Dictate.", False, code="bad_audio")
        if not self.api_key:
            raise ProviderError(503, "Sarvam API key is not configured.", False, code="missing_key")
        ext = ALLOWED_MIME[clean_mime]
        boundary = secrets.token_hex(20)
        parts: list[bytes] = []
        for k, v in (("language_code", language_code), ("mode", mode)):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="journal.{ext}"\r\n'
            f"Content-Type: {clean_mime}\r\n\r\n".encode()
        )
        parts.extend([data, f"\r\n--{boundary}--\r\n".encode()])
        req = urllib.request.Request(
            self.ENDPOINT,
            data=b"".join(parts),
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "api-subscription-key": self.api_key,
            },
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                j = json.load(resp)
        except urllib.error.HTTPError as e:
            msg, retryable = _friendly_http_error(e.code)
            raise ProviderError(e.code, f"Sarvam Dictate HTTP {e.code}. {msg}", retryable, code="dictate_http_error") from e
        except Exception as e:
            raise ProviderError(502, "Sarvam Dictate unavailable.", True, code="dictate_unavailable") from e
        latency_ms = int((time.monotonic() - t0) * 1000)
        tr = get_tracker()
        if tr is not None:
            tr.provider_ms += latency_ms
        return {
            "cleaned_text": j.get("text") or "",
            "original_transcript": j.get("transcript") or "",
            "corrections": j.get("corrections") or [],
            "degraded": j.get("degraded"),
            "usage": j.get("usage") or {},
            "model": j.get("model") or "dictate",
            "ai_cleaned": True,
            "latency_ms": latency_ms,
        }
