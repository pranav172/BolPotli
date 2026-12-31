"""Runtime configuration and safe constants for BolPotli."""
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parent.parent
HOST_ADDR = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_AUDIO_BYTES = 6 * 1024 * 1024  # 6 MiB
MAX_DURATION_MS = 30_500

_ENV_LOADED = False


def load_env_file() -> bool:
    """Load ROOT/.env once without overriding explicit process environment variables."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return False
    _ENV_LOADED = True
    if os.environ.get("BOLPOTLI_DISABLE_DOTENV", "").strip().lower() in ("1", "true", "yes"):
        return False
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return False
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=env_path, override=False)
        return True
    except ImportError:
        return False


def supabase_key_headers(api_key: str, *, content_type: str | None = None) -> dict[str, str]:
    """Build Supabase headers supporting both modern sb_publishable_/sb_secret_ keys and legacy JWT keys."""
    hdrs: dict[str, str] = {"apikey": api_key}
    # Legacy Supabase keys are JWTs (eyJ...); modern sb_publishable_/sb_secret_ keys use apikey header only.
    if api_key and not api_key.startswith(("sb_publishable_", "sb_secret_")):
        hdrs["Authorization"] = f"Bearer {api_key}"
    if content_type:
        hdrs["Content-Type"] = content_type
    return hdrs


# Loaded explicitly by server.py at startup so automated tests stay isolated from personal .env.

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

ALLOWED_KINDS = ("recipe", "skill", "story", "phrase", "object", "message", "sound", "plain", "document", "journal")
ALLOWED_LLM_MODELS = ("sarvam-105b", "sarvam-105b-conversations")
ALLOWED_STORAGE_MODES = ("local", "guest", "cloud")

PRIVATE_BUCKETS = (
    "bolpotli-originals",
    "bolpotli-followups",
    "bolpotli-imports",
)


def get_storage_mode() -> str:
    raw = os.environ.get("BOLPOTLI_STORAGE_MODE", "local").strip().lower()
    return raw if raw in ALLOWED_STORAGE_MODES else "local"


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


def get_user_daily_budget_inr() -> float:
    raw = os.environ.get("BOLPOTLI_USER_DAILY_BUDGET_INR", "10.0").strip()
    try:
        val = float(raw)
        return val if val >= 0 else 10.0
    except ValueError:
        return 10.0


def get_max_storage_bytes_per_user() -> int:
    raw = os.environ.get("BOLPOTLI_MAX_STORAGE_MB_PER_USER", "100").strip()
    try:
        mb = float(raw)
        return int(max(1.0, mb) * 1024 * 1024)
    except ValueError:
        return 100 * 1024 * 1024


def get_supabase_config() -> dict[str, str]:
    return {
        "url": os.environ.get("SUPABASE_URL", "").strip().rstrip("/"),
        "anon_key": os.environ.get("SUPABASE_ANON_KEY", "").strip(),
        "service_role_key": os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip(),
        "bucket_originals": os.environ.get("SUPABASE_BUCKET_ORIGINALS", "bolpotli-originals").strip(),
        "bucket_followups": os.environ.get("SUPABASE_BUCKET_FOLLOWUPS", "bolpotli-followups").strip(),
        "bucket_imports": os.environ.get("SUPABASE_BUCKET_IMPORTS", "bolpotli-imports").strip(),
    }
