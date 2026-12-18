# Practice Desk: high-level design

## 1. System

```mermaid
flowchart LR
  U[Browser] -->|HTTPS, session cookie| API

  subgraph Firm boundary: every row carries firm_id
    subgraph Client boundary: every read also filters workspace_id
      API[API: auth + require_workspace]
      Q[(jobs)]
      W[Workers: extract, then index]
      DB[(Postgres: files, pages, extractions, chunks, chat)]
      C[[Evidence cache: keyed by firm, workspace, index version]]
    end
  end

  API -->|upload: store bytes + job| DB
  API --> Q
  W -->|claim: fair across firms, leased| Q
  W -->|read bytes, write pages and chunks| DB
  API -->|search Ready chunks| DB
  API <--> C
  W -.scanned pages, fields, embeddings.-> G[Gemini API]
  API -.query embedding, answer from evidence.-> G
```

The model provider is outside both boundaries. It receives one page image, one document's text, or the retrieved
passages of one workspace per call. No call mixes firms or clients, and no chat history is sent.

### Flows
- **Upload:** validate type, size and limits, hash, store bytes and a job in one transaction, return the ID (202).
- **Processing:** text-layer pages are parsed locally; scanned pages go to the vision model one page at a time.
- **Indexing:** chunk, embed, then publish chunks, `ready` status and the new index version in one transaction.
- **Chat:** authorise, retrieve from Ready documents of one workspace, assemble cited context, answer, verify quotes.

## 2. Prototype deployment

One container (API + UI + 1 worker thread) on Render free tier, Postgres on Neon free tier, Gemini free tier.
State lives only in Postgres, so a restart loses nothing but the evidence cache and in-memory rate counters.

## 3. Production-scale assumptions

These are planning assumptions, not measurements.

| Quantity | Assumption |
|---|---|
| Firms / accountants | 1,500 firms, 5,000 accountants |
| Peak-week daily active | 2,000 |
| Uploads | 30 documents per active user per day = 60,000/day |
| Pages | 3 per document = 180,000/day, 40% needing vision = 72,000/day |
| Arrival peak | 8 working hours, 3x burst: about 19 pages/s, of which 7.5 vision pages/s |
| Queries | 40 per active user per day = 80,000/day; peak about 15/s |
| Storage | 300 KB per document = 18 GB/day; 80 chunks per document = 4.8 M chunks/day |

## 4. What scales separately

| Component | Scales on | Production choice | Prototype |
|---|---|---|---|
| API | request rate | stateless replicas behind a load balancer | 1 process |
| Text extraction workers | CPU | autoscaled pool | shared thread |
| Vision workers | in-flight model calls (about 60 at 8 s per page) | own queue and pool, concurrency set by provider quota | shared thread |
| Indexing workers | embedding batches | own pool | shared thread |
| Queue | jobs/s | SQS or similar with one group per firm; Postgres `SKIP LOCKED` is fine to a few hundred jobs/s | Postgres table |
| Files | bytes | object storage, DB keeps keys | `bytea` |
| Search | chunk count | `pgvector` HNSW + full text, partitioned by firm; dedicated engine only if recall or latency requires it | exact scan in Python |
| Cache | query rate | Redis, same key | in-process LRU |

## 5. Detecting trouble

| Signal | Source | Alert when |
|---|---|---|
| Queue depth and **age of oldest queued job**, global and per firm | `jobs` (`GET /api/ops` shows the firm's own) | age > 5 min |
| Arrival rate vs completion rate | job timestamps | completion lags for 10 min |
| Attempts per job, failures by stage | `jobs.stage`, `documents.failed_stage` | failure rate > 2% |
| Lease expiries (worker crashes) | reclaim query | any sustained rate |
| Query latency p95, split into retrieval and model | `retrieval_ms`, request logs | retrieval > 500 ms, total > 8 s |
| Cache hit ratio | `cache` field | sharp drop |
| Model 429/5xx/timeouts | model client | > 5% of calls |

## 6. Fairness and shared-resource limits

- At most one running job per firm; among eligible firms the least recently served goes first. A firm with 500
  queued files cannot occupy all workers. In production the cap becomes a per-firm concurrency quota tied to plan size.
- Per workspace: 50 PDFs, 50 images. Per file: 20 MB, 100 pages. These bound the OCR work one upload can create.
- Free-tier quotas: 100 embeddings/minute and 1,000/day per embedding model. A spent daily quota fails the job
  with a clear message and a Retry button.
- One rate limiter per process for model calls. Production needs a shared token bucket with separate budgets for
  interactive queries and background OCR, so a backlog never blocks chat. **The prototype shares one budget**, so
  heavy ingestion on the free tier slows answers.

## 7. Slow or unavailable dependencies

| Failure | Behaviour |
|---|---|
| Vision or field-reading call times out, 429, 5xx | bounded retries in the client, then job retry with backoff, then `Failed` at extraction with a Retry button. Finished pages are kept. |
| Embedding fails during indexing | `Failed` at indexing; previously Ready documents stay searchable |
| Embedding fails during a query | keyword ranking only, labelled in the UI, not cached |
| Answer model fails | ranked evidence with citations is returned instead of an answer |
| Model key or request rejected (4xx) | permanent failure, no retry loop |
| Database down | health check fails; requests fail; leases let jobs resume |

In production add a circuit breaker so workers stop claiming vision jobs during an outage instead of spending attempts.

## 8. Storage, indexing and cost trade-offs

- **Bytes in Postgres:** one consistent store and simple tenant scoping, but costly and heavy to back up. Move to
  object storage past a few GB.
- **Exact vector scan:** perfect recall and no extra extension at 100 documents per workspace; `pgvector` at scale.
  4.8 M chunks/day at 768 floats is about 14 GB/day of vectors, so use half-precision, fewer dimensions, and archive
  closed periods.
- **Route before paying:** 60% of pages never reach vision. Tables are parsed by code, and parsed rows are left out
  of the field-reading prompt.
- **Model cost drivers:** vision pages (72,000/day), one field call per document (60,000/day), one answer call per
  query (80,000/day). Cost = calls x tokens per call x the provider's price. Levers: page hash reuse, a smaller model
  for field reading, caching retrieval, and a self-hosted OCR model once volume justifies a GPU.
- **Privacy:** free-tier model inputs may be used by the provider. Real client data needs a paid tier or a
  self-hosted model with a data processing agreement.
