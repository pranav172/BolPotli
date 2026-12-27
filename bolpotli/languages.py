"""Centralized language capability registry for BolPotli.

Language codes verified against official Sarvam AI documentation (Dec 2026):
- Saaras v4 STT: https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/rest-api
- Mayura / Sarvam Translate: https://docs.sarvam.ai/api-reference/text/translate-text
- Bulbul TTS: https://docs.sarvam.ai/api/api-guides-tutorials/text-to-speech/rest-api

Live verification flags are honestly kept False unless verified against the live API.
"""
from __future__ import annotations

from typing import Any

# Default assistant persona voices for Bulbul v4 Flash (never impersonate family speakers)
BULBUL_VOICES: dict[str, str] = {
    "hi-IN": "kavya_hi_conversational",
    "en-IN": "simran_en_customer",
    "bn-IN": "anushka_bn_conversational",
    "ta-IN": "vidya_ta_conversational",
    "te-IN": "kavya_te_conversational",
    "mr-IN": "kavya_mr_conversational",
    "gu-IN": "kavya_gu_conversational",
    "kn-IN": "kavya_kn_conversational",
    "ml-IN": "kavya_ml_conversational",
    "pa-IN": "kavya_pa_conversational",
    "od-IN": "kavya_od_conversational",
}

LANGUAGES: dict[str, dict[str, Any]] = {
    "hi-IN": {
        "code": "hi-IN",
        "name": "Hindi",
        "native_name": "हिन्दी",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": True,
        "live_verified_stt": True,
        "live_verified_llm": True,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "bn-IN": {
        "code": "bn-IN",
        "name": "Bengali",
        "native_name": "বাংলা",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "ta-IN": {
        "code": "ta-IN",
        "name": "Tamil",
        "native_name": "தமிழ்",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "te-IN": {
        "code": "te-IN",
        "name": "Telugu",
        "native_name": "తెలుగు",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "mr-IN": {
        "code": "mr-IN",
        "name": "Marathi",
        "native_name": "मराठी",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "gu-IN": {
        "code": "gu-IN",
        "name": "Gujarati",
        "native_name": "ગુજરાતી",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "kn-IN": {
        "code": "kn-IN",
        "name": "Kannada",
        "native_name": "ಕನ್ನಡ",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "ml-IN": {
        "code": "ml-IN",
        "name": "Malayalam",
        "native_name": "മലയാളം",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "pa-IN": {
        "code": "pa-IN",
        "name": "Punjabi",
        "native_name": "ਪੰਜਾਬੀ",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "od-IN": {
        "code": "od-IN",
        "name": "Odia",
        "native_name": "ଓଡ଼ିଆ",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": False,
        "search_alias": False,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
    "en-IN": {
        "code": "en-IN",
        "name": "English",
        "native_name": "English",
        "dir": "ltr",
        "stt": True,
        "translate_mayura": True,
        "translate_sarvam": True,
        "tts_bulbul": True,
        "ui_localized": True,
        "search_alias": True,
        "live_verified_stt": False,
        "live_verified_llm": False,
        "live_verified_translate": False,
        "live_verified_tts": False,
    },
}


def list_languages() -> list[dict[str, Any]]:
    return [dict(v) for v in LANGUAGES.values()]


def get_language(code: str | None) -> dict[str, Any] | None:
    if not code:
        return None
    return LANGUAGES.get(code.strip())


def is_supported_language(code: str | None, *, capability: str = "stt") -> bool:
    lang = get_language(code)
    if not lang:
        return False
    return bool(lang.get(capability))


def get_bulbul_speaker(language_code: str) -> str:
    return BULBUL_VOICES.get(language_code, "kavya_hi_conversational")


def language_display_name(code: str | None) -> str:
    lang = get_language(code)
    return lang["name"] if lang else (code or "")


def language_dir(code: str | None) -> str:
    lang = get_language(code)
    return lang["dir"] if lang else "auto"
