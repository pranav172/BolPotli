# BolPotli Progress Log

## 2026-12-25 — Day 1 · Started (Local capture + Saaras transcription)

- **User-visible goal:** Record or select a short voice clip (up to 25s capture / 30s upload), play and download the original, opt in to Sarvam Saaras v4 transcription, and jump back to the original audio from word-timed phrase links.
- **Automated checks:** `python -m unittest -v` — **8 passed, 0 failed** (2.19s).
- **Commit:** `f9239cc` pushed to `github.com/pranav172/BolPotli`.

## 2026-12-25 — v0.5.0 · Full Local Build (Days 1–5 Scope)

- **User-visible goal:** Complete zero-dependency local archive with immutable originals, transcript revisions, optimistic concurrency, evidence-linked recipe/story structuring (Sarvam 105B + deterministic offline fallback), bilingual grounded search with honest abstention, follow-up Q&A stored separately, Cook mode, read-only invitations with revocation, portable export, tombstoned delete, and 30-case evaluation harness.
- **Modules added:**
  - `bolpotli/config.py`, `bolpotli/db.py`, `bolpotli/storage.py`
  - `bolpotli/evidence.py`, `bolpotli/sarvam.py`, `bolpotli/sample.py`, `bolpotli/service.py`
  - `server.py` (Day 1 `/transcribe` preserved + full `/v1/*` API + HTTP `206` Range playback)
  - `index.html` (WCAG 2.2 AA multi-view UI: Record, Library, Search, Detail, Cook mode; light/dark theme)
  - `evals/cases.jsonl` & `evals/run_eval.py` (30 evaluation cases)
  - `tests/test_domain.py`, `tests/test_http.py`, `docs/API.md`
- **Automated checks:**
  - `python -m unittest test_day1.py tests/test_domain.py tests/test_http.py -v`: **20 passed, 0 failed** (3.11s).
  - `python evals/run_eval.py`: **30/30 passed**.
- **Manual checks still pending:**
  - Live Saaras / 105B / Translate / Bulbul calls with a rotated API key (hidden terminal prompt).
  - Real browser microphone capture & phrase seek verification on desktop and mobile.
  - Real screen-reader walkthrough (NVDA / TalkBack / VoiceOver).
- **API debit observed:** Not yet run live (all tests and evals run offline with zero API spend).
- **Security note:** Rotate the Sarvam key previously shared in a screenshot before running live calls.

## 2026-12-25 — v0.6.0 · Burnt-Terracotta Interface Rebuild

- **User-visible goal:** Rebuild `index.html` into a quiet, warm split-pane audio library (`#FAF9F6` / `#171816`, burnt-terracotta `#AB3F1D` / `#FFAA86` accent, Georgia serif titles, real Web Audio decoded waveform linked to active transcript/recipe line, focused Record/Review sheet, dark/light theme toggle, inline mustard-oil follow-up card with `Record answer` and `Skip`).
- **Backend additions:** `POST /v1/followups/{id}/skip`, `answer_followup(..., answer_memory_id=...)` to link separate voice clarifications, and vague-measure follow-up detection for mustard oil in `bolpotli/evidence.py`.
- **Automated checks:**
  - `python -m unittest test_day1.py tests/test_domain.py tests/test_http.py -v`: **20 passed, 0 failed** (2.64s).
  - `python evals/run_eval.py`: **30/30 passed**.

## 2026-12-26 — Day 1 Live Milestone Verified (Saaras v4)

- **Live API verified:** Real 12-second Hindi voice clip recorded locally and transcribed via **Sarvam Saaras v4** (`POST /transcribe`) with word-timed phrase rows (`0:01`, `0:04`, `0:10`). Saved to local SQLite + blob store and replayed with real decoded waveform.
- **Safety & UX polish:**
  - One-shot transcription lock per clip (`Transcribed (1 call used)`) so accidental double-clicks cannot burn extra API credits.
  - Prominent **`Record a voice note`** primary button placed at the top of the desktop sidebar.
  - Enabled `autoGainControl`, `echoCancellation`, and `noiseSuppression` on `getUserMedia` + gentle power-curve waveform scaling for quieter microphones.
  - Clean `Ctrl+C` shutdown in `server.py`.

