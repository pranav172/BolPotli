"""Private local object store with SHA-256 integrity checks and safe paths."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

_SAFE_KEY = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}$")


class LocalBlobStore:
    """Stores immutable original audio files outside the SQLite database."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        if not _SAFE_KEY.match(key):
            raise ValueError("Invalid object key")
        target = (self.base_dir / key).resolve()
        if target.parent != self.base_dir:
            raise ValueError("Object key escapes storage directory")
        return target

    def put(self, key: str, data: bytes) -> tuple[str, int]:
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

    def get(self, key: str) -> bytes:
        target = self._resolve(key)
        if not target.is_file():
            raise FileNotFoundError(f"Asset not found: {key}")
        return target.read_bytes()

    def exists(self, key: str) -> bool:
        try:
            return self._resolve(key).is_file()
        except ValueError:
            return False

    def verify(self, key: str, expected_checksum: str) -> bool:
        if not self.exists(key):
            return False
        actual = hashlib.sha256(self.get(key)).hexdigest()
        return actual == expected_checksum

    def delete(self, key: str) -> bool:
        target = self._resolve(key)
        if target.is_file():
            target.unlink()
            return True
        return False
