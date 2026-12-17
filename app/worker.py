"""Postgres-backed job queue: leases, bounded retries, per-firm fairness.

Run inside the web process (RUN_WORKER=1) or separately with `python -m app.worker`.
"""
import io
import logging
import threading
import uuid

import pymupdf
from PIL import Image, ImageOps
from psycopg.types.json import Jsonb

from . import config, db, gemini, indexing
from .extraction import invoice, pdf_text, vision

log = logging.getLogger("practice.worker")
VISION_DPI = 150


class LostLease(Exception):
    pass


def claim() -> dict | None:
    with db.tx() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727002)")  # claims are serialised; they are tiny
        # Jobs whose worker died: give up after the retry limit, otherwise queue again.
        dead = conn.execute(
            """UPDATE jobs SET state = CASE WHEN attempts >= %s THEN 'failed' ELSE 'queued' END,
                      lease_token = NULL, last_error = 'worker stopped while processing', updated_at = now()
               WHERE state = 'running' AND lease_expires_at < now()
               RETURNING document_id, state, stage""", (config.MAX_ATTEMPTS,)).fetchall()
        for job in dead:
            _set_document(conn, job["document_id"], job["state"], job["stage"], "worker stopped while processing")
        job = conn.execute(
            """SELECT j.* FROM jobs j JOIN firms f ON f.id = j.firm_id
               WHERE j.state = 'queued' AND j.run_after <= now()
                 AND (SELECT count(*) FROM jobs r WHERE r.firm_id = j.firm_id AND r.state = 'running') < %s
               ORDER BY f.last_served_at, j.run_after, j.id LIMIT 1""",
            (config.MAX_RUNNING_PER_FIRM,)).fetchone()
        if not job:
            return None
        token = uuid.uuid4()
        conn.execute(
            """UPDATE jobs SET state = 'running', attempts = attempts + 1, lease_token = %s,
                      lease_expires_at = now() + make_interval(secs => %s), updated_at = now()
               WHERE id = %s""", (token, config.LEASE_SECONDS, job["id"]))
        conn.execute("UPDATE firms SET last_served_at = now() WHERE id = %s", (job["firm_id"],))
        conn.execute("UPDATE documents SET status = 'processing', failed_stage = NULL WHERE id = %s",
                     (job["document_id"],))
        return {**job, "lease_token": token, "attempts": job["attempts"] + 1}


def _set_document(conn, document_id, job_state, stage, error):
    if job_state == "failed":
        conn.execute("UPDATE documents SET status = 'failed', failed_stage = %s, error = %s WHERE id = %s",
                     (stage, error, document_id))
    else:
        conn.execute("UPDATE documents SET status = 'queued', error = %s WHERE id = %s", (error, document_id))


def _own(conn, job):
    """Lock the job row and confirm this worker still holds it before publishing anything."""
    row = conn.execute("SELECT 1 FROM jobs WHERE id = %s AND lease_token = %s FOR UPDATE",
                       (job["id"], job["lease_token"])).fetchone()
    if not row:
        raise LostLease()


def _take_fault(job, stage) -> bool:
    """Demo/testing: consume the one-off fault. Call outside any transaction that locks the job row."""
    if job.get("fault") != stage:
        return False
    db.run("UPDATE jobs SET fault = NULL WHERE id = %s", job["id"])
    job["fault"] = None
    return True


def _fail_if(fault: bool, stage: str):
    if fault:
        raise gemini.TransientError(f"simulated transient error during {stage}")


def _image_png(content: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(content)) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2200, 2200))
            out = io.BytesIO()
            image.save(out, "PNG")
            return out.getvalue()
    except Exception as e:
        raise gemini.PermanentError("Image is damaged or unreadable") from e


def open_pdf(content: bytes) -> pymupdf.Document:
    try:
        pdf = pymupdf.open(stream=content, filetype="pdf")
        if pdf.needs_pass:
            raise gemini.PermanentError("PDF is password protected")
        if not 0 < pdf.page_count <= config.MAX_PAGES:
            raise gemini.PermanentError(f"PDF must have between 1 and {config.MAX_PAGES} pages")
        return pdf
    except gemini.PermanentError:
        raise
    except Exception as e:
        raise gemini.PermanentError("File is damaged and cannot be read as a PDF") from e


def load_pages(document_id) -> dict[int, list[dict]]:
    rows = db.many("SELECT page_no, lines FROM pages WHERE document_id = %s ORDER BY page_no", document_id)
    return {r["page_no"]: r["lines"] for r in rows}


def _save_page(document_id, page_no, method, lines):
    db.run("""INSERT INTO pages (document_id, page_no, method, lines) VALUES (%s, %s, %s, %s)
              ON CONFLICT (document_id, page_no) DO UPDATE SET method = EXCLUDED.method, lines = EXCLUDED.lines""",
           document_id, page_no, method, Jsonb(lines))


