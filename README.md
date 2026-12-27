# BolPotli · बोलपोटली

**Keep the way they say it.** — *उनकी आवाज़, आपके पास।*

An open-source, privacy-first multilingual voice archive for family recipes, memories, and everyday know-how. Built with [Sarvam AI](https://www.sarvam.ai/) for the **#SarvamYearEndHackathon** (25–29 December 2026).

> A mother describes her tempering by sound. A father explains the trick to fixing a stuck drawer. A friend records the story behind an old nickname. Keep the recording, make it easy to find, and let every useful instruction lead back to the person who said it.

**Core promise:** Ask *"माँ ने जीरा कब डालने को कहा था?"* — find the exact part of a saved recording and hear the **actual person** answer. If the recording never says when, admit that honestly and offer a single follow-up question.

---

## Current Status (`v0.8.0` — Day 3 Local, Uncommitted)

| Layer | Status | Verified Proof |
|---|---|---|
| Local capture & replay (≤25s mic / ≤30s upload) | Working | Day 1 `POST /transcribe`, live waveform, `autoGainControl`, low-mic warning |
| Durable private archive & immutable originals | Working | SQLite (`data/bolpotli.db`) + SHA-256 verified blob store (`data/blobs/`) |
| Transcript revisions & optimistic concurrency | Working | Raw revision preserved; stale `expected_revision` returns `409 Conflict` |
| Single-call Agent Coordinator (`bolpotli/coordinator.py`) | Working | 7 typed tools, **Sarvam 105B** single-call extract (`ORGANISE_v4`), clause segmentation, strict local span + semantic validation, offline fallback |
| Grounded English / Hindi / Romanized Hindi search | Working | Zero-cost search bar returning `SUPPORTED`, `AMBIGUOUS`, or `ABSENT` + `Play from <timestamp>` (`include_samples=false` default) |
| Follow-up workflow (`Record answer` / `Skip` / `Answer later`) | Working | Max 1 question at a time, neutral English fallback, separate answer recording, persisted in SQLite, none for stories/messages |
| Language capability registry (`bolpotli/languages.py`) | Working | 11 Sarvam languages (`GET /v1/languages`), recording language selector (`Auto-detect` default), honest live verification flags |
| Translation tab (`POST /v1/memories/{id}/translate`) | Mock-tested | `sarvam-translate:v1` / `mayura:v1`, explicit consent, single batched call, SQLite `translations` cache, stale invalidation & purge on delete |
| Spoken follow-ups (`POST /v1/assistant/speak`) | Mock-tested | `bulbul:v4-flash`, explicit click only, AI assistant voice label, SQLite `tts_cache`, replay & purge on delete |
| Custom player controls | Working | Speed `0.75× / 1× / 1.25× / 1.5×`, `+6 dB / +12 dB` boost with `DynamicsCompressorNode`, inline rename/speaker/kind |
| API cost controls | Working | Persistent `stt_cache`, `ai_cache`, `translations`, `tts_cache`, `X-Idempotency-Key`, in-flight locking, atomic `BOLPOTLI_DAILY_BUDGET_INR` reservation |
| Automated tests | **82/82 (9 new storage/auth tests)** | `test_day1.py` + `tests/test_*.py` including `test_day3.py`, `test_storage_auth_privacy.py`, and Playwright E2E |
| Evaluation harness | **30/30 passed** | `evals/run_eval.py` against `evals/cases.jsonl` |
| Storage, Auth & Deletion | **Local/Guest/Cloud ready** | `bolpotli/auth.py`, `bolpotli/storage.py`, `supabase/migrations/*.sql`, `docs/PRIVACY_AND_STORAGE.md` (cloud not provisioned) |
| Live Saaras v4 call | **Verified (Day 1)** | Real 12s Hindi recording transcribed with word-timed phrases (`0:01`, `0:04`, `0:10`) |
| Live Sarvam 105B verification | **Verified (Day 2)** | `sarvam-105b` (`reasoning_effort: "none"`): HTTP `200`, `finish_reason: stop`, `0` reasoning tokens, `842` chars, **`969 ms`**, no fallback |
| Live Translate & Bulbul verification | Pending manual | Not yet called live; mocked-tested only |
| Screen-reader & axe-core audit | Pending manual | `axe-core` not installed; NVDA / TalkBack / VoiceOver walkthrough pending |

---

## Quick Start

Requires **Python 3.10+** (standard library only — zero `pip install` or `npm install` needed).

```bash
git clone https://github.com/pranav172/BolPotli.git
cd BolPotli

# Run all 20 unit & HTTP integration tests
python -m unittest test_day1.py tests/test_domain.py tests/test_http.py -v

# Run the 30-case evaluation harness
python evals/run_eval.py

# Start the local server (paste your Sarvam key at the hidden prompt, or press Enter for offline mode)
python server.py
```

Open **http://127.0.0.1:8765** in Chrome or Edge.

- **Try without recording:** Click **Try saved sample · Aloo chokha** or **Try saved sample · Train journey**, or switch to **Search** and ask `"When does the chilli go in?"` vs. `"How much salt?"` (honest abstention).
- **Try live transcription:** Record a 12–18s Hindi clip, replay/download the original, check the consent box, and click **Transcribe with Saaras**.
- **Save privately:** Fill in a title, speaker name, and kind, then click **Save to private library**. Your audio is SHA-256 verified and stored locally in `data/` (gitignored).

---

## Repository Structure

```text
BolPotli/
  server.py               # Local HTTP server (Day 1 /transcribe + full /v1/* API + HTTP 206 Range audio)
  index.html              # Accessible multi-view SPA (Record, Library, Search, Detail, Cook mode)
  bolpotli/
    config.py             # Limits, allowed MIME types, data directory & env helpers
    db.py                 # Thread-safe SQLite schema (memories, assets, revisions, grants, usage, audit)
    storage.py            # Private local blob store (SHA-256 verified, path-traversal protected)
    evidence.py           # Integer-ms word IDs, phrase spans, evidence validator, alias search, offline organiser
    sarvam.py             # Sarvam adapters: Saaras v4 STT, 105B chat, Translate/Mayura, Bulbul TTS
    sample.py             # Fictional clearly-labelled demo memories
    service.py            # Domain facade enforcing consent, revisions, abstention, grants & tombstones
  evals/
    cases.jsonl           # 30 evaluation cases (dev + regression)
    run_eval.py           # Offline evaluation scorer
  tests/
    test_domain.py        # Domain unit & security tests
    test_http.py          # HTTP lifecycle, Range playback & CSRF tests
  test_day1.py            # Preserved Day 1 tests
  docs/
    API.md                # Full local HTTP API reference
    progress.md           # Public-safe build log
  .github/workflows/
    check.yml             # CI: unit tests, HTTP tests, 30-case eval, py_compile, JS syntax check
```

---

## System Design

### Capture & Persistence State Machine
Recording, durable persistence, and AI enrichment are strictly decoupled. A failed transcription never loses or corrupts the original audio.

```mermaid
flowchart TD
  A["Ready"] --> B["Request permission"]
  B --> C["Recording (≤25s)"]
  B --> D["Choose file or type"]
  C --> E["Local clip ready"]
  D --> E
  E --> F["Save original (SHA-256)"]
  F --> G["Verify stored blob"]
  G --> H["Optional Saaras transcription (consent)"]
  H --> I["Word IDs (ms) & phrase links"]
  I --> J["Organise (105B / offline fallback)"]
  H --> K["Keep original & retry"]
```

### Evidence-Linked AI & Honest Abstention
Every structured step or search match references immutable `word_id` bounds inside a specific `transcript_version` and `asset_id`. Fabricated, out-of-bounds, cross-asset, or stale IDs are rejected locally.

```mermaid
flowchart TD
  A["Consent + Audio"] --> B["Saaras v4 word timings"]
  B --> C["Stable integer word IDs"]
  C --> D["Organise draft (105B or deterministic)"]
  D --> E{"Valid asset, rev & word bounds?"}
  E -->|No| F["Reject span & keep transcript"]
  E -->|Yes| G["Linked step + spoken measure"]
  G --> H{"Important fact missing (e.g. salt)?"}
  H -->|Yes| I["Abstain + offer one follow-up"]
  I --> J["Save answer as separate memory"]
  H -->|No| K["Save draft for review"]
```

---

## Sarvam AI Products Integrated

| Product | Module | Purpose |
|---|---|---|
| **Saaras v4** | `bolpotli/sarvam.py` (`transcribe_saaras`) | Speech-to-text with `timestamp_granularity=word` |
| **Sarvam 105B** | `bolpotli/sarvam.py` (`organise_with_105b`) | Evidence-linked recipe/memory structuring with strict local span validation |
| **Mayura / Translate** | `bolpotli/sarvam.py` (`translate_text`) | Short query/phrase translation helper |
| **Bulbul v4 Flash** | `bolpotli/sarvam.py` (`speak_prompt_bulbul`) | Optional assistant voice for reading follow-up prompts (never replaces speaker) |

---

## API Reference

See [`docs/API.md`](docs/API.md) for the complete endpoint table (`/mode`, `/transcribe`, `/v1/memories`, `/v1/assets/{id}/play` with HTTP `206` Range support, `/v1/search`, `/v1/followups`, `/v1/grants`, `/v1/invites`, `/v1/export`, and `/v1/usage`).

---

## Accessibility & Privacy

- **WCAG 2.2 AA design system:** Light & dark themes (`prefers-color-scheme`), 48×48 CSS px minimum targets, visible keyboard focus outlines, skip link, mounted `role="status"` live region, `dir="auto"` and `lang` attributes, `prefers-reduced-motion`, and `forced-colors` support.
- **No XSS / no secrets in browser:** Zero `innerHTML` usage across `index.html`; API key stays strictly on the server.
- **License boundary:** The [MIT License](LICENSE) covers **only the source code**. It never grants rights to anyone's private voice recordings, photos, or transcripts.

---

**Owner:** Pranav Raj · **License:** [MIT](LICENSE) (code only) · **Repo:** [github.com/pranav172/BolPotli](https://github.com/pranav172/BolPotli)
