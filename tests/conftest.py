"""Tests run against a real Postgres (docker compose up -d) with a fake model."""
import hashlib
import io
import os
import re
import sys
from pathlib import Path

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql://practice:practice@localhost:5433/practice_test")
os.environ["RUN_WORKER"] = "0"
os.environ["DEMO_FAULTS"] = "1"
os.environ["RETRY_BACKOFF_SECONDS"] = "0"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import cache, config, db, gemini, worker  # noqa: E402
from app.main import app  # noqa: E402

HEADERS = {"X-Requested-With": "practice-desk"}


class FakeGemini:
    """Deterministic stand-in: regex 'reading' of fields, hashed bag-of-words embeddings."""

    def __init__(self):
        self.vision_calls = 0
        self.fail_vision = 0

    def generate_json(self, prompt, image=None, *, interactive=False):
        if image:
            self.vision_calls += 1
            if self.fail_vision:
                self.fail_vision -= 1
                raise gemini.TransientError("model returned HTTP 503")
            return {"blocks": [{"type": "text", "text": "Scanned receipt Northbay total 10.00", "box": [1, 1, 50, 500]},
                               {"type": "handwritten", "text": "Recheck freight", "box": [60, 1, 90, 500]}]}
        if prompt.startswith("You read a transcribed"):
            lines = dict(re.findall(r"^\[(p\d+l\d+)\] (.*)$", prompt.split("DOCUMENT\n", 1)[1], re.M))

            def find(pattern):
                for line_id, text in lines.items():
                    match = re.search(pattern, text)
                    if match:
                        return {"value": match.group(1), "line_id": line_id}
                return None

            return {"doc_type": "invoice" if find(r"(Invoice \S+)") else "other",
                    "fields": {"vendor": find(r"^(Northbay Supplies)$"), "invoice_number": find(r"Invoice (JT-[\d-]+)"),
                               "date": find(r"(\d{2} \w{3} \d{4})"), "currency": find(r"(INR)"),
                               "subtotal": find(r"Subtotal: INR ([\d,.]+)"),
                               "other_charges": find(r"Handling: INR ([\d,.]+)"),
                               "total": find(r"Amount due: INR ([\d,.]+)")},
                    "parties": [], "line_items": []}
        if prompt.startswith("You answer"):
            question = re.search(r"QUESTION: (.*)", prompt).group(1).lower()
            words = [w for w in re.findall(r"[a-z]{4,}", question) if w not in ("what", "which", "does")]
            for chunk_id, text in re.findall(r"\[chunk (\d+)\].*\ntext: (.*)", prompt):
                if any(w in text.lower() for w in words):
                    return {"answerable": True, "answer": text, "citations": [{"chunk_id": int(chunk_id), "quote": text}]}
            return {"answerable": False, "answer": "", "citations": []}
        raise AssertionError("unexpected prompt")

    def embed(self, texts, *, query=False):
        out = []
        for text in texts:
            vector = [0.0] * 64
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1
            out.append(vector)
        return out


@pytest.fixture(scope="session", autouse=True)
def schema():
    assert config.DATABASE_URL.endswith("_test"), "tests wipe the database; point them at a *_test database"
    with db.tx() as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    db.init_schema()
    yield
    db.close()


@pytest.fixture(autouse=True)
def fake(schema):
    db.run("TRUNCATE firms CASCADE")
    cache.evidence_cache.clear()
    gemini.client = FakeGemini()
    return gemini.client


def drain():
    while worker.run_once():
        pass


def pdf_bytes(*pages: str) -> bytes:
    doc = pymupdf.open()
    for text in pages:
        doc.new_page().insert_text((50, 60), text, fontsize=11)
    return doc.tobytes()


def png_bytes(color="white") -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (300, 200), color).save(out, "PNG")
    return out.getvalue()


def client_for(payload: dict, path="/api/signup") -> TestClient:
    client = TestClient(app, headers=HEADERS)
    response = client.post(path, json=payload)
    assert response.status_code == 200, response.text
    return client


class Firm:
    def __init__(self, slug):
        self.slug = slug
        self.owner = client_for({"firm_name": f"{slug} LLP", "name": "Owner", "email": f"owner@{slug}.example",
                                 "password": "correct-horse"})

    def workspace(self, name) -> str:
        return self.owner.post("/api/workspaces", json={"name": name}).json()["id"]

    def member(self, role, name, workspace_id=None) -> TestClient:
        path = self.owner.post("/api/invites", json={"email": f"{name}@{self.slug}.example", "role": role,
                                                     "workspace_id": workspace_id}).json()["invite_path"]
        return client_for({"token": path.rsplit("/", 1)[1], "name": name, "password": "correct-horse"},
                          "/api/invites/accept")


def upload(client, workspace_id, content: bytes, name="file.pdf", **form):
    response = client.post(f"/api/workspaces/{workspace_id}/documents",
                           files=[("files", (name, content))], data=form)
    assert response.status_code == 202, response.text
    return response.json()["results"][0]


INVOICE = ROOT / "04_OCR_And_Recovery" / "01_text_invoice.pdf"
CORRUPT = ROOT / "04_OCR_And_Recovery" / "corrupted_invoice_expected_failure.pdf"
