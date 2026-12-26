# Sarvam 105B Structured Extraction Feedback (BolPotli)

**Project:** BolPotli · बोलपोटली (`https://github.com/pranav172/BolPotli`)  
**Request ID:** `20261226_01157d99-d488-4a31-bcb6-b87b3a5d3987`  
**Endpoint:** `POST https://api.sarvam.ai/v2/chat/completions`  
**Model:** `sarvam-105b`  
**Date:** 26 December 2026  

## Observed Behaviour

While extracting structured recipe steps (JSON with `source_phrase_ids`) from a short Hindi recipe transcript, sending `max_tokens: 2048`, `temperature: 0.1`, and `"reasoning_effort": null` returned **HTTP 200** with no usable output:

| Metric | Observed value |
|---|---|
| HTTP status | `200` |
| Input tokens | `415` |
| Completion tokens | `2,048` |
| Reasoning tokens | `2,047` |
| Visible content characters | `0` |
| `finish_reason` | `"length"` |
| Latency | `5,515 ms` |
| Request ID | `20261226_01157d99-d488-4a31-bcb6-b87b3a5d3987` |

## Why This Matters

Although reasoning sharing `max_tokens` is documented, returning HTTP 200 with `0` visible characters and `2,047 / 2,048` completion tokens spent on reasoning makes failures hard to diagnose and causes unexpected latency and token spend for structured extraction apps.

## Suggestions

1. **Separate reasoning token budget** (distinct from visible output `max_tokens`).
2. **Optional minimum visible-output token reservation** so JSON extraction cannot be starved by internal reasoning.
3. **Machine-readable warning field** when reasoning exhausts the completion budget (e.g. `reasoning_budget_exhausted`).
4. **Dedicated REST structured-extraction example** in the Sarvam 105B docs showing the exact wire JSON needed to disable reasoning on `/v2/chat/completions` (and confirming whether `"reasoning_effort": null` is honoured or ignored by the REST endpoint).
