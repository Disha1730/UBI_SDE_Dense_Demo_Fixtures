"""Upload, status, extraction, export, retry and evidence images. All workspace scoped."""
import hashlib
import io
import re
from uuid import UUID

import pymupdf
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from PIL import Image, ImageDraw, ImageOps

from .. import access, config, db, gemini

router = APIRouter(prefix="/api/workspaces/{workspace_id}/documents")

PUBLIC = """d.id, d.filename, d.mime, d.size_bytes, d.sha256, d.page_count, d.status, d.failed_stage, d.error,
            d.doc_type, d.created_at, d.ready_at, j.attempts, j.stage"""
FROM = "FROM documents d LEFT JOIN jobs j ON j.document_id = d.id"


def sniff(content: bytes) -> str | None:
    """Type comes from the bytes, not from the filename or the browser."""
    if b"%PDF-" in content[:1024]:
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def check_upload(content: bytes) -> str:
    """Cheap synchronous checks only. Damaged files are failed by the worker."""
    if not content:
        raise ValueError("The file is empty")
    if len(content) > config.MAX_FILE_BYTES:
        raise ValueError(f"File is larger than {config.MAX_FILE_BYTES // (1024 * 1024)} MB")
    mime = sniff(content)
    if not mime:
        raise ValueError("Unsupported file type: only PDF, PNG and JPEG are accepted")
    if mime == "application/pdf":
        try:
            pdf = pymupdf.open(stream=content, filetype="pdf")
        except Exception:
            return mime
        with pdf:
            if pdf.needs_pass:
                raise ValueError("Password protected PDFs are not supported")
            if pdf.page_count > config.MAX_PAGES:
                raise ValueError(f"PDF has more than {config.MAX_PAGES} pages")
    else:
        try:
            with Image.open(io.BytesIO(content)) as image:
                width, height = image.size
        except Exception:
            return mime
        if width * height > config.MAX_IMAGE_PIXELS:
            raise ValueError("Image resolution is too large")
    return mime


def store(workspace: dict, filename: str, content: bytes, mime: str, fault: str | None) -> dict:
    digest = hashlib.sha256(content).hexdigest()
    with db.tx() as conn:
        # serialise uploads per workspace so the limits and dedup hold under concurrency
        conn.execute("SELECT 1 FROM workspaces WHERE id = %s FOR UPDATE", (workspace["id"],))
        existing = conn.execute("SELECT id, status FROM documents WHERE workspace_id = %s AND sha256 = %s",
                                (workspace["id"], digest)).fetchone()
        if existing:
            return {"filename": filename, "document_id": existing["id"], "status": existing["status"],
                    "duplicate": True}
        is_pdf = mime == "application/pdf"
        limit = config.MAX_PDFS_PER_WORKSPACE if is_pdf else config.MAX_IMAGES_PER_WORKSPACE
        count = conn.execute("SELECT count(*) AS n FROM documents WHERE workspace_id = %s AND (mime = 'application/pdf') = %s",
                             (workspace["id"], is_pdf)).fetchone()["n"]
        if count >= limit:
            raise ValueError(f"This workspace already holds {limit} {'PDFs' if is_pdf else 'images'}")
        doc = conn.execute(
            """INSERT INTO documents (firm_id, workspace_id, uploaded_by, filename, mime, size_bytes, sha256)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id, status""",
            (workspace["firm_id"], workspace["id"], workspace["user"]["id"], filename, mime, len(content), digest)).fetchone()
        conn.execute("INSERT INTO files (document_id, content) VALUES (%s, %s)", (doc["id"], content))
        conn.execute("INSERT INTO jobs (document_id, firm_id, fault) VALUES (%s, %s, %s)",
                     (doc["id"], workspace["firm_id"], fault))
    return {"filename": filename, "document_id": doc["id"], "status": doc["status"], "duplicate": False}


@router.post("", status_code=202)
def upload(files: list[UploadFile] = File(...), simulate_fault: str = Form(""),
           workspace: dict = Depends(access.require_workspace)):
    if len(files) > config.MAX_PDFS_PER_WORKSPACE:
        raise HTTPException(413, "Too many files in one batch")
    fault = simulate_fault if config.DEMO_FAULTS and simulate_fault in ("extraction", "indexing") else None
    results = []
    for upload_file in files:
        name = re.sub(r"[\x00-\x1f/\\\"]", "_", (upload_file.filename or "upload").replace("\\", "/").split("/")[-1])[:200]
        try:
            content = upload_file.file.read(config.MAX_FILE_BYTES + 1)
            results.append(store(workspace, name, content, check_upload(content), fault))
        except ValueError as e:
            results.append({"filename": name, "rejected": str(e)})  # one bad file never blocks the batch
    return {"results": results, "demo_faults": config.DEMO_FAULTS}


