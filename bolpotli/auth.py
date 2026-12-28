"""Server-side authentication & identity verification for BolPotli.

Never trusts owner_id supplied in request bodies or query parameters.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .config import get_storage_mode, get_supabase_config, supabase_key_headers
from .perf import get_tracker


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AuthenticatedUser:
    owner_id: str
    email: str | None = None
    provider: str = "local"  # 'local' | 'guest' | 'supabase'
    is_guest: bool = False
    is_authenticated: bool = False
    auth_time_ms: int | None = None  # server-verified sign-in timestamp (epoch ms)

    def has_recent_auth(self, max_age_seconds: int = 300) -> bool:
        """Return True only when the server verified a recent sign-in timestamp."""
        if self.provider == "local" and self.owner_id == "local":
            return False  # Never silently bypass reauth check unless explicitly verified
        if self.auth_time_ms is None:
            return False
        age_ms = int(time.time() * 1000) - self.auth_time_ms
        return 0 <= age_ms <= (max_age_seconds * 1000)


def make_owner_scoped_key(owner_id: str, random_id: str, ext: str) -> str:
    """Build a randomized, owner-scoped object key safe for private storage buckets."""
    safe_owner = "".join(c for c in (owner_id or "local") if c.isalnum() or c in "-_")[:64] or "local"
    safe_id = "".join(c for c in (random_id or "") if c.isalnum() or c in "-_")[:64]
    safe_ext = "".join(c for c in (ext or "bin").lower() if c.isalnum())[:8] or "bin"
    return f"{safe_owner}/{safe_id}.{safe_ext}"


class AuthVerifier:
    """Verifies bearer tokens against Supabase Auth on the server side."""

    def __init__(self, token_verifier: Callable[[str], AuthenticatedUser] | None = None, cache_ttl_seconds: int = 60):
        self._custom_verifier = token_verifier
        self._cache_ttl = max(0, cache_ttl_seconds)
        self._token_cache: dict[str, tuple[float, AuthenticatedUser]] = {}
        self._cache_lock = threading.Lock()

    def verify_supabase_token(self, token: str) -> AuthenticatedUser:
        if not token:
            raise AuthError(401, "auth_required", "Sign in required for cloud access.")
        if self._custom_verifier is not None:
            return self._custom_verifier(token)
        # Short-TTL in-memory cache of verified tokens cuts remote Supabase round-trips
        now = time.monotonic()
        th = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._cache_lock:
            hit = self._token_cache.get(th)
            if hit and hit[0] > now:
                return hit[1]
        cfg = get_supabase_config()
        if not cfg["url"] or not cfg["anon_key"]:
            raise AuthError(503, "supabase_not_configured", "Supabase Auth is not configured on this server.")
        req = urllib.request.Request(
            f"{cfg['url']}/auth/v1/user",
            headers={
                "Authorization": f"Bearer {token}",
                "apikey": cfg["anon_key"],
            },
            method="GET",
        )
        try:
            t_auth = time.perf_counter()
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.load(resp)
            tr = get_tracker()
            if tr is not None:
                tr.auth_ms += (time.perf_counter() - t_auth) * 1000.0
        except urllib.error.HTTPError as e:
            raise AuthError(401, "invalid_token", "Session expired or invalid. Please sign in again.") from e
        except Exception as e:
            raise AuthError(503, "auth_unavailable", "Authentication service temporarily unavailable.") from e
        uid = (data.get("id") or "").strip()
        if not uid:
            raise AuthError(401, "invalid_token", "Verified user record missing identifier.")
        # Parse server-verified last_sign_in_at when provided by Supabase Auth
        auth_ms: int | None = None
        last_sign_in = data.get("last_sign_in_at")
        if isinstance(last_sign_in, str) and last_sign_in:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(last_sign_in.replace("Z", "+00:00"))
                auth_ms = int(dt.timestamp() * 1000)
            except Exception:
                auth_ms = None
        user = AuthenticatedUser(
            owner_id=uid,
            email=data.get("email"),
            provider="supabase",
            is_guest=False,
            is_authenticated=True,
            auth_time_ms=auth_ms,
        )
        if self._cache_ttl > 0:
            with self._cache_lock:
                if len(self._token_cache) > 256:
                    self._token_cache.clear()
                self._token_cache[th] = (now + self._cache_ttl, user)
        return user

    def delete_supabase_user(self, owner_id: str) -> dict[str, object]:
        """Delete the authenticated user record from Supabase Auth using server-side service role."""
        cfg = get_supabase_config()
        if not cfg["url"] or not cfg["service_role_key"]:
            raise AuthError(503, "supabase_not_configured", "Supabase Admin API is not configured.")
        req = urllib.request.Request(
            f"{cfg['url']}/auth/v1/admin/users/{owner_id}",
            headers=supabase_key_headers(cfg["service_role_key"]),
            method="DELETE",
        )
        try:
            with urllib.request.urlopen(req, timeout=15):
                return {"auth_user_deleted": True, "owner_id": owner_id}
        except urllib.error.HTTPError as e:
            raise AuthError(502, "auth_delete_failed", f"Supabase Auth deletion failed (HTTP {e.code}).") from e
        except Exception as e:
            raise AuthError(503, "auth_unavailable", "Supabase Auth unreachable during account deletion.") from e

    def resolve_request_user(self, headers: dict[str, str] | None = None, *, mode: str | None = None) -> AuthenticatedUser:
        """Resolve the authoritative owner_id for an HTTP request.

        In cloud mode: requires a valid verified bearer token.
        In guest mode: always returns the non-privileged 'guest' identity.
        In local mode: returns 'local' (or verified user if a bearer token is supplied).
        """
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        active_mode = (mode or get_storage_mode()).lower()
        auth_header = hdrs.get("authorization", "").strip()
        token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""

        if active_mode == "cloud":
            return self.verify_supabase_token(token)
        if active_mode == "guest":
            return AuthenticatedUser(owner_id="guest", provider="guest", is_guest=True, is_authenticated=False)
        if token and self._custom_verifier is not None:
            return self.verify_supabase_token(token)
        return AuthenticatedUser(owner_id="local", provider="local", is_guest=False, is_authenticated=True)
