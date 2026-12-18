"""Splits a document into clause / row level chunks that remember their section and source boxes."""
import math
import re
from collections import Counter

from psycopg.types.json import Jsonb

from . import gemini

HEADING = re.compile(r"^(\d{1,2}(\.\d{1,2})*\.?)\s+[A-Z]")
KEY = re.compile(r"(?i)gstin|manufactur|legal name|supplier|seller|billed from|bill(ed)? to|registration|amount due")
MAX_CHARS = 700
GROUP_CHARS = 1200  # text covered by one embedding


def _is_heading(text: str) -> bool:
    if len(text) > 90:
        return False
    letters = [c for c in text if c.isalpha()]
    return bool(HEADING.match(text)) or (len(letters) >= 5 and text.upper() == text and ":" not in text)


def _boilerplate(pages: dict[int, list[dict]]) -> set[str]:
    """Running headers and footers of long documents, indexed once instead of on every page."""
    if len(pages) < 3:
        return set()
    seen: Counter = Counter()
    for lines in pages.values():
        seen.update({re.sub(r"\d+", "#", l["text"]) for l in lines
                     if l["bbox"][1] < 0.1 or l["bbox"][3] > 0.92})
    return {text for text, count in seen.items() if count > len(pages) / 2}


def build_chunks(pages: dict[int, list[dict]]) -> list[dict]:
    chunks: list[dict] = []
    boilerplate = _boilerplate(pages)
    section, subsection = "", ""

    for page_no, lines in sorted(pages.items()):
        group: list[dict] = []
        headers: dict[int, list[str]] = {}

        def title():
            return " > ".join(p for p in (section, subsection) if p)

        def add(text, used):
            chunks.append({"page_no": page_no, "ord": len(chunks), "section": title(), "text": text,
                           "lines": [{"id": l["id"], "text": l["text"], "bbox": l["bbox"]} for l in used],
                           "is_key": bool(KEY.search(text))})

        def flush():
            if group:
                add(" ".join(l["text"] for l in group), list(group))
                group.clear()

        for line in lines:
            kind, text = line["kind"], line["text"]
            if page_no > min(pages) and re.sub(r"\d+", "#", text) in boilerplate:
                continue
            if kind == "header":
                flush()
                headers[line.get("table", 0)] = line.get("cells", [])
                continue
            if kind == "row":
                flush()
                header = headers.get(line.get("table", 0), [])
                cells = line.get("cells", [])
                pairs = [f"{header[i]}: {c}" if i < len(header) and header[i] else c
                         for i, c in enumerate(cells) if c]
                add("; ".join(pairs), [line])
                continue
            if kind in ("handwritten", "illegible"):
                flush()
                add(("Handwritten note: " if kind == "handwritten" else "Illegible mark: ") + text, [line])
                continue
            if _is_heading(text):
                flush()
                number = HEADING.match(text)
                if number and "." in number.group(1).rstrip("."):
                    subsection = text
                else:
                    section, subsection = text, ""
                group.append(line)  # keep the heading words searchable and citable
                continue
            if group:
                last = group[-1]
                height = max(last["bbox"][3] - last["bbox"][1], 0.008)
                new_block = (line.get("block") != last.get("block") if line.get("block", -1) >= 0
                             else line["bbox"][1] - last["bbox"][3] > height * 1.2
                             or abs(line["bbox"][0] - last["bbox"][0]) > 0.15)
                only_heading = len(group) == 1 and _is_heading(last["text"])
                if (new_block and not only_heading) or sum(len(l["text"]) for l in group) > MAX_CHARS:
                    flush()
            group.append(line)
        flush()
    return chunks


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def embedding_groups(chunks: list[dict]) -> list[list[dict]]:
    """Neighbouring chunks of one clause or table share one vector; keyword rank picks the exact line."""
    groups: list[list[dict]] = []
    size = 0
    for chunk in chunks:
        previous = groups[-1][-1] if groups else None
        same = previous and (previous["page_no"], previous["section"]) == (chunk["page_no"], chunk["section"])
        if same and size + len(chunk["text"]) <= GROUP_CHARS:
            groups[-1].append(chunk)
            size += len(chunk["text"])
        else:
            groups.append([chunk])
            size = len(chunk["text"])
    return groups


def embed_chunks(chunks: list[dict], filename: str) -> None:
    groups = embedding_groups(chunks)
    texts = [f"{filename}\n{g[0]['section']}\n" + "\n".join(c["text"] for c in g) for g in groups]
    for group, vector in zip(groups, gemini.client.embed(texts), strict=True):
        unit = _unit(vector)
        for chunk in group:
            chunk["embedding"] = unit


def replace_chunks(conn, doc: dict, chunks: list[dict]) -> None:
    """Delete-then-insert inside the caller's transaction, so a retry never duplicates."""
    conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc["id"],))
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO chunks (document_id, workspace_id, firm_id, page_no, ord, section, text, lines,
                                   is_key, embedding)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(doc["id"], doc["workspace_id"], doc["firm_id"], c["page_no"], c["ord"], c["section"], c["text"],
              Jsonb(c["lines"]), c["is_key"], c["embedding"]) for c in chunks],
        )
