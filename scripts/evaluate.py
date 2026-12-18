"""Repeatable end-to-end checks against a running instance with the real model.

    python scripts/evaluate.py --base http://localhost:8000 --password <demo password>

Each run creates fresh throwaway firms, so results do not depend on earlier runs.
Writes EVALUATION_RESULTS.md with input, expected and observed for every check.
"""
import argparse
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from seed import ROOT, Session  # noqa: E402

RESULTS: list[tuple] = []


def check(area, title, given, expected, fn):
    try:
        passed, observed = fn()
    except Exception as e:  # a crashed check is a failed check, with its reason
        passed, observed = False, f"{type(e).__name__}: {e}"
    RESULTS.append((area, title, given, expected, observed, passed))
    print("PASS" if passed else "FAIL", title, "->", observed)


def firm(base, password, tag, name):
    session = Session(base)
    session.ok("POST", "/api/signup", json={"firm_name": name, "name": "Owner",
                                            "email": f"{name.lower()}-{tag}@eval.example", "password": password})
    return session


def workspace(session, name):
    return session.ok("POST", "/api/workspaces", json={"name": name})["id"]


def upload(session, ws, path, name=None, **form):
    path = ROOT / path
    return session.ok("POST", f"/api/workspaces/{ws}/documents", data=form,
                      files=[("files", (name or path.name, path.read_bytes()))])["results"][0]


def wait(session, ws, ids, timeout=1500):
    deadline = time.time() + timeout
    while time.time() < deadline:
        docs = {d["id"]: d for d in session.ok("GET", f"/api/workspaces/{ws}/documents")["documents"]}
        if all(docs[i]["status"] in ("ready", "failed") for i in ids):
            return docs
        time.sleep(3)
    raise TimeoutError("documents did not finish")


def ask(session, ws, question, document_id=None):
    reply = session.ok("POST", f"/api/workspaces/{ws}/ask", json={"question": question, "document_id": document_id})
    if reply["notice"] == "model_unavailable":
        raise RuntimeError("answer model unavailable")
    return reply


def extraction(session, ws, doc_id):
    return session.ok("GET", f"/api/workspaces/{ws}/documents/{doc_id}/extraction")


def total(data):
    field = data["data"]["fields"].get("total")
    return field and field["value"]


