# BolPotli Local HTTP API (`v0.5.0`)

All mutating endpoints (`POST`, `PATCH`, `DELETE`) enforce:
- `Host: 127.0.0.1:8765`
- `Origin: http://127.0.0.1:8765`
- `X-BolPotli: 1`

## Health & Day 1 Legacy
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Serves the accessible single-page app (`index.html`) |
| `GET` | `/mode` | Returns `{ "configured": bool, "version": "0.5.0" }` |
| `POST` | `/transcribe` | Day 1 direct Saaras v4 transcription (raw audio body, `≤6 MiB`) |

## Memories & Audio
| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/memories?kind=&samples=1` | List saved memories and labelled fictional samples |
| `POST` | `/v1/memories` | Create a memory (`title`, `speaker_label`, `kind`, `language`, `transcript_text`, `words`) |
| `GET` | `/v1/memories/{id}` | Full memory with asset, transcript, word IDs, derivative, follow-ups & grants |
| `PATCH` | `/v1/memories/{id}` | Update metadata with optional `expected_revision` (`409` on conflict) |
| `DELETE` | `/v1/memories/{id}` | Tombstone delete, revoke grants, purge derivatives, transcripts & audio blobs |
| `POST` | `/v1/memories/{id}/audio` | Attach immutable original audio (SHA-256 verified, `415`/`413` guards) |
| `GET` | `/v1/assets/{id}/play` | Authorised audio streaming with HTTP `206` Range support |
| `GET` | `/v1/memories/{id}/export` | Portable JSON export bundle (`bolpotli.export.v1`) |

## Transcription, Transcript Revisions & Organise
| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/memories/{id}/transcribe` | Opt-in Saaras v4 transcription (`consent: true` required → `403` otherwise) |
| `PATCH` | `/v1/memories/{id}/transcript` | Save edited transcript as a new revision (`expected_revision` required → `409` on stale) |
| `POST` | `/v1/memories/{id}/organise` | Evidence-linked draft (`use_live_llm: true` calls Sarvam 105B with safe offline fallback) |

## Search, Follow-Ups & Assistant Voice
| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/search` | Bilingual alias search returning `supported`, `ambiguous`, or `absent` |
| `POST` | `/v1/memories/{id}/followups` | Save one optional follow-up question |
| `POST` | `/v1/followups/{id}/answer` | Save follow-up answer as a **separate** memory (original untouched) |
| `POST` | `/v1/assistant/speak` | Optional Bulbul TTS for reading an assistant question (labelled stock voice) |

## Controlled Sharing & Usage
| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/memories/{id}/grants` | Create read-only invitation (stores SHA-256 token hash only) |
| `DELETE` | `/v1/grants/{id}` | Immediately revoke an invitation |
| `GET` | `/v1/invites/{token}` | Resolve valid invite (read-only view, `404` if revoked/expired/deleted) |
| `GET` | `/v1/usage` | View local estimated usage ledger (no transcripts or secrets) |
