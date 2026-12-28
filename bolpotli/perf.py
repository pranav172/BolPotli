"""Optional development-only request timing instrumentation.

Enabled when BOLPOTLI_PERF_LOG=1 or explicitly inside a perf_context() (benchmarks).
Never logs credentials, JWTs, audio, transcripts, private memory content, or DB URLs.
"""
from __future__ import annotations

import contextvars
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class PerfTracker:
    method: str = ""
    path: str = ""
    status: int = 0
    start: float = 0.0
    total_ms: float = 0.0
    auth_ms: float = 0.0
    pool_wait_ms: float = 0.0
    owner_setup_ms: float = 0.0
    db_ms: float = 0.0
    storage_ms: float = 0.0
    provider_ms: float = 0.0
    serialization_ms: float = 0.0
    connections: int = 0
    transactions: int = 0
    queries: int = 0
    response_bytes: int = 0

    def format_line(self) -> str:
        return (
            f"[PERF] {self.method} {self.path} "
            f"status={self.status} "
            f"total_ms={self.total_ms:.2f} "
            f"auth_ms={self.auth_ms:.2f} "
            f"pool_wait_ms={self.pool_wait_ms:.2f} "
            f"owner_setup_ms={self.owner_setup_ms:.2f} "
            f"db_ms={self.db_ms:.2f} "
            f"queries={self.queries} "
            f"transactions={self.transactions} "
            f"connections={self.connections} "
            f"storage_ms={self.storage_ms:.2f} "
            f"provider_ms={self.provider_ms:.2f} "
            f"serialization_ms={self.serialization_ms:.2f} "
            f"bytes={self.response_bytes}"
        )

    def as_dict(self) -> dict[str, float | int | str]:
        return {
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "total_ms": round(self.total_ms, 3),
            "auth_ms": round(self.auth_ms, 3),
            "pool_wait_ms": round(self.pool_wait_ms, 3),
            "owner_setup_ms": round(self.owner_setup_ms, 3),
            "db_ms": round(self.db_ms, 3),
            "queries": self.queries,
            "transactions": self.transactions,
            "connections": self.connections,
            "storage_ms": round(self.storage_ms, 3),
            "provider_ms": round(self.provider_ms, 3),
            "serialization_ms": round(self.serialization_ms, 3),
            "response_bytes": self.response_bytes,
        }


_CURRENT_PERF: contextvars.ContextVar[PerfTracker | None] = contextvars.ContextVar("bolpotli_perf", default=None)


def perf_log_enabled() -> bool:
    return os.environ.get("BOLPOTLI_PERF_LOG", "").strip().lower() in ("1", "true", "yes")


def get_tracker() -> PerfTracker | None:
    return _CURRENT_PERF.get()


@contextmanager
def perf_context(method: str = "", path: str = "", *, emit_log: bool | None = None):
    tracker = PerfTracker(method=method, path=path, start=time.perf_counter())
    token = _CURRENT_PERF.set(tracker)
    try:
        yield tracker
    finally:
        tracker.total_ms = (time.perf_counter() - tracker.start) * 1000.0
        _CURRENT_PERF.reset(token)
        should_emit = perf_log_enabled() if emit_log is None else emit_log
        if should_emit:
            print(tracker.format_line(), flush=True)
