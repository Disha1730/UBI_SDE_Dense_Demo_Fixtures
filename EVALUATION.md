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

`python scripts/evaluate.py`, models `gemini-3.5-flash-lite` and `gemini-embedding-2`, free tier. Raw table with
inputs, expected and observed values: [EVALUATION_RESULTS.md](EVALUATION_RESULTS.md).

**Last full run: 12 of 13 passed.** Passing: selectable, scanned and two-page handwritten invoices; 173-row
register; Juniper suppliers; Meridian seller against manufacturer with separate citations; honest refusal; cache
miss, hit, miss after a new document; querying during processing with duplicate upload; damaged PDF; transient
error retry; denied client links.

**The failure: Cedar deadline.** The answer gave 14 days and cited page 13 but never showed the 30-day rule it
overrides. There were two causes:
1. Retrieval did not fetch the 30-day clause, because the question does not use its wording. Fixed by following
   "overrides/amends Section N" references.
2. The model then received it and still left it out. A prompt instruction did not change that, so the server now
   adds the overridden clause to the citations and to "Passages differ" itself.

After the fix, that one question was re-run against the real model on already indexed documents: 14 days, with
page 13, the notice and the page 1 (30-day) clause cited. The full suite was **not** re-run after this last change,
to save the daily quota.

### Other failures seen in real-model runs

| Seen | Status |
|---|---|
| `gemini-flash-latest` timed out after 90 s | default changed to `gemini-3.5-flash-lite` (about 3 s) |
| Indexing hit 100 embeddings/minute and 1,000/day limits | one embedding per clause or row group (788 to 259 for text fixtures), item-based rate limiter, clear message on daily quota |
| Zigzag scribble transcribed as "WW" | prompt tightened; flagged illegible on the next run |
| Rotated JPEG: "hold for review" read as "hold for progressive view", marked high confidence | read correctly on the next run; **not fixed**, model output varies |

The rotated JPEG and `timber_invoice_handwritten_page.png` are page 1 of a two-page invoice, so "total not found"
on them is correct.

## Limitations to address next

1. **Unflagged misreads.** The model's own confidence did not catch the handwriting error above. Next: transcribe
   handwritten regions a second time and flag any disagreement.
2. Ingestion and chat share one model rate budget, so a large batch slows answers. Next: a shared token bucket with
   a reserved share for interactive queries, and a circuit breaker for provider outages.
3. Override detection relies on wording such as "overrides Section 01"; an amendment phrased differently is left to
   the model.