## 2026-12-26 — v0.6.1 · API Credit Guard, Record Placement & Playback Boost

- **Added:**
  - Server-side **SHA-256 fingerprint LRU cache** (256 clips) on `POST /transcribe` returning `X-BolPotli-Cache: HIT` with zero repeat Sarvam calls.
  - Live **session API call counter pill** in the header (`0 API calls`, synced from `/mode`).
  - **Primary Record placement:** Full-width terracotta **`New recording`** button above the desktop library list and persistent bottom-center button on mobile/tablet (hidden while recording).
  - **Playback volume boost** (`Original` / `+6 dB` / `+12 dB`) via Web Audio `GainNode` — preserves original audio bytes untouched.
  - **Sidebar search** (`Search recordings or phrases`) and **editable Title & Speaker inputs** in the review panel before saving.
  - Moderated reading heading scale (`clamp(2rem, 4.5vw, 3.1rem)`) and active sidebar highlight sync.
- **Automated checks:**
  - `python -m unittest test_day1.py tests/test_domain.py tests/test_http.py -v`: **20/20 passed** (2.64s).
  - `python evals/run_eval.py`: **30/30 passed**.

## 2026-12-26 — Day 2 (`v0.7.0`) · Grounded Multilingual Search & Single-Call Agent Coordinator

- **User-visible upgrades:**
  - **Phase 1 UI:** Max `1440px` desktop workspace, `312px` sidebar, inline rename/speaker/type editing, `0.75× / 1× / 1.25× / 1.5×` playback speed, `+6 dB / +12 dB` playback gain with `DynamicsCompressorNode`, sustained low-microphone warning, real duration metadata (`X-Duration-Ms`).
  - **Phase 2 Search:** Prominent zero-cost search bar above the detail view wired to `POST /v1/search` supporting English, Hindi, and Romanized Hindi aliases with **`SUPPORTED` / `AMBIGUOUS` / `ABSENT`** states and `Play from <timestamp>`.
  - **Phase 3 Agent Coordinator (`bolpotli/coordinator.py`):** 7 typed tools (`classify_memory`, `extract_structured_knowledge`, `validate_evidence`, `identify_missing_information`, `generate_followup`, `retrieve_memory`, `attach_clarification`) with **at most one Sarvam 105B call per organise**, strict `memory_id` / `asset_id` / `transcript_revision` / `first_word` / `last_word` validation, and zero recipe follow-ups on personal stories/messages.
  - **Phase 4 Follow-ups:** `Record answer`, `Skip`, and `Answer later` (`POST /v1/followups/{id}/defer`) persisted in SQLite and restored on reload.
  - **Phase 5 Cost controls:** Persistent `ai_cache` table, `idempotency_keys` table (`X-Idempotency-Key`), in-flight request locking per `(memory_id, operation)`, configurable `BOLPOTLI_DAILY_BUDGET_INR` daily spend limit (`429 budget_exceeded`), and live spend readout in the header pill.
- **Automated checks:** `30/30` unit/HTTP tests + `30/30` evals (pending final confirmation run below).
- **Manual checks still pending:** Live Sarvam 105B test call with rotated key, real browser visual QA at `320 / 390 / 768 / 1024 / 1440px`, and screen-reader audit.

## 2026-12-26 — Day 2 Hardening (`v0.7.1`, local uncommitted)