def cited(reply):
    return ", ".join(f"{c['filename']} p.{c['page']}" for c in reply["citations"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--password", default=os.environ.get("DEMO_PASSWORD") or secrets.token_urlsafe(12))
    args = parser.parse_args()
    tag = secrets.token_hex(3)
    harbor, north = firm(args.base, args.password, tag, "Harbor"), firm(args.base, args.password, tag, "Northlight")
    juniper, meridian = workspace(harbor, "Juniper Transit"), workspace(harbor, "Meridian Venue Works")
    cedar, lab = workspace(north, "Cedar Fulfilment"), workspace(harbor, "OCR Lab")

    docs: dict[str, str] = {}
    plan = [(harbor, juniper, "01_Juniper_Transit"), (harbor, meridian, "02_Meridian_Venue_Works"),
            (north, cedar, "03_Cedar_Fulfilment")]
    for session, ws, folder in plan:
        for path in sorted((ROOT / folder).glob("*.pdf")):
            docs[path.name] = upload(session, ws, f"{folder}/{path.name}")["document_id"]
    for name in ("01_text_invoice.pdf", "03_scanned_invoice.png", "timber_invoice_handwritten_rotated.jpg"):
        docs[name] = upload(harbor, lab, f"04_OCR_And_Recovery/{name}")["document_id"]
    setup = [(s, ws, [docs[p.name] for p in (ROOT / folder).glob("*.pdf")]) for s, ws, folder in plan]
    setup.append((harbor, lab, [docs[n] for n in ("01_text_invoice.pdf", "03_scanned_invoice.png",
                                                  "timber_invoice_handwritten_rotated.jpg")]))
    for session, ws, ids in setup:
        try:
            finished = wait(session, ws, ids)
            for d in (finished[i] for i in ids):
                print(d["filename"], d["status"], d["error"] or "", flush=True)
        except TimeoutError as error:  # the checks that need these documents will fail and say so
            print(error, flush=True)

    def selectable():
        data = extraction(harbor, lab, docs["01_text_invoice.pdf"])
        rows = len(data["data"]["line_items"])
        return rows == 3 and total(data) == "11,890.00", f"{rows} rows, total {total(data)}"
    check("Extraction", "Selectable-text invoice", "01_text_invoice.pdf", "3 rows, total 11,890.00", selectable)

    def scanned():
        data = extraction(harbor, lab, docs["03_scanned_invoice.png"])
        codes = {w["code"] for w in data["warnings"]}
        rows = len(data["data"]["line_items"])
        return (rows == 3 and total(data) == "3,250.00" and {"total_mismatch", "handwritten_note"} <= codes,
                f"{rows} rows, total {total(data)}, warnings {sorted(codes)}")
    check("Extraction", "Scanned invoice with note", "03_scanned_invoice.png",
          "3 rows, total 3,250.00 kept, mismatch with rows (3,240) and handwritten note flagged", scanned)

    def timber():
        data = extraction(harbor, juniper, docs["02_timber_handwritten_scan.pdf"])
        rows = len(data["data"]["line_items"])
        codes = {w["code"] for w in data["warnings"]}
        return (rows == 24 and total(data) == "273,877.48" and {"total_mismatch", "handwritten_note"} <= codes,
                f"{rows} rows, total {total(data)}, warnings {sorted(codes)}")
    check("Extraction", "Two-page scanned table", "02_timber_handwritten_scan.pdf",
          "24 rows, printed total 273,877.48 kept, 75.00 mismatch and handwriting flagged", timber)

    def register():
        data = extraction(harbor, meridian, docs["04_GST_sectionwise_invoice_register.pdf"])
        rows = len(data["data"]["register_rows"])
        return rows == 173, f"{rows} register rows"
    check("Extraction", "Dense register", "04_GST_sectionwise_invoice_register.pdf", "173 rows", register)

    def juniper_suppliers():
        r = ask(harbor, juniper, "Who supplied our steel stock, timber and safety shoes? "
                                 "What GSTIN is listed for the timber supplier?")
        need = ["Northforge", "Cedarline", "Dockstep", "05DEMOX0205T1ZX"]
        missing = [n for n in need if n not in r["answer"]]
        return r["answered"] and not missing, f"missing {missing}; cited {cited(r)}; answer: {r['answer']}"
    check("Retrieval", "Juniper suppliers", "Juniper steel/timber/shoes question",
          "Northforge, Cedarline, Dockstep and 05DEMOX0205T1ZX, cited", juniper_suppliers)

    def meridian_chain():
        r = ask(harbor, meridian, "Who supplied our steel, who manufactured it, and what GSTIN belongs "
                                  "to the manufacturer?")
        files = {c["filename"] for c in r["citations"]}
        need = ["Rivetlane", "Arcbeam", "05DEMOX0105A1ZX"]
        missing = [n for n in need if n not in r["answer"]]
        separate = {"01_steel_distributor_invoice.pdf", "03_manufacturer_registration_scan.pdf"} <= files
        return (not missing and separate and "Northforge" not in r["answer"],
                f"missing {missing}; cited {cited(r)}; answer: {r['answer']}")
    check("Retrieval", "Seller vs manufacturer (same steel question, other client)", "Meridian steel question",
          "Rivetlane supplied, Arcbeam manufactured, GSTIN 05DEMOX0105A1ZX, two documents cited, no Juniper data",
          meridian_chain)

    def deadline():
        r = ask(north, cedar, "What is the claim deadline for a delayed temperature-controlled shipment? "
                              "Does the service notice state a different deadline, or does the agreement supply it?")
        pages = {(c["filename"], c["page"]) for c in r["citations"]}
        shown = r["answer"] + " " + str(r["conflicts"])
        ok = "14" in r["answer"] and "30" in shown and ("02_vendor_agreement_24_pages.pdf", 13) in pages \
            and ("02_vendor_agreement_24_pages.pdf", 1) in pages
        return ok, f"cited {cited(r)}; answer: {r['answer']}; differences: {r['conflicts']}"
    check("Retrieval", "Buried clause over generic deadline", "Cedar deadline question",
          "14 calendar days; the overridden 30-day rule shown; agreement pages 13 and 1 cited; notice states none", deadline)

    def unanswerable():
        r = ask(north, cedar, "What annual insurance premium does Cedar Fulfilment pay for its warehouse?")
        return not r["answered"] and not r["citations"], r["answer"]
    check("Retrieval", "Honest refusal", "Question about an insurance premium", "Not found in the indexed documents",
          unanswerable)

    def reuse():
        question = "Who is the carrier for shipment TC-7713?"
        first, second = ask(north, cedar, question), ask(north, cedar, "  who is THE carrier for shipment tc-7713 ")
        added = upload(north, cedar, "04_OCR_And_Recovery/01_text_invoice.pdf")["document_id"]
        wait(north, cedar, [added])
        third = ask(north, cedar, question)
        observed = (f"{first['cache']} v{first['index_version']}, {second['cache']} v{second['index_version']}, "
                    f"after new document {third['cache']} v{third['index_version']}")
        return ((first["cache"], second["cache"], third["cache"]) == ("miss", "hit", "miss")
                and third["index_version"] > second["index_version"]), observed
    check("Reuse", "Repeat query and invalidation", "Same question twice, then after a new upload",
          "miss, hit, miss with a higher index version", reuse)

    def duplicate_and_background():
        before = ask(harbor, lab, "Who supplied the dock labels?")
        new = upload(harbor, lab, "04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
        during = ask(harbor, lab, "Who supplied the cable trays?")
        busy = during["documents_still_processing"]
        other = ask(north, cedar, "Which shipment was delayed?")
        final = wait(harbor, lab, [new["document_id"]])[new["document_id"]]["status"]
        again = upload(harbor, lab, "04_OCR_And_Recovery/01_text_invoice.pdf", name="renamed.pdf")
        listed = harbor.ok("GET", f"/api/workspaces/{lab}/documents")["documents"]
        copies = sum(d["sha256"] == next(x["sha256"] for x in listed if x["id"] == docs["01_text_invoice.pdf"])
                     for d in listed)
        ok = before["answered"] and during["answered"] and other["answered"] and busy >= 1 \
            and final == "ready" and again["duplicate"] and copies == 1
        return ok, (f"answered while {busy} processing; other firm answered {other['answered']}; new file {final}; "
                    f"re-upload duplicate={again['duplicate']}, {copies} record")
    check("Recovery", "Query during processing and duplicate upload",
          "Upload a scan, query both firms, then upload same bytes under another name",
          "both firms answered, new file Ready, one record", duplicate_and_background)

    def corrupt():
        bad = upload(harbor, lab, "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")
        d = wait(harbor, lab, [bad["document_id"]])[bad["document_id"]]
        still = ask(harbor, lab, "Who supplied the safety tags?")["answered"]
        return (d["status"] == "failed" and d["failed_stage"] == "extraction" and still,
                f"{d['status']} at {d['failed_stage']}: {d['error']}; other search answered {still}")
    check("Recovery", "Damaged PDF", "corrupted_invoice_expected_failure.pdf",
          "Failed at extraction, other documents unaffected", corrupt)

    def transient():
        ws = workspace(harbor, "Fault Lab")
        doc = upload(harbor, ws, "04_OCR_And_Recovery/01_text_invoice.pdf", simulate_fault="indexing")["document_id"]
        d = wait(harbor, ws, [doc])[doc]
        return d["status"] == "ready" and d["attempts"] == 2, f"{d['status']} after {d['attempts']} indexing attempts"
    check("Recovery", "Simulated transient error (needs DEMO_FAULTS=1)", "Upload with a one-off indexing fault",
          "Retried automatically, Ready on attempt 2", transient)

    def isolation():
        codes = []
        invite = harbor.ok("POST", "/api/invites", json={"email": f"idle-{tag}@eval.example", "role": "accountant"})
        idle = Session(args.base)
        idle.ok("POST", "/api/invites/accept", json={"token": invite["invite_path"].rsplit("/", 1)[1],
                                                     "name": "Idle", "password": args.password})
        doc = docs["01_steel_tax_invoice.pdf"]
        for who in (idle, north):
            for path in (f"documents/{doc}/file", f"documents/{doc}/pages/1/image", f"documents/{doc}/export.json", "chat"):
                codes.append(who.get(f"/api/workspaces/{juniper}/{path}").status_code)
        return set(codes) == {404}, f"status codes {sorted(set(codes))} over {len(codes)} requests"
    check("Access", "Client links denied", "Unassigned colleague and other firm open Juniper links",
          "404 for every link", isolation)

    lines = [f"# Evaluation results\n\nRun {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC against `{args.base}`. "
             f"{sum(r[5] for r in RESULTS)}/{len(RESULTS)} passed.\n",
             "| # | Area | Check | Input | Expected | Observed | Result |", "|---|---|---|---|---|---|---|"]
    for n, (area, title, given, expected, observed, passed) in enumerate(RESULTS, 1):
        cell = str(observed).replace("|", "/").replace("\n", " ")[:600]
        lines.append(f"| {n} | {area} | {title} | {given} | {expected} | {cell} | {'Pass' if passed else '**Fail**'} |")
    (ROOT / "EVALUATION_RESULTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
