# BolPotli · बोलपोटली

**Keep the way they say it.** — *उनकी आवाज़, आपके पास।*

An open-source, privacy-first multilingual voice archive for family recipes, memories, and everyday know-how. Built with [Sarvam AI](https://www.sarvam.ai/) for the **#SarvamYearEndHackathon** (25–29 December 2026).

> A mother describes her tempering by sound. A father explains the trick to fixing a stuck drawer. A friend records the story behind an old nickname. Keep the recording, make it easy to find, and let every useful instruction lead back to the person who said it.

**Core promise:** Ask *"माँ ने जीरा कब डालने को कहा था?"* — find the exact part of a saved recording and hear the **actual person** answer. If the recording never says when, admit that honestly and offer a single follow-up question.

---

## Status — Day 1 (25 Dec 2026)

| Layer | Status | Details |
|---|---|---|
| Local Day 1 capture & replay | Working | Record up to 25s or upload up to 30s / 6 MiB, native playback, download original |
| Sarvam Saaras v4 REST adapter | Wired & unit-tested | Server-side multipart POST to `/speech-to-text` with `timestamp_granularity=word` |
| Timed phrase links | Wired & unit-tested | Groups valid word timings into clickable phrases that seek the original audio |
| Offline unit test suite | Passing (8/8) | `python -m unittest -v` (mocked provider + HTTP guard checks) |
| Live Saaras API verification | Pending local run | Requires user-supplied key at the hidden terminal prompt |
| Cloud persistence, 105B recipes, search | Planned (Days 2–5) | See [Roadmap](#roadmap-5-day-hackathon) |

> **Honesty note:** No synthetic voice cloning, no fabricated answers, no mock results disguised as live API calls. This repository documents what is actually running vs. what is planned.

---

## Quick Start (Day 1)

Requires **Python 3.10+** (standard library only — no `pip install` or `npm install` needed).

```bash
git clone https://github.com/pranav172/BolPotli.git
cd BolPotli
python -m unittest -v
python server.py
```

> On Windows, use `python` (or `py -3` if the Python launcher is configured).

1. Paste your Sarvam API key at the **hidden terminal prompt** (no characters appear while typing). Press **Enter** with no key to run in **offline mode** (recording, playback, and manual notes only). Alternatively, set `SARVAM_API_KEY` in your local shell environment — never commit it to Git.
2. Open **http://127.0.0.1:8765** in a desktop browser (Chrome or Edge).
3. Record a 10–15 second clip (or choose a short WAV, MP3, WebM, Ogg, AAC, or M4A file). Example Hindi test script:
   > *"पहले तेल गरम करो। फिर जीरा डालो। जब जीरा चटकने लगे, तब आँच धीमी कर दो।"*
4. Replay and download the original audio.
5. Tick the consent checkbox and click **Transcribe with Saaras**.
6. Click any timed phrase button to jump near that point in the original recording. Edit or download the text separately.

### Security rules for local testing
- `server.py` binds to loopback (`127.0.0.1:8765`) only — do **not** expose it publicly.
- The API key stays strictly on the server; it is never sent to the browser or written to disk.
- Reloading or closing the tab clears the temporary in-memory clip — download a copy to keep it.
- Never commit `.wav`, `.mp3`, `.m4a`, `.webm`, personal transcripts, or `.env` files (`.gitignore` blocks them).

---

## What It Does Today (Day 1 Architecture)

```text
Browser (index.html)                          Local Python Server (server.py)
┌──────────────────────────────────┐          ┌──────────────────────────────────┐
│ • MediaRecorder (≤25s) / File    │          │ • Loopback only (127.0.0.1:8765) │
│ • Native <audio> player          │─GET /───▶│ • Host / Origin / X-BolPotli     │
│ • Explicit consent checkbox      │          │   CSRF guards                    │
│ • POST /transcribe (≤6 MiB)      │─POST────▶│ • Validates MIME & size          │
│ • Renders text safely (no XSS)   │          │ • Single-flight lock (429 busy)  │
│ • Phrase seek (start - 0.18s)    │◀─JSON────│ • Multipart POST to Sarvam       │
│ • Editable text + .txt export    │          │   Saaras v4 (timestamp=word)     │
└──────────────────────────────────┘          └────────────────┬─────────────────┘
                                                               │ api-subscription-key
                                                               ▼
                                              https://api.sarvam.ai/speech-to-text
```

### Key Day 1 files
- [`server.py`](server.py) — Zero-dependency HTTP server, Sarvam Saaras v4 multipart client, strict word-timing validation (`phrases()`), and security headers (`Cache-Control: no-store`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
- [`index.html`](index.html) — Single accessible page with keyboard skip link, `role="status"` live announcements, 20-second recording warning, consent gate, phrase seek buttons, editable transcript (`dir="auto"`), and offline export.
- [`test_day1.py`](test_day1.py) — Offline unit tests for phrase grouping, untimed/malformed responses, multipart assembly, mocked provider calls, HTML accessibility invariants, and HTTP origin/key/MIME/429 guards.
- [`.github/workflows/check.yml`](.github/workflows/check.yml) — CI pipeline running Python unit tests, syntax compilation, and inline JS validation via `node --check`.
- [`docs/progress.md`](docs/progress.md) — Public-safe build log updated after each slice.

---

## System Design (Target Architecture)

### 1. Capture State Machine
Recording, durable persistence, and AI enrichment have **separate states**. A failed transcription never marks the original recording as failed.

```mermaid
flowchart TD
  A["Ready"] --> B["Request permission"]
  B --> C["Recording"]
  B --> D["Choose file or type"]
  C --> E["Finalize local draft"]
  D --> E
  E --> F["Listen and review"]
  F --> G["Save original"]
  G --> H["Verify durable storage"]
  H --> I["Optional transcription"]
  I --> J["Review derived content"]
  I --> K["Keep original and retry"]
  G --> L["Keep local draft"]
  L --> G
```

### 2. Evidence-Linked Agent Flow
Every structured step or search result points to **immutable word/phrase IDs** inside a specific transcript revision — never guessed timestamps or fabricated facts.

```mermaid
flowchart TD
  A["Permission and source"] --> B["Saaras transcript with word IDs"]
  B --> C["Choose memory type"]
  C --> D["Draft fields with evidence IDs"]
  D --> E{"Source checks pass?"}
  E -->|No| F["Show transcript for review"]
  E -->|Yes| G["Build linked memory"]
  G --> H{"Important gap?"}
  H -->|Yes| I["Offer one question"]
  I --> J["Attach optional new clip"]
  H -->|No| K["Save draft"]
  J --> K
```

### 3. Production Architecture & Upgrade Path
The Day 1 starter stays runnable until the upgraded build passes the same acceptance tests.

```mermaid
flowchart TD
  A["Accessible web app (Next.js + TS)"] --> B["FastAPI + Access Policy"]
  B --> C[("Postgres (revisions, jobs, grants)")]
  B --> D["Private object storage (originals)"]
  B --> E["Job outbox"]
  E --> F["Worker (FOR UPDATE SKIP LOCKED)"]
  F --> G["Sarvam adapters"]
  F --> H["Evidence validator"]
  H --> C
  B --> I["Authorised range playback"]
  I --> D
```

### 4. Core Data Model (Planned)
| Store | Purpose | Key Invariant |
|---|---|---|
| `households`, `memberships` | Scoped identity | Membership alone never exposes private memories |
| `memories` | Title, speaker label, kind, revision | Private by default; optimistic concurrency |
| `assets` | Original audio & optional proxies | Immutable originals stored outside the DB |
| `consent_events` | Record / process / share / demo | Distinct opt-ins with revocation timestamps |
| `transcripts`, `words` | Raw & edited text, token IDs, ms | Nullable timings; raw revision always kept |
| `derivatives`, `anchors` | Recipes, stories, evidence spans | Marked stale when source revision changes |
| `questions`, `replies` | Optional follow-up clips | New answers stored as separate sources |
| `grants`, `invitations` | Read-only sharing with expiry | Checked on read and media issuance; deny by default |
| `jobs`, `outbox` | Async enrichment & cleanup | Unique idempotency key per revision/model |
| `usage`, `audit` | Cost & operational telemetry | No raw transcripts, stories, or signed URLs |

### 5. Planned HTTP Surface
- `POST /v1/memories` — Create a draft memory with revision
- `POST /v1/memories/{id}/uploads` & `POST /v1/uploads/{id}/finalize` — Scoped upload with integrity verification
- `POST /v1/memories/{id}/transcriptions` — Opt-in async job (`202`)
- `GET /v1/assets/{id}/play` — Authorised range-capable audio stream
- `POST /v1/memories/{id}/organise` — Evidence-linked draft fields (recipe / skill / story / plain)
- `POST /v1/search` — Permission-filtered, source-linked search with honest abstention
- `POST /v1/memories/{id}/followups` — Save one optional question
- `POST /v1/memories/{id}/grants` & `DELETE /v1/grants/{id}` — Controlled sharing & revocation
- `POST /v1/memories/{id}/export` & `DELETE /v1/memories/{id}` — Portable export & tombstoned deletion

---

## Sarvam AI Integration Plan

Only products with a verified, real code path and test are claimed at submission.

| Product | Role in BolPotli | Target Day |
|---|---|---|
| **Saaras v4** | Speech-to-text with word-level timings (`timestamp_granularity=word`) | **Day 1 (wired)** |
| **Sarvam 105B** | Evidence-linked recipe/memory structuring; preserves vague measures (*"थोड़ा"*, *"अंदाज़ से"*) & omits missing facts | Day 2 |
| **Sarvam Prism** | Optional routing (recipe vs. skill vs. story vs. message / clarify vs. stop); user override always wins | Day 3 |
| **Mayura / Sarvam Translate** | Cross-language search (e.g., English query → Hindi phrase) with protected names & units | Day 3 |
| **Bulbul v4 Flash** | Reads an optional follow-up prompt in a clearly labelled assistant voice (never impersonates the speaker) | Day 3 |
| **Document AI** | Optional printed recipe card OCR compared against the spoken version | Day 4 (if stable) |

### Cost Control Notes
Approximate per-memory budget (3 min audio, one pass, before taxes/retries — verify actual debits in dashboard):
- Saaras: ~₹1.47 · 105B: ~₹0.06 · Prism: ~₹0.006 · Translate (600 chars): ~₹1.20 · Bulbul Flash (150 chars): ~₹0.30 → **~₹3.04 per memory**
- A 25-second Day 1 STT test is roughly **₹0.20**. Replaying saved audio never invokes STT or TTS again.

---

## Design System & Accessibility

BolPotli is designed like a **quiet family notebook** and targets **WCAG 2.2 AA** as a release condition:

- **Palette (light / dark tested pairs):** Paper `#FAF5E9` / `#191822`, Surface `#FFFDF7` / `#242330`, Ink `#221F38` / `#FFF4DC`, Action `#302B57` / `#D7CCFF`, Record `#953919` / `#FFB899`, Focus `#00645E` / `#75EFE2`.
- **Typography:** Editorial serif headings (`Source Serif 4` / `Georgia`), system sans UI, generous line height for Indic scripts (`Noto Sans Devanagari` fallback), `dir="auto"` and `lang` attributes on transcripts.
- **Touch & zoom:** 48×48 CSS px minimum targets, no hidden critical text, works with reduced motion and `forced-colors`.
- **Screen readers:** Native buttons/audio/landmarks, skip link, mounted `role="status"` announcements, silent visual timer with 20s warning, zero auto-playing media.
- **No dark patterns:** No voice cloning, no emotion scoring, no social feeds, no invented quotes.

---

## Roadmap (5-Day Hackathon)

- [x] **Day 1 (25 Dec) — Started:** Local capture, playback, download, Saaras v4 adapter, timed phrase links, unit tests, CI, open-source README. *(Pending: live API call verification with rotated key.)*
- [ ] **Day 2 (26 Dec) — First Recipe:** Durable local/cloud save, transcript revisions & word IDs, Sarvam 105B recipe structuring with evidence IDs, plain story fallback.
- [ ] **Day 3 (27 Dec) — Find the Voice:** Permission-filtered search, English ↔ Hindi retrieval, honest abstention (*"Salt isn't mentioned"*), optional follow-up question + Bulbul voice prompt, public sample demo.
- [ ] **Day 4 (28 Dec) — Trust & Accessibility:** Failure recovery matrix (402/429/5xx, interrupted uploads, offline drafts), screen-reader walkthrough, evaluation harness (`evals/cases.jsonl`), optional read-only sharing with revocation.
- [ ] **Day 5 (29 Dec) — Release:** Clean-clone verification, 90-second captioned demo video, real metrics table, final submission.

---

## Privacy & Safety Commitments

- **Consent first:** Recording, cloud transcription, saving, sharing, and demo inclusion are separate explicit choices.
- **Original always wins:** Failed AI calls, bad timings, or edited text never overwrite or delete the original audio.
- **Honest abstention:** If a detail isn't in the recording, BolPotli says so instead of inventing quantities, dates, or medical/food-safety advice.
- **License boundary:** The [MIT License](LICENSE) covers **only the source code** in this repository. It never grants any rights over anyone's private voice recordings, photos, or transcripts.

---

## Running Checks

```bash
python -m unittest -v
python -m py_compile server.py test_day1.py
```

See [`.github/workflows/check.yml`](.github/workflows/check.yml) for the exact CI checks executed on every push and pull request.

---

## Reference Links

- [Sarvam Saaras REST API](https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/rest-api)
- [Sarvam Word-Level Timestamps](https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/how-to/word-level-timestamps)
- [Sarvam Batch STT](https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/batch-api)
- [Sarvam Chat Completions](https://docs.sarvam.ai/api/token-factory/chat-completions) · [Sarvam Prism](https://docs.sarvam.ai/api/token-factory/models/sarvam-prism)
- [Sarvam Bulbul TTS](https://docs.sarvam.ai/api/api-guides-tutorials/text-to-speech/rest-api) · [Translate](https://docs.sarvam.ai/api-reference/text/translate-text)
- [WCAG 2.2 Quick Reference](https://www.w3.org/WAI/WCAG22/quickref/)

---

**Owner:** Pranav Raj · **License:** [MIT](LICENSE) (code only) · **Repo:** [github.com/pranav172/BolPotli](https://github.com/pranav172/BolPotli)
