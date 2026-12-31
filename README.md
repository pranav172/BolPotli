<p align="center">
  <img src="static/icons/icon-192.png" alt="BolPotli logo" width="84" height="84" />
</p>

<h1 align="center">BolPotli · बोलपोटली</h1>

<p align="center">
  <strong>Keep the way they say it.</strong> — <em>उनकी आवाज़, आपके पास।</em>
</p>

<p align="center">
  A privacy-first, multilingual family voice memory archive built with <a href="https://www.sarvam.ai/">Sarvam AI</a> for the <strong>#SarvamYearEndHackathon</strong>.
</p>

<p align="center">
  <a href="https://bolpotli.onrender.com"><strong>Live Demo</strong></a> ·
  <a href="ARCHITECTURE.md">Architecture</a> ·
  <a href="SARVAM_INTEGRATIONS.md">Sarvam Matrix</a> ·
  <a href="EVALUATION.md">Evaluation</a> ·
  <a href="DEMO_SCRIPT.md">Demo Script</a>
</p>

---

## Why BolPotli Exists

Family knowledge rarely lives in neat documents. A mother describes the exact moment to add cumin *by sound*. A father explains how to fix a loose bicycle chain in a voice note. A grandmother's recipe notebook mixes handwritten Hindi and English measurements across yellowed pages.

Generic note apps flatten those voices into unverified AI summaries. **BolPotli** keeps the original voice recording, links every extracted step and search answer directly back to its source timestamp (or scanned page), and refuses to guess when a memory does not contain the answer.

> **Core promise:** Ask *"Maa ne chai mein cheeni kitni daalne ko kaha?"* — BolPotli finds the exact supporting memory or follow-up answer and plays back the **actual person's voice**, not an AI hallucination.

---

## Screenshots

| Library (Mobile Light) | Library (Mobile Dark) | Memory Detail (Light) | Memory Detail (Dark) |
| :---: | :---: | :---: | :---: |
| ![Library Light](docs/screenshots/mobile_library_light.png) | ![Library Dark](docs/screenshots/mobile_library_dark.png) | ![Detail Light](docs/screenshots/mobile_detail_light.png) | ![Detail Dark](docs/screenshots/mobile_detail_dark.png) |

| Conversational Ask (Light) | Conversational Ask (Dark) | Ambiguous Check (Light) | Record & Scan (Light) |
| :---: | :---: | :---: | :---: |
| ![Ask Follow-up Light](docs/screenshots/mobile_ask_followup_light.png) | ![Ask Follow-up Dark](docs/screenshots/mobile_ask_followup_dark.png) | ![Ambiguous Light](docs/screenshots/mobile_ask_ambiguous_light.png) | ![Record & Scan](docs/screenshots/mobile_record_light.png) |

| Desktop Library (`1440×900`) | Desktop Ask (`1440×900`) |
| :---: | :---: |
| ![Desktop Library](docs/screenshots/desktop_library.png) | ![Desktop Ask](docs/screenshots/desktop_ask.png) |

---

## Feature Walkthrough

- **Three Storage Modes (Privacy by Design):**
  - **Local Mode:** Python standard-library server + SQLite (`data/bolpotli.db`) + SHA-256 verified local blob store.
  - **Guest Mode (Zero Account):** Full browser-local lifecycle in **IndexedDB** — record, replay, edit, export, search, and delete with zero private audio uploaded.
  - **Cloud Mode (Supabase):** Supabase Auth (Google / Email), PostgreSQL with **Row Level Security (`bolpotli_app`, `NOINHERIT`, no `BYPASSRLS`)**, and three private buckets (`bolpotli-originals`, `bolpotli-followups`, `bolpotli-imports`).
- **Focused Capture & Evidence-Linked Playback:** Live Web Audio waveform, low-mic warning, custom player (`0.75×–1.5×`, `+6 dB / +12 dB` compressed gain boost), immutable original audio, and revisioned transcripts.
- **Grounded Multilingual Search & Conversational Ask:** Supports Hindi, English, and Hinglish; typed or spoken queries; multi-turn follow-ups (`"Maa ki Chai"` → `"And sugar?"`) with explicit **New conversation** reset; honest `SUPPORTED`, `AMBIGUOUS`, `CONTRADICTORY`, and `ABSENT` states.
- **Query-Aware Contradiction Detection:** Compares quantities only when referring to the **same queried ingredient**, **compatible unit**, and **same recipe context** — distinguishing self-corrections (`"wait no..."`) and different recipes (`Chai` vs `Kheer`) from genuine contradictions.
- **One Smart Follow-Up at a Time:** Records answers inline inside the parent memory (`recordingContext.mode = "followup_answer"`), never creating orphan top-level memories.
- **Scan a Page (Document AI):** Camera / PDF / JPEG / PNG upload with magic-byte validation, async job polling, editable OCR preview, and owner-scoped job tracking surviving restarts.
- **Voice Journal (Dictate):** Separately preserves raw `transcript` and cleaned `text` with fillers and self-corrections removed.
- **Installable PWA:** Offline-safe shell (`sw.js`, `bolpotli-shell-v3`) that explicitly **never** caches `/v1/*`, `/transcribe`, `/mode`, tokens, private audio, or AI responses.

