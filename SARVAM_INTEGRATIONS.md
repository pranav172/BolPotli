# Sarvam AI Product Integrations Matrix — BolPotli

All endpoints, model IDs, and request/response contracts below are verified against official **docs.sarvam.ai** documentation. No endpoints or model names have been fabricated.

| # | Product | Official API / Endpoint | Model ID | Auth | Status in BolPotli | Source File |
|---:|---|---|---|---|---|---|
| 1 | **Saaras** | `POST /speech-to-text` | `saaras:v4` | `api-subscription-key` | **Implemented & Live-Verified** | `bolpotli/sarvam.py`, `server.py` |
| 2 | **Sarvam 105B** | `POST /v2/chat/completions` | `sarvam-105b` (`reasoning_effort: "none"`) / `sarvam-105b-conversations` | `api-subscription-key` | **Implemented & Live-Verified** | `bolpotli/sarvam.py`, `bolpotli/coordinator.py` |
| 3 | **Bulbul** | `POST /text-to-speech` | `bulbul:v4` (flash) | `api-subscription-key` | **Implemented & Tested (Mocked)** | `bolpotli/sarvam.py`, `bolpotli/service.py` |
| 4 | **Mayura / Sarvam Translate** | `POST /translate` | `mayura:v1` / `sarvam-translate:v1` | `api-subscription-key` | **Implemented & Tested (Mocked)** | `bolpotli/sarvam.py`, `bolpotli/service.py` |
| 5 | **Token Factory (Embeddings)** | `POST /v2/embeddings` | `embeddinggemma-2` (768-dim, unit-normalized) | `api-subscription-key` | **Implemented & Tested (Mocked, Opt-In)** | `bolpotli/intelligence.py` |
| 6 | **Sarvam Prism** | `POST /v2/systemone` | `sarvam-prism` | `api-subscription-key` | **Implemented & Tested (Mocked, Opt-In)** | `bolpotli/intelligence.py` |
| 7 | **Document AI** | `POST /doc-ai/v1/job/parse` → `GET /status` → `GET /results` | Document AI parse job | `api-subscription-key` | **Implemented & Tested (Mocked, Opt-In)** | `bolpotli/intelligence.py` |
| 8 | **Dictate** | `POST /v2/dictate` (`multipart/form-data`) | `dictate` (dated snapshots supported) | `api-subscription-key` | **Implemented & Tested (Mocked, Opt-In)** | `bolpotli/intelligence.py` |
| 9 | **Voice Agents (Samvaad)** | Studio / platform channel workflow | Platform-managed | Account access | **Documented (Studio Workflow)** — guided interview fallback uses Saaras + 105B + Bulbul and is *not* labelled as Voice Agents | `DEMO_SCRIPT.md` |
| 10 | **Content Studio** | Studio / multimedia workflow | Platform-managed | Account access | **Documented (Studio Workflow)** — intentionally does *not* clone family members' voices | `DEMO_SCRIPT.md` |
| 11 | **Indus Cowork** | Workspace / agentic teammate | Platform-managed | Account access | **Documented (Planned / Studio-Only)** — no public REST wrapper fabricated | `DEMO_SCRIPT.md` |

## Honest Integration Notes

- **Zero live paid calls** were made for the newly added P0/P1 adapters (`embeddinggemma-2`, `sarvam-prism`, Document AI, Dictate) during this branch build; all are covered by offline unit tests using exact documented REST contracts and deterministic fallbacks.
- **No automatic uploads:** Enabling Token Factory embeddings, Prism decisions, Document AI OCR, or Dictate Voice Journal requires explicit user consent and opt-in feature flags:
  - `BOLPOTLI_ENABLE_EMBEDDINGS=1`
  - `BOLPOTLI_ENABLE_PRISM=1`
  - `BOLPOTLI_ENABLE_DOCUMENT_AI=1`
  - `BOLPOTLI_ENABLE_DICTATE=1`
- **Privacy:** Embeddings are cached strictly per `(owner_id, content_hash, model, transcript_revision)` and invalidated whenever a transcript changes or memory is deleted. Document AI preserves the original document privately and never fabricates audio timestamps for pages.
