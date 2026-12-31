# BolPotli Evaluation Summary

All evaluations run offline with zero paid API calls.

| Suite | Command | Result |
|---|---|---|
| Core agent & grounding evals | `python evals/run_eval.py` | **30/30 passed** |
| 50-case multilingual retrieval eval | `python evals/retrieval_eval_50.py` | Measured Recall@5, MRR, abstention, cross-owner isolation, citation & timestamp validity |
| Unit, security, storage, auth & Playwright suite | `python -m unittest discover -s tests -p "test_*.py" -v` | Covers Saaras, 105B (`reasoning_effort: "none"`), Translate, Bulbul, Embeddings, Prism, Doc AI, Dictate, transactional outbox, follow-up UX, guest IndexedDB, and 12 responsive viewports |

## What Still Requires Live Provider Evaluation

- Live `embeddinggemma-2` cosine similarity recall vs local keyword/alias baseline.
- Live `sarvam-prism` calibration accuracy across real handwritten/spoken contradictions.
- Live Document AI OCR character error rate on handwritten Indian recipe notebooks.
- Live Dictate cleanup quality on regional code-switched speech.
