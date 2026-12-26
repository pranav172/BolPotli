"""Runtime configuration and safe constants for BolPotli."""
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parent.parent
HOST_ADDR = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_AUDIO_BYTES = 6 * 1024 * 1024  # 6 MiB
MAX_DURATION_MS = 30_500

ALLOWED_MIME = {
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
}

ALLOWED_KINDS = ("recipe", "skill", "story", "phrase", "object", "message", "sound", "plain")
ALLOWED_LLM_MODELS = ("sarvam-105b", "sarvam-105b-conversations")


def get_llm_model() -> str:
    raw = os.environ.get("BOLPOTLI_LLM_MODEL", "sarvam-105b").strip()
    return raw if raw in ALLOWED_LLM_MODELS else "sarvam-105b"

# Feature flags (provider outage must never disable listing, playback, download, or deletion)
def get_data_dir() -> Path:
    custom = os.environ.get("BOLPOTLI_DATA_DIR", "").strip()
    if custom:
        return Path(custom)
    return ROOT / "data"


def get_api_key(override: str = "") -> str:
    return (override or os.environ.get("SARVAM_API_KEY", "")).strip()


def get_daily_budget_inr() -> float:
    raw = os.environ.get("BOLPOTLI_DAILY_BUDGET_INR", "50.0").strip()
    try:
        val = float(raw)
        return val if val >= 0 else 50.0
    except ValueError:
        return 50.0