@router.get("")
def list_documents(workspace: dict = Depends(access.require_workspace)):
    rows = db.many(f"SELECT {PUBLIC} {FROM} WHERE d.workspace_id = %s AND d.firm_id = %s ORDER BY d.created_at DESC",
                   workspace["id"], workspace["firm_id"])
    return {"documents": rows, "demo_faults": config.DEMO_FAULTS}


@router.get("/{document_id}")
def status(document_id: UUID, workspace: dict = Depends(access.require_workspace)):
    access.require_document(workspace, document_id)
    return db.one(f"SELECT {PUBLIC} {FROM} WHERE d.id = %s", document_id)


def _extraction(document_id: UUID, workspace: dict) -> dict:
    doc = access.require_document(workspace, document_id)
    pages = db.many("SELECT page_no, method, lines FROM pages WHERE document_id = %s ORDER BY page_no", document_id)
    extraction = db.one("SELECT data, warnings FROM extractions WHERE document_id = %s", document_id)
    return {
        "document_id": str(doc["id"]), "filename": doc["filename"], "sha256": doc["sha256"], "status": doc["status"],
        "page_count": doc["page_count"], "complete": doc["status"] == "ready",
        "data": extraction and extraction["data"], "warnings": extraction["warnings"] if extraction else [],
        "pages": pages,
    }


@router.get("/{document_id}/extraction")
def extraction(document_id: UUID, workspace: dict = Depends(access.require_workspace)):
    return _extraction(document_id, workspace)


@router.get("/{document_id}/export.json")
def export(document_id: UUID, response: Response, workspace: dict = Depends(access.require_workspace)):
    response.headers["Content-Disposition"] = f'attachment; filename="extraction-{document_id}.json"'
    return _extraction(document_id, workspace)


@router.post("/{document_id}/retry")
def retry(document_id: UUID, workspace: dict = Depends(access.require_workspace)):
    """Resumes at the failed stage; pages already transcribed are reused."""
    access.require_document(workspace, document_id)
    with db.tx() as conn:
        updated = conn.execute(
            """UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), last_error = NULL, updated_at = now()
               WHERE document_id = %s AND state = 'failed'""", (document_id,)).rowcount
        if not updated:
            raise HTTPException(409, "Only failed documents can be retried")
        conn.execute("UPDATE documents SET status = 'queued', failed_stage = NULL, error = NULL WHERE id = %s",
                     (document_id,))
    return {"ok": True}


def _content(document_id: UUID, workspace: dict) -> tuple[dict, bytes]:
    doc = access.require_document(workspace, document_id)
    return doc, bytes(db.one("SELECT content FROM files WHERE document_id = %s", document_id)["content"])


@router.get("/{document_id}/file")
def original(document_id: UUID, workspace: dict = Depends(access.require_workspace)):
    doc, content = _content(document_id, workspace)
    safe = doc["filename"].encode("ascii", "replace").decode()
    return Response(content, media_type=doc["mime"], headers={"Content-Disposition": f'inline; filename="{safe}"'})


@router.get("/{document_id}/pages/{page_no}/image")
def page_image(document_id: UUID, page_no: int, bbox: str = "", workspace: dict = Depends(access.require_workspace)):
    """The original page rendered with the cited region highlighted."""
    doc, content = _content(document_id, workspace)
    try:
        if doc["mime"] == "application/pdf":
            with pymupdf.open(stream=content, filetype="pdf") as pdf:
                if not 1 <= page_no <= pdf.page_count:
                    raise HTTPException(404, "No such page")
                pixmap = pdf[page_no - 1].get_pixmap(dpi=110)
                image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        else:
            if page_no != 1:
                raise HTTPException(404, "No such page")
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(content))).convert("RGB")
            image.thumbnail((1400, 1900))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "This page cannot be rendered")
    if bbox:
        try:
            x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in bbox.split(","))
        except ValueError:
            raise HTTPException(422, "bbox must be four numbers between 0 and 1")
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        box = [min(x0, x1) * image.width - 4, min(y0, y1) * image.height - 3,
               max(x0, x1) * image.width + 4, max(y0, y1) * image.height + 3]
        ImageDraw.Draw(overlay).rectangle(box, fill=(255, 213, 0, 70), outline=(230, 120, 0, 255), width=3)
        image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    out = io.BytesIO()
    image.save(out, "PNG")
    return Response(out.getvalue(), media_type="image/png", headers={"Cache-Control": "private, no-store"})