def run_extraction(job: dict, doc: dict) -> None:
    content = bytes(db.one("SELECT content FROM files WHERE document_id = %s", doc["id"])["content"])
    done = load_pages(doc["id"])  # pages finished by an earlier attempt are not transcribed again
    if doc["mime"] == "application/pdf":
        with open_pdf(content) as pdf:
            db.run("UPDATE documents SET page_count = %s WHERE id = %s", pdf.page_count, doc["id"])
            for page_no, page in enumerate(pdf, 1):
                if page_no in done:
                    continue
                try:
                    scanned = pdf_text.needs_vision(page)
                    png = page.get_pixmap(dpi=VISION_DPI).tobytes("png") if scanned else None
                    lines = None if scanned else pdf_text.extract_page(page, page_no)
                except Exception as e:
                    raise gemini.PermanentError(f"Page {page_no} cannot be read") from e
                if scanned:
                    lines = vision.extract_page(png, page_no)
                _save_page(doc["id"], page_no, "vision" if scanned else "text-layer", lines)
                _fail_if(_take_fault(job, "extraction"), "extraction")
    else:
        db.run("UPDATE documents SET page_count = 1 WHERE id = %s", doc["id"])
        if 1 not in done:
            _save_page(doc["id"], 1, "vision", vision.extract_page(_image_png(content), 1))
            _fail_if(_take_fault(job, "extraction"), "extraction")

    pages = load_pages(doc["id"])
    if not any(pages.values()):
        raise gemini.PermanentError("No readable text was found in this file")
    data, warnings = invoice.structure(pages)
    with db.tx() as conn:
        _own(conn, job)
        conn.execute("""INSERT INTO extractions (document_id, data, warnings) VALUES (%s, %s, %s)
                        ON CONFLICT (document_id) DO UPDATE SET data = EXCLUDED.data, warnings = EXCLUDED.warnings""",
                     (doc["id"], Jsonb(data), Jsonb(warnings)))
        conn.execute("UPDATE documents SET doc_type = %s WHERE id = %s", (data["doc_type"], doc["id"]))
        # indexing gets its own retry budget
        conn.execute("UPDATE jobs SET stage = 'indexing', attempts = 1, updated_at = now() WHERE id = %s", (job["id"],))
    job["stage"], job["attempts"] = "indexing", 1


def run_indexing(job: dict, doc: dict) -> None:
    chunks = indexing.build_chunks(load_pages(doc["id"]))
    indexing.embed_chunks(chunks, doc["filename"])
    fault = _take_fault(job, "indexing")
    with db.tx() as conn:
        _own(conn, job)
        indexing.replace_chunks(conn, doc, chunks)
        _fail_if(fault, "indexing")  # raises inside the transaction: nothing half-indexed survives
        # Ready, searchable and cache invalidation commit together.
        conn.execute("UPDATE documents SET status = 'ready', ready_at = now(), error = NULL WHERE id = %s", (doc["id"],))
        conn.execute("UPDATE workspaces SET index_version = index_version + 1 WHERE id = %s", (doc["workspace_id"],))
        conn.execute("UPDATE jobs SET state = 'done', lease_token = NULL, last_error = NULL, updated_at = now() "
                     "WHERE id = %s", (job["id"],))


def _heartbeat(job, stop: threading.Event):
    while not stop.wait(config.LEASE_SECONDS / 3):
        db.run("UPDATE jobs SET lease_expires_at = now() + make_interval(secs => %s) "
               "WHERE id = %s AND lease_token = %s", config.LEASE_SECONDS, job["id"], job["lease_token"])


def process(job: dict) -> None:
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(job, stop), daemon=True).start()
    try:
        doc = db.one("SELECT * FROM documents WHERE id = %s", job["document_id"])
        if job["stage"] == "extraction":
            run_extraction(job, doc)
        run_indexing(job, doc)
    except LostLease:
        log.warning("job %s: lease lost, leaving it to the new owner", job["id"])
    except Exception as e:
        _record_failure(job, e)
    finally:
        stop.set()


def _record_failure(job: dict, error: Exception) -> None:
    permanent = isinstance(error, gemini.PermanentError)
    if isinstance(error, (gemini.TransientError, gemini.PermanentError)):
        message = str(error)
    else:
        log.exception("job %s failed unexpectedly", job["id"])
        message = f"unexpected {type(error).__name__}"
    state = "failed" if permanent or job["attempts"] >= config.MAX_ATTEMPTS else "queued"
    delay = config.RETRY_BACKOFF_SECONDS * (2 ** (job["attempts"] - 1))
    with db.tx() as conn:
        updated = conn.execute(
            """UPDATE jobs SET state = %s, lease_token = NULL, last_error = %s,
                      run_after = now() + make_interval(secs => %s), updated_at = now()
               WHERE id = %s AND lease_token = %s""",
            (state, message, delay, job["id"], job["lease_token"])).rowcount
        if updated:
            _set_document(conn, job["document_id"], state, job["stage"], message)
    log.info("job %s %s at %s: %s", job["id"], state, job["stage"], message)


def run_once() -> bool:
    job = claim()
    if not job:
        return False
    process(job)
    return True


def loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if not run_once():
                stop.wait(1.5)
        except Exception:
            log.exception("worker loop error")
            stop.wait(5)


def start_threads(stop: threading.Event) -> list[threading.Thread]:
    threads = [threading.Thread(target=loop, args=(stop,), daemon=True, name=f"worker-{i}")
               for i in range(config.WORKER_THREADS)]
    for thread in threads:
        thread.start()
    return threads


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    db.init_schema()
    stop_event = threading.Event()
    for worker_thread in start_threads(stop_event):
        worker_thread.join()
