# Practice Desk

Document intelligence for accounting practices: multi-tenant upload, background extraction with traceable
sources, and cited question answering per client. Demo fixtures are described in [FIXTURES.md](FIXTURES.md).

- Design: [HLD](HLD/design.md), [LLD and API contract](LLD/design.md)
- Checks and implementation notes: [EVALUATION.md](EVALUATION.md)

## Run locally

Needs Docker, Python 3.12 and a free [Google AI Studio](https://aistudio.google.com/apikey) key.

```bash
cp .env.example .env            # add GEMINI_API_KEY
docker compose up -d            # Postgres on port 5433
python -m pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

Open http://localhost:8000. To load the two demo firms and fixtures (pick any password of 8+ characters):

```bash
python scripts/seed.py --base http://localhost:8000 --password <demo-password>
```

| Account | Firm | Access |
|---|---|---|
| owner@harbor.example | Harbor Ledger Associates | all clients |
| priya@harbor.example | Harbor | Juniper Transit, Meridian Venue Works |
| rahul@harbor.example | Harbor | none (unassigned member) |
| juniper.client@harbor.example | Harbor | Juniper Transit only (client user) |
| owner@northlight.example | Northlight Accounting | Cedar Fulfilment |

Use a private window for a second session. The active firm and client are in the top bar.

## Tests

```bash
docker compose up -d
docker compose exec db psql -U practice -c "CREATE DATABASE practice_test"
python -m pytest -q
```

Tests use a real Postgres and a fake model, so they need no key. They wipe the `practice_test` database.

End-to-end checks against a running instance with the real model:

```bash
python scripts/evaluate.py --base http://localhost:8000
```

## Input limits

PDF, PNG, JPEG (detected from content). 20 MB and 100 pages per file, 40 megapixels per image, 50 PDFs and
50 images per client workspace. Empty, unsupported, oversized and password-protected files are rejected at upload;
damaged files are accepted, then marked Failed at extraction.

## Deploy (Render + Neon)

1. Neon: create a free project and copy the connection string.
2. Render: New > Blueprint, select this repository (`render.yaml`).
3. Set `DATABASE_URL` and `GEMINI_API_KEY` when asked. The schema is created on start.
4. Seed: `python scripts/seed.py --base https://<service>.onrender.com --password <demo-password>`

The free service sleeps when idle; the first request can take about a minute. Jobs resume from the database.

## Tools and services used

FastAPI, Uvicorn, PostgreSQL, psycopg, PyMuPDF (AGPL licence), Pillow, httpx, pytest, plain JavaScript,
Google Gemini API (vision transcription, field reading, embeddings, answers), Render, Neon.
Built with help from Claude Code (AI coding assistant).

**Data notice:** Gemini free-tier inputs may be used by Google. Upload only synthetic or shareable files.

## Known limitations

- Free tier: a daily embedding cap (1,000 texts per model). Loading all fixtures uses about 300.
- Changing `GEMINI_EMBED_MODEL` requires re-indexing: vectors from different models are not comparable.
- One model rate budget is shared by ingestion and chat, so large batches slow answers on the free tier.
- No document delete or replace, password reset, email delivery or email verification.
- A user belongs to one firm.
- Vision bounding boxes are approximate; text-layer boxes are exact.
- Very long documents: header fields are read from the first three and last two pages only.
- Cache and login throttling are per process.