---

## Sarvam AI Integrations (8 Implemented)

| # | Product | Model / Endpoint | Purpose in BolPotli | Verification Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | **Saaras v4** | `POST /speech-to-text` | Transcription & word-level timestamps (`en`, `hi`, 11 languages) | **Live-verified** |
| 2 | **Sarvam 105B** | `POST /v2/chat/completions` (`reasoning_effort: "none"`) | Single-call step/ingredient extraction & optional grounded Ask synthesis | **Live-verified** (extract) · Mock-tested (Ask gen) |
| 3 | **Bulbul v4 Flash** | `POST /text-to-speech` | Optional AI assistant voice for reading questions/answers aloud | **Live-verified** |
| 4 | **Mayura / Translate** | `POST /translate` | Batched transcript translation (explicit consent, cached) | Mock-tested |
| 5 | **Token Factory Embeddings** | `POST /v2/embeddings` (`embeddinggemma-2`) | 768-dim semantic memory retrieval (owner-filtered hybrid rank) | **Live-verified** (672 ms, ₹0.0001) |
| 6 | **Sarvam Prism** | `POST /v2/systemone` (`sarvam-prism`) | Calibrated sufficiency & contradiction decisions (`output_tokens: 0`) | **Live-verified** (312 ms, ₹0.0016) |
| 7 | **Document AI** | `POST /doc-ai/v1/job/parse` (`sarvam-vision-v1`) | Handwritten/printed Hindi & English recipe page OCR | **Live-verified** (4.95 s, ₹0.50/page) |
| 8 | **Sarvam Dictate** | `POST /v2/dictate` (`dictate-v1-2026-11-11`) | Voice journal cleanup keeping raw `transcript` + cleaned `text` | **Live-verified** (1.31 s, ₹0.0473) |

> See [SARVAM_INTEGRATIONS.md](SARVAM_INTEGRATIONS.md) for the full 11-product official API research matrix (including Studio-only products not wired via REST).

---

## Architecture

```mermaid
flowchart LR
    U[User · Mobile / Desktop PWA] -->|Local / Guest| IDB[(IndexedDB)]
    U -->|HTTPS + Bearer JWT| API[server.py HTTP API]
    API --> SVC[BolPotliService]
    SVC --> DB[(SQLite / Postgres RLS)]
    SVC --> STORE[(Local Blobs / Private Buckets)]
    SVC --> GUARD[Consent + Budget + Cache Guards]
    GUARD --> S1[Saaras v4 STT]
    GUARD --> S2[Sarvam 105B]
    GUARD --> S3[Token Factory Embeddings]
    GUARD --> S4[Sarvam Prism]
    GUARD --> S5[Document AI]
    GUARD --> S6[Dictate]
    GUARD --> S7[Bulbul TTS / Translate]
```

### Grounded Ask Request Flow

```mermaid
sequenceDiagram
    participant U as User
    participant A as POST /v1/ask
    participant H as Hybrid Ranker
    participant P as Prism / Query-Aware Check
    participant L as Sarvam 105B (optional)
    U->>A: Query (+ optional conversation_context)
    A->>H: Owner-filtered lexical + follow-up + optional embeddings
    H-->>A: Ranked authorised segments
    A->>P: Query-aware entity/unit/context check (or live Prism)
    P-->>A: sufficient | ambiguous | contradictory | insufficient
    opt BOLPOTLI_ENABLE_ASK_GENERATION=1 & consent
        A->>L: <untrusted_evidence> prompt (reasoning_effort="none")
        L-->>A: Generated answer
        A->>A: validate_generated_answer() (numbers & negations)
    end
    A-->>U: Answer + source citations + original audio playback
```

---

## Privacy, Consent, Authentication & RLS

- **No Automatic Paid Calls:** Loading, refreshing, recording, saving, playing, and deleting make **0** Sarvam API calls. Paid endpoints require explicit user consent and pass through atomic budget reservation (`BOLPOTLI_DAILY_BUDGET_INR`).
- **Untrusted Evidence Defense:** Retrieved transcripts and scanned OCR pages are wrapped in `<untrusted_evidence>` blocks and escaped before entering Sarvam 105B prompts.
- **Database Isolation:** Cloud mode connects under restricted role `bolpotli_app` (`NOINHERIT`, no `BYPASSRLS`). Every query sets transaction-scoped owner identity.
- **Deletion Durability:** Logical deletion and durable cleanup jobs (`deletion_jobs`) commit atomically in the same transaction; a restricted worker role cleans up cloud objects independently.
- **Cache Hygiene:** Ask generation cache keys include `owner_id`, `memory_id`, `segment_id`, `source_type`, `transcript_revision`, and content SHA-256 — editing a follow-up answer, editing a scanned document, or deleting a source memory invalidates cached answers immediately. Logout clears `askConvContext`.

---

## Key Design Choices

