"""Pages with a usable text layer: exact text and boxes from PyMuPDF, no model call.

A page is represented (by both this path and the vision path) as an ordered list of lines:
  {id, text, bbox:[x0,y0,x1,y1] as page fractions, kind, block, cells?, table?, confidence?}
kind: text | header (table header) | row (table row) | handwritten | illegible
"""
import pymupdf

GUTTER = 8  # points of whitespace that separate columns or bands


def needs_vision(page: pymupdf.Page) -> bool:
    chars = len(page.get_text("text").strip())
    if chars < 40:
        return bool(page.get_images() or page.get_drawings() or chars)
    area = abs(page.rect) or 1
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in page.get_image_info())
    return covered / area > 0.25 or any(a.type[1] in ("Ink", "FreeText", "Stamp") for a in page.annots() or [])


def _gap(items, lo, hi):
    """Widest empty strip along one axis; returns (width, cut position)."""
    best = (0.0, None)
    end = None
    for item in sorted(items, key=lambda i: i["rect"][lo]):
        start = item["rect"][lo]
        if end is not None and start - end > best[0]:
            best = (start - end, (start + end) / 2)
        end = item["rect"][hi] if end is None else max(end, item["rect"][hi])
    return best


def reading_order(items: list[dict]) -> list[dict]:
    """XY-cut: columns are read one after the other, full-width bands top to bottom."""
    if len(items) <= 1:
        return items
    xw, xc = _gap(items, 0, 2)
    if xw >= GUTTER:
        left = [i for i in items if i["rect"][0] < xc]
        right = [i for i in items if i["rect"][0] >= xc]
        return reading_order(left) + reading_order(right)
    yw, yc = _gap(items, 1, 3)
    if yw > 0:
        # cut at the widest horizontal gap, then look for columns again in each part
        top = [i for i in items if i["rect"][1] < yc]
        bottom = [i for i in items if i["rect"][1] >= yc]
        return reading_order(top) + reading_order(bottom)
    return sorted(items, key=lambda i: (round(i["rect"][1]), i["rect"][0]))


def extract_page(page: pymupdf.Page, page_no: int) -> list[dict]:
    items: list[dict] = []
    tables = page.find_tables().tables
    table_rects = [pymupdf.Rect(t.bbox) for t in tables]

    for t_index, table in enumerate(tables):
        rows = []
        for r_index, (row, cells) in enumerate(zip(table.rows, table.extract())):
            cells = [" ".join((c or "").split()) for c in cells]
            if not any(cells):
                continue
            filled = [c for c in cells if c]
            if r_index and len(cells) >= 3 and len(filled) == 1:
                # a lone cell under a wide table is a totals or note line, not a row
                rows.append({"rect": tuple(row.bbox), "kind": "text", "text": filled[0]})
            else:
                rows.append({"rect": tuple(row.bbox), "cells": cells, "table": t_index,
                             "kind": "header" if r_index == 0 else "row",
                             "text": " | ".join(cells)})
        items.append({"rect": tuple(table.bbox), "rows": rows})

    for b_index, block in enumerate(page.get_text("dict")["blocks"]):
        if block["type"] != 0:
            continue
        lines = []
        for line in block["lines"]:
            text = "".join(s["text"] for s in line["spans"]).strip()
            rect = pymupdf.Rect(line["bbox"])
            center = (rect.tl + rect.br) / 2
            if text and not any(center in tr for tr in table_rects):
                lines.append({"rect": tuple(rect), "text": text, "kind": "text", "block": b_index})
        if lines:
            x0 = min(l["rect"][0] for l in lines)
            y0 = min(l["rect"][1] for l in lines)
            x1 = max(l["rect"][2] for l in lines)
            y1 = max(l["rect"][3] for l in lines)
            items.append({"rect": (x0, y0, x1, y1), "rows": lines})

    out = []
    width, height = page.rect.width, page.rect.height
    for item in reading_order(items):
        for line in item["rows"]:
            r = pymupdf.Rect(line.pop("rect")) * page.rotation_matrix
            line["bbox"] = [round(r.x0 / width, 4), round(r.y0 / height, 4),
                            round(r.x1 / width, 4), round(r.y1 / height, 4)]
            line.setdefault("block", -1)
            line["id"] = f"p{page_no}l{len(out) + 1}"
            out.append(line)
    return out
