# BolPotli Architecture

BolPotli is a privacy-first, multilingual family voice memory archive built on a zero-framework Python backend (`server.py` + `bolpotli/`), a single-file installable PWA frontend (`index.html`, `manifest.webmanifest`, `sw.js`), and pluggable persistence (local SQLite, browser IndexedDB guest mode, or Supabase PostgreSQL + private Storage with RLS).

```mermaid
flowchart LR
  User["Browser / Mobile PWA"] -->|HTTPS + Bearer JWT| Server["server.py (ThreadingHTTPServer)"]
  User -->|Guest Mode Only| IDB["IndexedDB (Local Browser)"]
  Server --> Auth["AuthVerifier (60s cache)"]
  Server --> Service["BolPotliService"]
  Service --> DB["SQLite / PostgresDatabase (RLS + session())"]
  Service --> Storage["LocalBlobStore / SupabaseStorageAdapter"]
  Service --> Outbox["deletion_jobs Transactional Outbox"]
  Service --> Sarvam["SarvamClient (Saaras, 105B, Bulbul, Translate)"]
  Service --> Intel["intelligence.py (Embeddings, Prism, DocAI, Dictate)"]
```

## Key Design Decisions

- **Evidence-linked outputs:** Every extracted recipe step and search result maps deterministically to real `memory_id`, `transcript_revision`, word IDs, and timestamps. Document pages never receive fabricated audio timestamps.
- **Cross-region latency optimization:** Shared `ContextVar` DB session (`PostgresDatabase.session(owner_id)`), batched `get_memory()` JSON query, single-query `storage_summary()`, and zero-reload `create_memory()`.
- **Crash-safe durable deletion:** `delete_memory()` and `delete_all_recordings()` enqueue `deletion_jobs` inside the same transaction as logical deletion before any external storage delete call.
- **Cost & privacy guardrails:** Explicit consent before every external AI call, persistent STT/AI/TTS/embedding caches, atomic daily global + per-user budget reservations, zero automatic paid retries, and static-only service worker caching (`bolpotli-shell-v2`).
