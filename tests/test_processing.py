"""Uploads, deduplication, status transitions, retries, restart recovery and fairness."""
from app import db, worker
from conftest import CORRUPT, INVOICE, Firm, drain, pdf_bytes, png_bytes, upload


def setup_ws():
    firm = Firm("alpha")
    ws = firm.workspace("Juniper")
    return firm, ws


def status(firm, ws, doc_id):
    return firm.owner.get(f"/api/workspaces/{ws}/documents/{doc_id}").json()


def count(table, doc_id):
    return db.one(f"SELECT count(*) AS n FROM {table} WHERE document_id = %s", doc_id)["n"]


def test_queued_then_ready_and_duplicate_bytes():
    firm, ws = setup_ws()
    first = upload(firm.owner, ws, INVOICE.read_bytes(), "a.pdf")
    assert first["status"] == "queued" and not first["duplicate"]
    drain()
    assert status(firm, ws, first["document_id"])["status"] == "ready"
    chunks = count("chunks", first["document_id"])
    again = upload(firm.owner, ws, INVOICE.read_bytes(), "renamed.pdf")
    assert again["duplicate"] and again["document_id"] == first["document_id"]
    drain()
    assert count("chunks", first["document_id"]) == chunks
    same_name = upload(firm.owner, ws, pdf_bytes("Different content, same file name, long enough."), "a.pdf")
    assert not same_name["duplicate"] and same_name["document_id"] != first["document_id"]


def test_bad_file_fails_without_blocking_others():
    firm, ws = setup_ws()
    bad = upload(firm.owner, ws, CORRUPT.read_bytes(), "bad.pdf")
    good = upload(firm.owner, ws, INVOICE.read_bytes(), "good.pdf")
    drain()
    broken = status(firm, ws, bad["document_id"])
    assert (broken["status"], broken["failed_stage"], broken["attempts"]) == ("failed", "extraction", 1)
    assert status(firm, ws, good["document_id"])["status"] == "ready"


def test_unsupported_and_oversized_are_rejected():
    firm, ws = setup_ws()
    assert "Unsupported" in upload(firm.owner, ws, b"hello", "notes.pdf")["rejected"]
    assert "larger" in upload(firm.owner, ws, b"%PDF-" + b"0" * (20 * 1024 * 1024), "big.pdf")["rejected"]


def test_transient_indexing_error_retries_without_duplicates():
    firm, ws = setup_ws()
    doc = upload(firm.owner, ws, INVOICE.read_bytes(), simulate_fault="indexing")["document_id"]
    assert worker.run_once()
    after_failure = status(firm, ws, doc)
    assert after_failure["status"] == "queued" and "simulated" in after_failure["error"]
    assert count("chunks", doc) == 0, "a partial index must not survive"
    drain()
    assert status(firm, ws, doc)["status"] == "ready"
    assert count("pages", doc) == 1 and count("extractions", doc) == 1
    texts = [r["text"] for r in db.many("SELECT text FROM chunks WHERE document_id = %s", doc)]
    assert texts and len(texts) == len(set(texts))


def test_retry_limit_then_manual_retry_reuses_finished_pages(fake):
    firm, ws = setup_ws()
    fake.fail_vision = 3
    doc = upload(firm.owner, ws, png_bytes(), "scan.png")["document_id"]
    drain()
    failed = status(firm, ws, doc)
    assert (failed["status"], failed["failed_stage"], failed["attempts"]) == ("failed", "extraction", 3)
    assert fake.vision_calls == 3
    assert firm.owner.post(f"/api/workspaces/{ws}/documents/{doc}/retry").status_code == 200
    drain()
    assert status(firm, ws, doc)["status"] == "ready" and fake.vision_calls == 4
    assert firm.owner.post(f"/api/workspaces/{ws}/documents/{doc}/retry").status_code == 409


def test_transcribed_pages_are_not_redone_after_a_fault(fake):
    firm, ws = setup_ws()
    doc = upload(firm.owner, ws, png_bytes(), "scan.png", simulate_fault="extraction")["document_id"]
    drain()
    assert status(firm, ws, doc)["status"] == "ready" and fake.vision_calls == 1


def test_dead_worker_is_recovered_after_restart():
    firm, ws = setup_ws()
    doc = upload(firm.owner, ws, INVOICE.read_bytes())["document_id"]
    job = worker.claim()  # claimed, then the process "dies"
    assert status(firm, ws, doc)["status"] == "processing"
    assert worker.claim() is None
    db.run("UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s", job["id"])
    drain()
    assert status(firm, ws, doc)["status"] == "ready"
    worker.process(job)  # the stale worker wakes up: it must not publish again
    assert count("extractions", doc) == 1 and status(firm, ws, doc)["status"] == "ready"


def test_busy_firm_does_not_starve_another():
    busy, quiet = Firm("busy"), Firm("quiet")
    busy_ws, quiet_ws = busy.workspace("North"), quiet.workspace("South")
    for n in range(4):
        upload(busy.owner, busy_ws, pdf_bytes(f"Busy firm document number {n} with enough text here."))
    upload(quiet.owner, quiet_ws, pdf_bytes("Quiet firm document with enough text in it."))
    first = worker.claim()
    second = worker.claim()  # the busy firm already has one running job
    assert first["firm_id"] != second["firm_id"]
    assert worker.claim() is None


def test_workspace_pdf_limit(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "MAX_PDFS_PER_WORKSPACE", 1)
    firm, ws = setup_ws()
    upload(firm.owner, ws, INVOICE.read_bytes())
    assert "already holds" in upload(firm.owner, ws, pdf_bytes("Another document with enough text."))["rejected"]
