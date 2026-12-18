"""Structured output: rows, anchors, arithmetic checks, missing versus zero."""
from app.extraction.validate import check_invoice, parse_number
from conftest import INVOICE, ROOT, Firm, drain, upload

import pymupdf
from app import indexing
from app.extraction import invoice, pdf_text


def test_parse_number_keeps_missing_distinct_from_zero():
    assert parse_number("0.00") == 0
    assert parse_number("") is None and parse_number(None) is None and parse_number("n/a") is None
    assert parse_number("INR 1,12,406.80") == parse_number("112406.80")
    assert parse_number("(250.00)") == -250


def test_mismatch_is_reported_not_corrected():
    data = {"line_items": [{"quantity": "2", "unit_price": "10", "amount": "25", "source": None}],
            "fields": {"subtotal": {"value": "20"}, "total": {"value": "20"}}}
    codes = {w["code"] for w in check_invoice(data)}
    assert {"row_mismatch", "subtotal_mismatch"} <= codes
    assert data["line_items"][0]["amount"] == "25"


def test_text_invoice_end_to_end():
    firm = Firm("alpha")
    ws = firm.workspace("Juniper")
    doc = upload(firm.owner, ws, INVOICE.read_bytes())["document_id"]
    drain()
    result = firm.owner.get(f"/api/workspaces/{ws}/documents/{doc}/export.json").json()
    data = result["data"]
    assert [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in data["line_items"]] == [
        ("Dock labels", "3", "1,240.00", "3,720.00"), ("Cable trays", "7", "850.00", "5,950.00"),
        ("Safety tags", "6", "320.00", "1,920.00")]
    assert data["fields"]["total"]["value"] == "11,890.00" and data["fields"]["total"]["source"]["page"] == 1
    assert all(len(i["source"]["bbox"]) == 4 for i in data["line_items"])
    assert result["warnings"] == []


def test_one_embedding_per_clause_not_per_row():
    with pymupdf.open(ROOT / "03_Cedar_Fulfilment" / "02_vendor_agreement_24_pages.pdf") as pdf:
        chunks = indexing.build_chunks({n: pdf_text.extract_page(p, n) for n, p in enumerate(pdf, 1)})
    groups = indexing.embedding_groups(chunks)
    assert len(groups) < len(chunks) * 0.65
    clause = next(g for g in groups if any("within 14" in c["text"] for c in g))
    assert len({c["section"] for c in clause}) == 1


def test_dense_tables_across_pages():
    def parse(path):
        with pymupdf.open(ROOT / path) as pdf:
            return invoice.parse_tables({n: pdf_text.extract_page(p, n) for n, p in enumerate(pdf, 1)})

    items, _ = parse("01_Juniper_Transit/01_steel_tax_invoice.pdf")
    assert len(items) == 30 and items[0]["quantity"] == "45" and items[0]["unit"] == "KG"
    _, register = parse("02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf")
    assert len(register) == 173 and register[0]["values"]["document_no"] == "MVW-0514"
