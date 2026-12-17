"""Cross-firm and client-level isolation on every workspace-scoped endpoint."""
from fastapi.testclient import TestClient

from app.main import app
from conftest import HEADERS, INVOICE, Firm, drain, upload


def scoped_requests(ws, doc):
    base = f"/api/workspaces/{ws}"
    return [("get", f"{base}/documents"), ("get", f"{base}/documents/{doc}"),
            ("get", f"{base}/documents/{doc}/extraction"), ("get", f"{base}/documents/{doc}/export.json"),
            ("get", f"{base}/documents/{doc}/file"), ("get", f"{base}/documents/{doc}/pages/1/image"),
            ("post", f"{base}/documents/{doc}/retry"), ("get", f"{base}/chat")]


def test_every_endpoint_denies_outsiders():
    a, b = Firm("alpha"), Firm("beta")
    juniper, meridian = a.workspace("Juniper"), a.workspace("Meridian")
    other = b.workspace("Cedar")
    doc = upload(a.owner, juniper, INVOICE.read_bytes())["document_id"]
    drain()
    outsiders = {
        "other firm owner": b.owner,
        "unassigned accountant": a.member("accountant", "idle"),
        "client of another workspace": a.member("client", "mclient", meridian),
    }
    for method, url in scoped_requests(juniper, doc):
        for who, client in outsiders.items():
            assert getattr(client, method)(url).status_code == 404, f"{who} reached {url}"
        assert getattr(TestClient(app, headers=HEADERS), method)(url).status_code == 401
    for who, client in outsiders.items():
        assert client.post(f"/api/workspaces/{juniper}/ask", json={"question": "who supplied"}).status_code == 404, who
        assert client.post(f"/api/workspaces/{juniper}/documents", files=[("files", ("x.pdf", b"%PDF-1"))]).status_code == 404
    # a document id cannot be read through a workspace the caller can reach
    assert b.owner.get(f"/api/workspaces/{other}/documents/{doc}").status_code == 404
    assert a.owner.get(f"/api/workspaces/{meridian}/documents/{doc}/file").status_code == 404
    assert b.owner.post(f"/api/workspaces/{other}/ask",
                        json={"question": "who supplied", "document_id": doc}).status_code == 404


def test_assignment_grants_and_revokes_access():
    a = Firm("alpha")
    juniper, meridian = a.workspace("Juniper"), a.workspace("Meridian")
    accountant = a.member("accountant", "priya")
    assert accountant.get("/api/workspaces").json() == []
    member_id = accountant.get("/api/me").json()["id"]
    assert a.owner.put(f"/api/workspaces/{juniper}/assignments/{member_id}").status_code == 200
    assert [w["name"] for w in accountant.get("/api/workspaces").json()] == ["Juniper"]
    assert accountant.get(f"/api/workspaces/{meridian}/documents").status_code == 404
    a.owner.delete(f"/api/workspaces/{juniper}/assignments/{member_id}")
    assert accountant.get(f"/api/workspaces/{juniper}/documents").status_code == 404


def test_admin_actions_and_signup_isolation():
    a, b = Firm("alpha"), Firm("beta")
    juniper = a.workspace("Juniper")
    accountant = a.member("accountant", "priya")
    client = a.member("client", "cl", juniper)
    for who in (accountant, client):
        assert who.post("/api/workspaces", json={"name": "Nope"}).status_code == 403
        assert who.post("/api/invites", json={"email": "z@z.example", "role": "accountant"}).status_code == 403
        assert who.get("/api/members").status_code == 403
    # another firm cannot invite into, or assign its people to, this workspace
    assert b.owner.post("/api/invites", json={"email": "s@beta.example", "role": "client",
                                              "workspace_id": juniper}).status_code == 404
    b_user = b.owner.get("/api/me").json()["id"]
    assert b.owner.put(f"/api/workspaces/{juniper}/assignments/{b_user}").status_code == 404
    assert a.owner.put(f"/api/workspaces/{juniper}/assignments/{b_user}").status_code == 404
    # signing up with the same firm name creates a separate, empty firm
    twin = Firm("gamma").owner
    assert twin.get("/api/workspaces").json() == []


def test_csrf_header_required():
    assert TestClient(app).post("/api/login", json={"email": "a@b.co", "password": "x"}).status_code == 403


def test_chat_history_is_per_workspace():
    a = Firm("alpha")
    juniper, meridian = a.workspace("Juniper"), a.workspace("Meridian")
    a.owner.post(f"/api/workspaces/{juniper}/ask", json={"question": "who supplied steel"})
    assert len(a.owner.get(f"/api/workspaces/{juniper}/chat").json()) == 1
    assert a.owner.get(f"/api/workspaces/{meridian}/chat").json() == []