- **Zero-framework Python backend (`server.py` + `bolpotli/`):** Standard-library HTTP server keeps local mode instant, auditable, and free of heavy dependency chains.
- **Explicit consent & zero automatic paid calls:** Opening, refreshing, recording, saving, playing, and deleting make **0** Sarvam API calls. Every chargeable endpoint reserves against `BOLPOTLI_DAILY_BUDGET_INR` atomically before network I/O.
- **Evidence-first, never hallucinate:** Every extracted step, search hit, and follow-up answer links back to an immutable audio timestamp or scanned document (with `start_ms=null` / `end_ms=null` so audio timestamps are never fabricated).
- **Query-aware contradiction detection:** Compares quantities only when referring to the same queried entity, compatible unit, and same recipe context — separating self-corrections (`"wait no"`), different recipes (`ambiguous`), and genuine same-recipe conflicts (`contradictory`).
- **Untrusted evidence defense:** Transcripts and OCR text are escaped and wrapped in `<untrusted_evidence>` blocks before optional Sarvam 105B synthesis (`reasoning_effort: "none"`), then verified by deterministic number/negation checks (`validate_generated_answer()`).
- **Three-mode storage with least-privilege RLS:** Local SQLite, browser-only IndexedDB Guest mode, and Supabase PostgreSQL cloud mode running as restricted `bolpotli_app` (`NOINHERIT`, no `BYPASSRLS`) with transactional deletion outbox (`deletion_jobs`).
- **Safe default feature flags:** All 5 advanced integrations default to `0` (`off`) and process environment variables always override `.env` (`override=False`).

---

## Local Development & Environment Setup

Requires **Python 3.10+** (standard library only for local mode).

```bash
git clone https://github.com/pranav172/BolPotli.git
cd BolPotli
python server.py
```

Open **http://127.0.0.1:8765**.

### Optional Feature Flags (All Default to `off`)

Process environment variables always take precedence over `.env` defaults (`override=False`).

| Environment Variable | Default | Enables |
| :--- | :---: | :--- |
| `BOLPOTLI_ENABLE_EMBEDDINGS` | `0` | Token Factory semantic search (`embeddinggemma-2`) |
| `BOLPOTLI_ENABLE_PRISM` | `0` | Live Sarvam Prism sufficiency/contradiction calls |
| `BOLPOTLI_ENABLE_DOCUMENT_AI` | `0` | Document AI page scanning (`POST /v1/documents/scan`) |
| `BOLPOTLI_ENABLE_DICTATE` | `0` | Sarvam Dictate voice journal cleanup (`POST /v1/dictate`) |
| `BOLPOTLI_ENABLE_ASK_GENERATION` | `0` | Optional Sarvam 105B grounded synthesis inside `/v1/ask` |

For cloud mode (Supabase), install `requirements-cloud.txt` and configure variables listed in `.env.example`.

### Install as a PWA

- **Android (Chrome / Edge):** Tap the browser menu → **Install app** / **Add to Home screen**.
- **iOS (Safari):** Tap **Share** → **Add to Home Screen**.
- **Desktop (Chrome / Edge):** Click the install icon in the address bar.

---

## Evaluation Results & Honest Limitations

Run all offline checks (zero paid API calls):

```bash
python -m unittest discover -s tests -p "test_*.py"
python evals/run_eval.py
python evals/retrieval_eval_50.py
python evals/retrieval_holdout_eval.py
```

| Suite | Result |
| :--- | :--- |
| Unit & HTTP regression tests | **131 ran · 129 passed · 0 failed · 2 skipped** (live PG tests require `TEST_DATABASE_URL`) |
| Core evaluation (`evals/run_eval.py`) | **30 / 30 passed** |
| 50-case retrieval benchmark | **Recall@5 `1.000` (40/40) · MRR `0.955` · Abstention `1.000` (10/10) · 0 leaks · 0 citation/timestamp errors** |
| Unseen holdout eval | **PASS (`positive=5/5`, `abstention=3/3`, `leaks=0`, `contradiction_detected=True`)** |
| Mobile overflow sweep (`320×568` → `1440×900`) | **0 px horizontal overflow** across all 7 viewports |

**Known limitations:**
- **Mayura / Translate** has unit/mock coverage but has not yet been live-verified in this pass.
- **Disposable local PostgreSQL 18 script** (`scripts/verify_pg18_disposable.py`) is committed and reproducible; `initdb.exe` timed out inside the Windows sandbox environment, so run it directly on your local machine before cloud migrations.
- **Screen-reader / axe-core audit:** Manual NVDA / TalkBack / VoiceOver testing is still recommended before public launch.

---

## Roadmap

- Persistent SQLite/PostgreSQL backing for Ask generation cache & document job metadata (currently in-memory + `audit_events` fallback).
- Live end-to-end verification of Translate (`sarvam-translate:v1` / `mayura:v1`) across all 11 supported languages.
- Automated `axe-core` accessibility CI check and family share-link expiration controls.

---

## Contributing

1. Fork the repository and create a feature branch (`git checkout -b feat/your-improvement`).
2. Keep local mode dependency-free (Python standard library) and never commit `.env`, API keys, or personal recordings.
3. Run the unit tests and all three eval harnesses before opening a pull request.
