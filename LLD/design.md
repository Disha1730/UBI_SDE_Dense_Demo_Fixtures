# Practice Desk: low-level design

Code map: `app/routes/*` (API), `app/access.py` (boundaries), `app/worker.py` (jobs), `app/extraction/*`,
`app/indexing.py`, `app/search.py`, `app/answer.py`, `app/schema.sql` (schema).

## 1. Data model

```mermaid
erDiagram
  firms ||--o{ users : has
  firms ||--o{ workspaces : has
  workspaces ||--o{ assignments : grants
  users ||--o{ assignments : holds
  workspaces ||--o{ documents : contains
  documents ||--|| files : bytes
  documents ||--|| jobs : processed_by
  documents ||--o{ pages : transcribed
  documents ||--o| extractions : structured
  documents ||--o{ chunks : indexed
  workspaces ||--o{ chat_messages : records
  firms ||--o{ invites : issues
```

Key constraints: `users.email` unique; `documents (workspace_id, sha256)` unique; `jobs.document_id` unique;
`pages (document_id, page_no)` primary key. A user belongs to exactly one firm.

## 2. Access checks

| Role | Workspaces | Create clients, invite, assign |
|---|---|---|
| owner | all in own firm | yes (only owners invite admins) |
| admin | all in own firm | yes |
| accountant | assigned only | no |
| client | the one assigned | no |

1. `current_user` resolves the cookie to a session (only token hashes are stored).
2. `require_workspace` selects the workspace by `id AND firm_id AND (admin OR assignment)`; otherwise **404**.
3. `require_document` selects by `id AND workspace_id AND firm_id`; otherwise **404**.
4. Chunk and chat queries repeat the `firm_id` and `workspace_id` filters.
5. Non-GET requests need `X-Requested-With: practice-desk` (CSRF); cookies are HttpOnly, SameSite=Lax.

Signup always inserts a new firm. Joining needs a single-use invite token (hashed, 7-day expiry) bound to an email
and role. Invites are links handed over manually; there is no email service or address verification.

## 3. API contract

All under `/api`, JSON. Errors are `{"detail": "..."}`. `W` = `/api/workspaces/{workspace_id}`.

| Method and path | Body | Result |
|---|---|---|
| POST `/signup` | firm_name, name, email, password | session cookie |
| POST `/login`, `/logout` | email, password | cookie set / cleared |
| GET `/me` | | user, role, firm |
| GET `/invites/{token}`; POST `/invites/accept` | token, name, password | session cookie |
| GET/POST `/workspaces` | name | list / created |
| GET `/members`, GET `/ops` | | admin only |
| POST `/invites` | email, role, workspace_id? | `invite_path` |
| PUT/DELETE `/workspaces/{id}/assignments/{user_id}` | | ok |
| POST `W/documents` | multipart `files[]`, `simulate_fault?` | 202, per file `{document_id,status,duplicate}` or `{rejected}` |
| GET `W/documents`, `W/documents/{id}` | | status, stage, attempts, error |
| GET `W/documents/{id}/extraction`, `/export.json` | | see output contract |
| POST `W/documents/{id}/retry` | | only when Failed (else 409) |
| GET `W/documents/{id}/file` | | original bytes |
| GET `W/documents/{id}/pages/{n}/image?bbox=x0,y0,x1,y1` | | PNG with highlight |
| POST `W/ask` | question, document_id? | see below; 409 if that document is not Ready |
| GET `W/chat` | | caller's own history for this workspace |
| GET `/health` | | liveness with a database ping |

### Output contract: extraction
```json
{"document_id": "...", "status": "ready", "complete": true, "page_count": 1,
 "data": {"doc_type": "invoice",
   "fields": {"total": {"value": "11,890.00", "verified": true,
                        "source": {"page": 1, "bbox": [0.1,0.5,0.4,0.52], "anchor": "Amount due: INR 11,890.00", "line_id": "p1l20"}},
              "subtotal": null},
   "parties": [{"role": "seller", "name": "...", "gstin": null, "source": {}, "gstin_source": null}],
   "line_items": [{"description": "Dock labels", "quantity": "3", "unit_price": "1,240.00", "amount": "3,720.00", "source": {}}],
   "register_rows": [{"values": {}, "source": {}}]},
 "warnings": [{"code": "total_mismatch", "message": "...", "source": {}}],
 "pages": [{"page_no": 1, "method": "text-layer", "lines": [{"id": "p1l1", "text": "...", "bbox": [], "kind": "text"}]}]}
```
Values are strings exactly as printed. `null` means not present or unreadable; it is never replaced with 0.

### Output contract: answer
```json
{"question": "...", "answered": true, "answer": "...", "conflicts": null, "notice": null,
 "citations": [{"chunk_id": 7, "document_id": "...", "filename": "...", "page": 13,
                "section": "13. Schedule C > 13.2 Operative requirement",
                "quote": "...", "passage": "...", "context": "...", "bbox": []}],
 "cache": "hit", "index_version": 3, "retrieval_ms": 41, "documents_still_processing": 0}
```

