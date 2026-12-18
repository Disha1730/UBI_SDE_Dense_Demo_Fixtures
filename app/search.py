"""Hybrid retrieval (full text + embeddings) over Ready documents of one client workspace."""
import math
import re
import time

from . import config, db, gemini
from .cache import evidence_cache

RETRIEVAL_VERSION = "r3"  # bump when ranking or context assembly changes
TOP_K, PER_DOCUMENT = 14, 6
CONTEXT_CHARS = 900
# "...overrides the deadline in Section 01": the overridden clause is evidence too, however it is worded
REFERENCE = re.compile(r"(?i)\b(?:overrid|amend|supersed|replac|notwithstanding|modif|in place of)\w*"
                       r"[^.;]{0,120}?\b(?:section|clause)\s+0*(\d{1,2})\b")
SECTION_NUMBER = re.compile(r"^0*(\d{1,2})\.")


def cache_key(workspace: dict, document_id, question: str) -> tuple:
    normalised = " ".join(re.sub(r"[^\w\s%-]", " ", question.lower()).split())
    return (str(workspace["firm_id"]), str(workspace["id"]), workspace["index_version"],
            str(document_id or "all"), normalised, config.GEMINI_EMBED_MODEL, RETRIEVAL_VERSION)


def _load(workspace: dict, question: str, document_id) -> list[dict]:
    return db.many(
        """WITH q AS (SELECT NULLIF(replace(plainto_tsquery('english', %s)::text, '&', '|'), '')::tsquery AS query)
           SELECT c.id, c.document_id, c.page_no, c.ord, c.section, c.text, c.lines, c.is_key, c.embedding,
                  d.filename, d.doc_type, COALESCE(ts_rank_cd(c.tsv, q.query, 1), 0) AS rank
           FROM chunks c JOIN documents d ON d.id = c.document_id CROSS JOIN q
           WHERE c.firm_id = %s AND c.workspace_id = %s AND d.status = 'ready'
             AND (%s::uuid IS NULL OR c.document_id = %s::uuid)
           ORDER BY c.document_id, c.ord""",
        question, workspace["firm_id"], workspace["id"], document_id, document_id)


def _rank(chunks: list[dict], query_vector: list[float] | None) -> list[dict]:
    scores: dict[int, float] = {}
    lexical = sorted((c for c in chunks if c["rank"] > 0), key=lambda c: -c["rank"])
    lists = [lexical]
    if query_vector:
        norm = math.sqrt(math.sumprod(query_vector, query_vector)) or 1.0
        similarity = {c["id"]: math.sumprod(query_vector, c["embedding"]) / norm for c in chunks if c["embedding"]}
        lists.append(sorted((c for c in chunks if c["id"] in similarity), key=lambda c: -similarity[c["id"]]))
    for ranked in lists:  # reciprocal rank fusion
        for position, chunk in enumerate(ranked[:100]):
            scores[chunk["id"]] = scores.get(chunk["id"], 0) + 1 / (60 + position)
    return sorted((c for c in chunks if c["id"] in scores), key=lambda c: (-scores[c["id"]], c["id"]))


def _select(chunks: list[dict], ranked: list[dict], single_document: bool) -> list[dict]:
    selected, seen_text, per_document = [], set(), {}
    limit = TOP_K if single_document else PER_DOCUMENT
    for chunk in ranked:
        signature = (chunk["document_id"], re.sub(r"\d+", "#", chunk["text"]))
        if signature in seen_text or per_document.get(chunk["document_id"], 0) >= limit:
            continue
        seen_text.add(signature)
        per_document[chunk["document_id"]] = per_document.get(chunk["document_id"], 0) + 1
        selected.append(chunk)
        if len(selected) >= TOP_K:
            break
    # Party / GSTIN blocks of the matched documents, so roles can be told apart.
    documents = list(dict.fromkeys(c["document_id"] for c in selected))[:5]
    for document in documents:
        extra = 0
        for chunk in chunks:
            signature = (document, re.sub(r"\d+", "#", chunk["text"]))
            if chunk["document_id"] == document and chunk["is_key"] and signature not in seen_text and extra < 4:
                seen_text.add(signature)
                selected.append(chunk)
                extra += 1
    return selected


def _referenced(chunks: list[dict], selected: list[dict]) -> list[dict]:
    """Clauses that a selected passage says it overrides or amends, from the same document."""
    have = {c["id"] for c in selected}
    found = []
    for hit in selected[:8]:
        match = REFERENCE.search(hit["text"])
        if not match:
            continue
        words = set(re.findall(r"[a-z]{4,}|\d+", hit["text"].lower()))
        candidates = []
        for chunk in chunks:
            number = SECTION_NUMBER.match(chunk["section"])
            if chunk["document_id"] == hit["document_id"] and number and number.group(1) == match.group(1) \
                    and chunk["id"] != hit["id"]:
                own = set(re.findall(r"[a-z]{4,}|\d+", chunk["text"].lower()))
                candidates.append((len(words & own) / (len(own) ** 0.5 or 1), chunk))
        candidates.sort(key=lambda pair: -pair[0])
        if candidates:
            hit["refers_to"] = candidates[0][1]["id"]  # the closest match is the clause being overridden
        for _, chunk in candidates[:2]:
            if chunk["id"] not in have:
                have.add(chunk["id"])
                found.append(chunk)
    return found


def _context(chunks: list[dict], hit: dict) -> str:
    """The parent section around the matching line, never the whole document."""
    near = [c for c in chunks if c["document_id"] == hit["document_id"]
            and c["section"] == hit["section"] and abs(c["ord"] - hit["ord"]) <= 2]
    return " ".join(c["text"] for c in near)[:CONTEXT_CHARS]


def retrieve(workspace: dict, question: str, document_id=None) -> dict:
    key = cache_key(workspace, document_id, question)
    cached = evidence_cache.get(key)
    if cached is not None:
        return {**cached, "cache": "hit"}

    started = time.perf_counter()
    chunks = _load(workspace, question, document_id)
    degraded = False
    query_vector = None
    if chunks:
        try:
            query_vector = gemini.client.embed([question], query=True)[0]
        except (gemini.TransientError, gemini.PermanentError):
            degraded = True  # keyword search still works
    evidence = []
    selected = _select(chunks, _rank(chunks, query_vector), bool(document_id))
    # referenced clauses go early so the prompt size cap never drops them
    selected[3:3] = _referenced(chunks, selected)
    for chunk in selected:
        evidence.append({
            "chunk_id": chunk["id"], "document_id": str(chunk["document_id"]), "filename": chunk["filename"],
            "doc_type": chunk["doc_type"], "page": chunk["page_no"], "section": chunk["section"],
            "passage": chunk["text"], "context": _context(chunks, chunk), "lines": chunk["lines"],
            "refers_to": chunk.get("refers_to"),
        })
    result = {"evidence": evidence, "degraded": degraded, "index_version": workspace["index_version"],
              "computed_ms": round((time.perf_counter() - started) * 1000)}
    if not degraded:
        evidence_cache.put(key, result)
    return {**result, "cache": "miss"}
