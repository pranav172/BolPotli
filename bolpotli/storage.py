"""Storage abstraction: local SHA-256 blob store & private Supabase Storage adapter."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol

from .config import get_supabase_config, supabase_key_headers

_SAFE_LOCAL_KEY = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}$")
_SAFE_SCOPED_KEY = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,200}$")


class StorageError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class StorageBackend(Protocol):
    backend_name: str

    def put(self, key: str, data: bytes, *, mime_type: str = "application/octet-stream", bucket: str = "") -> tuple[str, int]: ...
    def get(self, key: str, *, bucket: str = "") -> bytes: ...
    def exists(self, key: str, *, bucket: str = "") -> bool: ...
    def verify(self, key: str, expected_checksum: str, *, bucket: str = "") -> bool: ...
    def delete(self, key: str, *, bucket: str = "") -> bool: ...
    def signed_url(self, key: str, *, bucket: str = "", expires_in: int = 300) -> str | None: ...


class LocalBlobStore:
    """Stores immutable original audio files outside the SQLite database."""

    backend_name = "local"

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        if not _SAFE_LOCAL_KEY.match(key):
            raise ValueError("Invalid object key")
        target = (self.base_dir / key).resolve()
        if target.parent != self.base_dir:
            raise ValueError("Object key escapes storage directory")
        return target

    def put(self, key: str, data: bytes, *, mime_type: str = "application/octet-stream", bucket: str = "") -> tuple[str, int]:
        if not data:
            raise ValueError("Cannot store empty audio bytes")
        target = self._resolve(key)
        checksum = hashlib.sha256(data).hexdigest()
        if target.exists():
            existing = hashlib.sha256(target.read_bytes()).hexdigest()
            if existing != checksum:
                raise FileExistsError("Immutable original already exists with different content")
            return checksum, len(data)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        return checksum, len(data)

    def get(self, key: str, *, bucket: str = "") -> bytes:
        target = self._resolve(key)
        if not target.is_file():
            raise FileNotFoundError(f"Asset not found: {key}")
        return target.read_bytes()

    def exists(self, key: str, *, bucket: str = "") -> bool:
        try:
            return self._resolve(key).is_file()
        except ValueError:
            return False

    def verify(self, key: str, expected_checksum: str, *, bucket: str = "") -> bool:
        if not self.exists(key):
            return False
        actual = hashlib.sha256(self.get(key)).hexdigest()
        return actual == expected_checksum

    def delete(self, key: str, *, bucket: str = "") -> bool:
        target = self._resolve(key)
        if target.is_file():
            target.unlink()
            return True
        return False

    def signed_url(self, key: str, *, bucket: str = "", expires_in: int = 300) -> str | None:
        return None


class SupabaseStorageAdapter:
    """Private Supabase Storage adapter using server-side service role credentials only.

    Never exposes credentials to the browser. Uses short-lived signed URLs for playback.
    """

    backend_name = "supabase"

    def __init__(self, url: str = "", service_role_key: str = "", default_bucket: str = "bolpotli-originals"):
        cfg = get_supabase_config()
        self.url = (url or cfg["url"]).rstrip("/")
        self.service_role_key = service_role_key or cfg["service_role_key"]
        self.default_bucket = default_bucket or cfg["bucket_originals"]

    @property
    def configured(self) -> bool:
        return bool(self.url and self.service_role_key)

    def _validate_key(self, key: str) -> str:
        if not key or ".." in key or key.startswith("/") or not _SAFE_SCOPED_KEY.match(key):
            raise ValueError("Invalid owner-scoped object key")
        return key

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        if not self.configured:
            raise StorageError("supabase_not_configured", "Supabase Storage is not configured.", retryable=False)
        return supabase_key_headers(self.service_role_key, content_type=content_type)

    def put(self, key: str, data: bytes, *, mime_type: str = "application/octet-stream", bucket: str = "") -> tuple[str, int]:
        if not data:
            raise ValueError("Cannot store empty audio bytes")
        clean = self._validate_key(key)
        bkt = bucket or self.default_bucket
        checksum = hashlib.sha256(data).hexdigest()
        endpoint = f"{self.url}/storage/v1/object/{urllib.parse.quote(bkt, safe='')}/{urllib.parse.quote(clean, safe='/')}"
        hdrs = self._headers(mime_type)
        hdrs["x-upsert"] = "false"
        req = urllib.request.Request(endpoint, data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20):
                return checksum, len(data)
        except urllib.error.HTTPError as e:
            raise StorageError(f"http_{e.code}", f"Cloud upload failed (HTTP {e.code}).", retryable=e.code >= 500) from e
        except Exception as e:
            raise StorageError("network_error", "Cloud storage unreachable during upload.", retryable=True) from e

    def get(self, key: str, *, bucket: str = "") -> bytes:
        clean = self._validate_key(key)
        bkt = bucket or self.default_bucket
        endpoint = f"{self.url}/storage/v1/object/authenticated/{urllib.parse.quote(bkt, safe='')}/{urllib.parse.quote(clean, safe='/')}"
        req = urllib.request.Request(endpoint, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(f"Asset not found: {clean}") from e
            raise StorageError(f"http_{e.code}", f"Cloud download failed (HTTP {e.code}).", retryable=e.code >= 500) from e
        except Exception as e:
            raise StorageError("network_error", "Cloud storage unreachable during download.", retryable=True) from e

    def exists(self, key: str, *, bucket: str = "") -> bool:
        try:
            self.get(key, bucket=bucket)
            return True
        except FileNotFoundError:
            return False

    def verify(self, key: str, expected_checksum: str, *, bucket: str = "") -> bool:
        try:
            actual = hashlib.sha256(self.get(key, bucket=bucket)).hexdigest()
            return actual == expected_checksum
        except (FileNotFoundError, StorageError):
            return False

    def delete(self, key: str, *, bucket: str = "") -> bool:
        clean = self._validate_key(key)
        bkt = bucket or self.default_bucket
        endpoint = f"{self.url}/storage/v1/object/{urllib.parse.quote(bkt, safe='')}"
        body = json.dumps({"prefixes": [clean]}).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body, headers=self._headers("application/json"), method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=15):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise StorageError(f"http_{e.code}", f"Cloud delete failed (HTTP {e.code}).", retryable=e.code >= 500) from e
        except Exception as e:
            raise StorageError("network_error", "Cloud storage unreachable during delete.", retryable=True) from e

    def signed_url(self, key: str, *, bucket: str = "", expires_in: int = 300) -> str | None:
        clean = self._validate_key(key)
        bkt = bucket or self.default_bucket
        ttl = max(30, min(int(expires_in), 3600))
        endpoint = f"{self.url}/storage/v1/object/sign/{urllib.parse.quote(bkt, safe='')}/{urllib.parse.quote(clean, safe='/')}"
        body = json.dumps({"expiresIn": ttl}).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body, headers=self._headers("application/json"), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.load(resp)
            rel = data.get("signedURL") or data.get("signedUrl") or ""
            if not rel:
                return None
            return rel if rel.startswith("http") else f"{self.url}/storage/v1{rel}"
        except Exception as e:
            raise StorageError("sign_failed", "Could not generate playback URL.", retryable=True) from e