## 4. Job states

```mermaid
stateDiagram-v2
  [*] --> queued : upload
  queued --> running : claim (lease 90 s)
  running --> running : extraction done, stage = indexing
  running --> done : published, document Ready
  running --> queued : transient error and attempts < 3
  running --> queued : lease expired and attempts < 3
  running --> failed : permanent error, or attempts = 3
  failed --> queued : user retry (same stage)
```

Document status mirrors the job: `queued`, `processing`, `ready`, `failed` with `failed_stage`.

- **Claim:** advisory lock, then the oldest eligible job from the least recently served firm that has nothing running.
- **Lease:** token plus expiry, renewed by heartbeat. Writes that publish results check the token under a row lock,
  so a stalled worker that wakes up cannot overwrite the new owner's work.
- **Retry limits:** 3 attempts per stage, backoff 15 s, 30 s. Model client retries are bounded too. No endless loop.
- **Restart:** queued jobs stay queued; running jobs are reclaimed when the lease expires (at most 90 s).

## 5. Deduplication and safe retry

| Case | Rule |
|---|---|
| Same bytes, same workspace | unique `(workspace_id, sha256)`: returns the existing document |
| Same name, different bytes | new document |
| Same bytes, other workspace | separate document (no cross-client sharing) |
| Retry after partial extraction | pages upserted by `(document_id, page_no)`; saved pages are not transcribed again |
| Retry after partial indexing | chunks deleted and reinserted inside the publishing transaction |

## 6. Extraction

| Page kind | Detection | Method |
|---|---|---|
| Clean text | text layer, no large image | PyMuPDF lines with exact boxes; XY-cut reading order (columns before rows) |
| Dense tables | `find_tables` | one line per row with header cells; lone cells under a wide table are kept as text, not rows |
| Scanned, photo, handwritten | < 40 characters, or images > 25% of the page, or ink annotations; all PNG/JPEG | vision model returns ordered blocks with boxes and confidence |

Then one model call reads header fields and party roles, citing line IDs. Code checks each value is on a line
(`verified`), drops GSTINs that are not printed, and runs arithmetic checks: row, page subtotal, subtotal, total,
register `taxable + tax = gross`. Handwritten, illegible and low-confidence lines become warnings.

## 7. Retrieval, citation mapping and cache

- **Chunks:** a paragraph or clause, or one table row written as `header: value`. Each keeps `section`
  (heading and subheading), page, and its source lines with boxes. Running headers and footers are indexed once.
- **Ranking:** full-text (`ts_rank_cd`, OR of terms) and cosine similarity fused by reciprocal rank; top 14, at most
  6 per document, identical boilerplate collapsed, plus party/GSTIN blocks of matched documents.
- **Embeddings:** one vector per clause or group of neighbouring rows (up to 1,200 characters), shared by its
  chunks. Keyword rank separates lines within a group. Indexing is limited to 85 texts per minute.
- **Cross-references:** when a hit says it overrides, amends or replaces "Section N" of the same document, the
  closest matching clauses of that section are added. If the answer cites the overriding clause, the server adds
  the overridden one to the citations and to `conflicts`.
- **Context:** neighbouring chunks of the same section, capped at 900 characters; prompt capped at 16,000.
- **Citations:** the model returns `chunk_id` and a quote. Quotes not found in that chunk are discarded; with none
  left the answer is "Not found in the indexed documents." The highlight box is the union of the chunk's lines that
  the quote touches.
- **Limit:** quote verification proves the passage exists, not that the answer's reasoning is right. Check the source.

**Cache** (retrieval and context assembly only):

| Part | Value |
|---|---|
| Key | firm, workspace, `index_version`, document filter, normalised question, embedding model, retrieval version |
| Limits | 256 entries, LRU, 10-minute TTL, per process |
| Invalidation | publishing a document bumps `index_version` in the same transaction; a changed filter, model or ranking version changes the key |
| Bypass | keyword-only (degraded) results are never stored |
| Visibility | every answer reports `cache: hit/miss`; looked up only after authorisation |

## 8. Upload to search

```mermaid
sequenceDiagram
  participant B as Browser
  participant A as API
  participant D as Postgres
  participant W as Worker
  participant M as Model
  B->>A: POST W/documents
  A->>A: require_workspace, type/size checks, sha256
  A->>D: insert document, file, job (one tx)
  A-->>B: 202 document_id (queued)
  W->>D: claim job (lease)
  loop each page not yet saved
    W->>M: transcribe (scanned pages only)
    W->>D: upsert page
  end
  W->>M: header fields and parties
  W->>D: save extraction, stage = indexing
  W->>M: embed chunks
  W->>D: tx: replace chunks, Ready, index_version + 1
  B->>A: POST W/ask
  A->>D: retrieve Ready chunks (cache key includes index_version)
  A->>M: question + evidence
  A->>A: verify quotes
  A-->>B: answer + citations
  B->>A: GET page image with bbox
```