- **Persistent SQLite STT cache (`stt_cache`):** Keyed by `audio_sha256`, `owner_id`, `model`, `language`, `mode`, `timestamp_granularity`. Survives server restarts, purged on `delete_memory`, plus `prune_stale_cache()` for abandoned unattached entries.
- **Semantic evidence validation (`bolpotli/coordinator.py`):** Added zero-cost `check_semantic_support()` detecting invented quantities, changed/invented units, removed negations, unsupported temperatures, invented durations, and reversed ordering — preserves original quote and marks item `needs_review`.
- **Centralized cost accounting (`bolpotli/pricing.py`):** Configurable env-based estimates (clearly labeled `est.`, NOT live provider billing), atomic `_reserve_budget()` before every STT / 105B / Bulbul call, and `status='uncertain'` on timeouts so uncertain spend still counts toward the daily cap.
- **Search privacy (`index.html`):** Defaults to `include_samples=false` with an explicit **`Include examples`** checkbox.
- **Tests:** Added `tests/test_audit_regressions.py` and `tests/test_hardening.py`. Updated `.github/workflows/check.yml`.
- **Playwright:** Not installed in this environment (`playwright_py: False`), so automated browser screenshots & axe-core runs were **not** executed and are reported honestly as pending.

## 2026-12-26 — Live Sarvam 105B Diagnostic Finding (Request ID `20261226_01157d99-d488-4a31-bcb6-b87b3a5d3987`)

- **Observed:** Even with `max_tokens: 2048` and `"reasoning_effort": null` sent to `POST /v2/chat/completions` (`model: "sarvam-105b"`), the live response returned HTTP 200 with `415` prompt tokens, `2,048` completion tokens, **`2,047` reasoning tokens**, `0` visible content characters, `finish_reason: "length"`, and `5,515 ms` latency.
- **Handling verified:** BolPotli's new `token_budget_exhausted` detector caught the empty response cleanly, preserved full diagnostics & token usage, fell back to locally organised steps without caching the failure, and kept the original recording intact.
- **Feedback documented:** Saved full report in `docs/sarvam-feedback.md` for hackathon submission.

## 2026-12-26 — Live Sarvam 105B Verified + `ORGANISE v3` Quality Upgrade

- **Live Sarvam 105B verified (`"reasoning_effort": "none"`, `max_tokens: 2048`, `temperature: 0.1`):**
  - Actual model: `sarvam-105b` · HTTP `200` · `finish_reason: "stop"` · **`reasoning_tokens: 0`** · `842` visible chars · **`969 ms`** latency · **No fallback**.
- **Output quality upgrades (`ORGANISE v3`):**
  - Atomic recipe step extraction (allows multiple ordered steps sharing a `source_phrase_ids` entry).
  - Separate bilingual `instruction_en` + `instruction_hi` fields in the single model request.
  - Dedicated **Ingredients** section above steps preserving spoken quantities only.
  - Clean English follow-up questions (mapped Hindi names like `तेल` → `oil`).
  - Duplicate quote suppression in UI and `"Aside:"` renamed to **`"Personal memory:"`**.
  - Optional `BOLPOTLI_LLM_MODEL=sarvam-105b-conversations` support.
  - Cache key bumped to `ORGANISE_v3` / `atomic_bilingual_v1`.

## 2026-12-27 — Day 3 (`v0.8.0`, local uncommitted) · Segmentation, Languages, Translate & Bulbul

- **Phase 1 — Extraction quality & mobile polish:**
  - Added `split_action_clauses()` in `bolpotli/evidence.py` to split comma/connector-joined Hindi cooking instructions (`फिर`, `और`, `उसके बाद`, `तब`, `आखिर में`, `then`, `and`, `।`) into atomic phrase IDs mapped to real word timestamp bounds.
  - Added expandable `<details><summary>View original</summary>...</details>` on recipe steps when generated instruction matches the original quote after normalization.
  - Expanded `_ING_EN_MAP` (28 ingredients) in `bolpotli/coordinator.py`; English follow-ups now read `"How much oil should I add?"` and unknown non-ASCII ingredients fall back neutrally to `"How much should I add?"`.
  - Bumped default organisation cache key to `ORGANISE_v4` / `atomic_bilingual_v2`.
