"""Ready-only retrieval, honest refusal, citations and cache invalidation."""
from app import db
from conftest import INVOICE, Firm, drain, pdf_bytes, upload


def ask(client, ws, question, **extra):
    return client.post(f"/api/workspaces/{ws}/ask", json={"question": question, **extra}).json()


def test_citation_refusal_and_cache_invalidation():
    firm = Firm("alpha")
    ws = firm.workspace("Juniper")
    upload(firm.owner, ws, INVOICE.read_bytes())
    drain()
    first = ask(firm.owner, ws, "Who supplied the dock labels?")
    assert first["answered"] and first["cache"] == "miss"
    cite = first["citations"][0]
    assert cite["page"] == 1 and len(cite["bbox"]) == 4
    image = firm.owner.get(f"/api/workspaces/{ws}/documents/{cite['document_id']}/pages/1/image",
                           params={"bbox": ",".join(map(str, cite["bbox"]))})
    assert image.status_code == 200 and image.content[:4] == b"\x89PNG"

    repeat = ask(firm.owner, ws, "  who supplied THE dock labels ")
    assert repeat["cache"] == "hit" and repeat["index_version"] == first["index_version"]

    upload(firm.owner, ws, pdf_bytes("Zephyr Traders supplied the dock labels in a later order."))
    pending = ask(firm.owner, ws, "Who supplied the dock labels?")
    assert pending["cache"] == "hit" and pending["documents_still_processing"] == 1
    assert all("Zephyr" not in c["passage"] for c in pending["citations"])
    drain()
    fresh = ask(firm.owner, ws, "Who supplied the dock labels?")
    assert fresh["cache"] == "miss" and fresh["index_version"] == first["index_version"] + 1
    assert any("Zephyr" in c["passage"] for c in db.many("SELECT text AS passage FROM chunks"))

    unknown = ask(firm.owner, ws, "What is the warranty period for elevators?")
    assert not unknown["answered"] and unknown["answer"] == "Not found in the indexed documents."
    assert unknown["citations"] == []


def test_cache_is_scoped_to_workspace():
    a, b = Firm("alpha"), Firm("beta")
    wa, wb = a.workspace("Juniper"), b.workspace("Juniper")
    upload(a.owner, wa, INVOICE.read_bytes())
    drain()
    assert ask(a.owner, wa, "dock labels supplier")["answered"]
    other = ask(b.owner, wb, "dock labels supplier")
    assert other["cache"] == "miss" and not other["answered"] and other["citations"] == []
