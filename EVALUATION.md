# Evaluation and implementation note

## Implementation decisions

- **Extraction.** Route per page. Text-layer pages are parsed locally (exact text and boxes, no cost); scanned,
  photographed and handwritten pages go to a vision model. Both produce the same line format, so tables, anchors and
  validation share one code path. Line items are parsed by code; the model only reads header fields and party roles,
  and each value is checked against the line it cites.
- **Search.** Clause and row chunks, keyword plus embedding ranking, parent-section context. An answer survives only
  if the server can find its quotes in the retrieved text.
- **Failure handling.** Leased jobs in Postgres, three attempts per stage, transient and permanent errors separated,
  finished pages reused, partial indexes rolled back.

## Automated checks (`python -m pytest -q`)

Real Postgres, **fake model**. These check the system's logic, not model accuracy.

| # | Check | Input | Expected | Observed |
|---|---|---|---|---|
| 1 | Isolation | Other firm, unassigned accountant, other client's user on every scoped endpoint | 404 (401 signed out) | Pass |
| 2 | Deduplication | Same bytes under another name; same name with other bytes | one record; two records | Pass |
| 3 | Damaged file | `corrupted_invoice_expected_failure.pdf` beside a good one | Failed at extraction, 1 attempt; other Ready | Pass |
| 4 | Retry without duplicates | One-off indexing fault | no partial chunks; Ready; no duplicate rows | Pass |
| 5 | Retry limit and resume | Model fails three times, then manual retry | Failed after 3; Ready after retry | Pass |
| 6 | Restart recovery | Job claimed, lease expires, stale worker returns | reclaimed once; no second publish | Pass |
| 7 | Fairness | Busy firm with 4 jobs, quiet firm with 1 | one running job each | Pass |
| 8 | Reuse and freshness | Repeat question, then add a document | miss, hit, miss with new index version | Pass |
| 9 | Refusal and scope | Unsupported question; same question in another firm | "Not found", no citations | Pass |
| 10 | Text invoice | `01_text_invoice.pdf` | 3 exact rows, total 11,890.00, anchored | Pass |
| 11 | Dense tables | steel invoice; GST register | 30 rows; 173 rows | Pass |

Failures found while building, now fixed and covered: totals lines were parsed as invoice rows (check 10), and the
simulated indexing fault deadlocked the worker against its own row lock (check 4).

## End-to-end checks with the real model

**Not yet run.** They need a Gemini API key. `python scripts/evaluate.py` runs 13 checks (extraction of selectable,
scanned and handwritten files, the three example questions, refusal, cache, background processing, damaged file,
retry, access) and writes observed results to `EVALUATION_RESULTS.md`.

## Limitation to address next

Ingestion and chat share one model rate budget, so a large batch slows answers. Next: a shared token bucket with a
reserved share for interactive queries, and a circuit breaker that pauses vision jobs during provider outages.