- **Phase 2 — Centralized language capability registry (`bolpotli/languages.py`):**
  - 11 Sarvam languages (`hi-IN`, `bn-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `pa-IN`, `od-IN`, `en-IN`) with separate capability flags (`stt`, `translate_mayura`, `translate_sarvam`, `tts_bulbul`, `ui_localized`, `search_alias`) and honest `live_verified_*` flags (`hi-IN` STT & 105B `True`; all Translate & Bulbul `False`).
  - Added `GET /v1/languages`, recording language selector (`#rec-lang`, default `Auto-detect`), and safe SQLite `ALTER TABLE` migrations on `memories` and `transcripts`.
- **Phase 3 — Sarvam Translate / Mayura (`POST /v1/memories/{id}/translate`):**
  - Added `Translation` tab (`Transcript | Recipe | Translation`) on non-sample memories with explicit consent checkbox, source/target language dropdowns, single batched newline call, segment alignment validation, `translations` SQLite cache, stale invalidation on transcript edit, purge on delete, and copy button.
  - `sarvam-translate:v1` default (2,000-char cap); `mayura:v1` optional (1,000-char cap). Never runs automatically on tab switch, open, or language selection.
- **Phase 4 — Bulbul spoken follow-ups (`POST /v1/assistant/speak`):**
  - Added **`Listen to question`** button beside follow-up prompts, explicit click only, pauses `#detail-audio` before playing `#assistant-audio`, clearly labelled as AI assistant audio (never impersonating the speaker), persistent `tts_cache` table, replay without repeat API call, and purge on memory deletion.
- **Automated checks:** **73/73 tests passed** (`test_day1.py` + all `tests/test_*.py` including `test_day3.py` and Playwright E2E) and **30/30 evals passed** (`tests/test_day3.py` added to `.github/workflows/check.yml`).
- **Not yet live-verified:** Sarvam Translate (`sarvam-translate:v1` / `mayura:v1`) and Bulbul (`bulbul:v4-flash`) have been verified with mocked responses only. `axe-core` is not installed in this environment.
- **Not pushed:** Held locally per Day 3 instructions.

## 2026-12-27 — Day 3 Storage, Auth, Privacy & Deletion (local uncommitted)

- **Storage modes & auth (`bolpotli/auth.py`, `bolpotli/storage.py`, `bolpotli/config.py`):**
  - Added three explicit modes: `local` (existing SQLite + `data/blobs/`), `guest` (browser `IndexedDB` `BolPotliGuestDB` + demos, paid AI endpoints blocked with `403 guest_ai_restricted`), and `cloud` (Supabase Auth bearer token verification + private `SupabaseStorageAdapter` with short-lived signed URLs).
  - Never trusts browser-supplied `owner_id`. Uses randomized owner-scoped keys (`<owner_id>/<random_id>.<ext>`).
- **Supabase migrations & docs (prepared, not provisioned):**
  - `supabase/migrations/001_bolpotli_schema.sql` — full PostgreSQL schema + RLS policies on every user-owned table.
  - `supabase/migrations/002_storage_policies.sql` — private buckets (`bolpotli-originals`, `bolpotli-followups`, `bolpotli-imports`, `public = false`) + owner-scoped storage policies.
  - `.env.example` and `docs/PRIVACY_AND_STORAGE.md` documenting honest encryption, retention, backup, and guest-mode limitations.
- **Deletion, quotas & Storage & Privacy UI (`bolpotli/service.py`, `server.py`, `index.html`):**
  - Accessible `#delete-dialog` showing title, speaker, duration, affected data, optional `Download original first`, and opt-in linked follow-up deletion.
  - Reference-safe deletion for deduplicated object keys + durable `deletion_jobs` table (`status: pending_cleanup`) with idempotent `POST /v1/deletion-jobs/retry`.
  - Dynamic **Settings → Storage & Privacy** panel with usage bar, recordings sorted largest-first, export archive with playable audio, clear AI cache, manage/revoke shared links, `DELETE ALL`, and reauth-gated `DELETE MY ACCOUNT`.
  - Enforced `BOLPOTLI_MAX_STORAGE_MB_PER_USER`, per-user `BOLPOTLI_USER_DAILY_BUDGET_INR`, and independent global `BOLPOTLI_DAILY_BUDGET_INR`.
  - Explicit consent gate on `POST /v1/migrate/local-to-cloud` (never migrates silently).
- **Tests:** Added `tests/test_storage_auth_privacy.py` (9/9 passed) and wired into `.github/workflows/check.yml`.
