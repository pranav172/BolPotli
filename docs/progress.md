# BolPotli Progress Log

## 2026-12-25 — Day 1 · Started (Local capture + Saaras transcription)

- **User-visible goal:** Record or select a short voice clip (up to 25s capture / 30s upload), play and download the original, opt in to Sarvam Saaras v4 transcription, and jump back to the original audio from word-timed phrase links.
- **Files added:**
  - `server.py` (loopback HTTP server, multipart Saaras REST adapter, phrase grouping from word timings)
  - `index.html` (accessible single-page recorder, native player, consent checkbox, phrase links, text edit/export)
  - `test_day1.py` (offline unit tests + mocked HTTP handler tests)
  - `README.md` (open-source overview, system design, architecture diagrams, setup, roadmap, privacy & API plan)
  - `.gitignore`, `.env.example`, `LICENSE` (MIT for code only)
  - `.github/workflows/check.yml` (CI for Python unit tests, compile check, and inline JS syntax check)
- **Automated checks:**
  - `python -m unittest -v`: **8 passed, 0 failed** (2.19s).
  - `python -m py_compile server.py test_day1.py`: to be verified in CI / before push.
- **Manual checks pending:**
  - Live Saaras API call with a rotated API key (user-only local terminal prompt).
  - Real microphone recording, playback, and phrase seeking in desktop Chrome/Edge.
  - Screen-reader verification (NVDA / TalkBack / VoiceOver).
- **API debit observed:** Not yet run live.
- **Blockers:** Rotate the API key that was shared in an image before running live calls.
- **Next action:** Push Day 1 open-source repo to `github.com/pranav172/BolPotli`, run a live local Hindi test clip, capture a 20–30s browser-only demo clip, and proceed to Day 2 (private persistence + recipe structuring with Sarvam 105B).
