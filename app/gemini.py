"""All calls to the external model go through here.

Invoked for: transcribing scanned/image pages, reading header fields and party roles,
embedding chunks and queries, and composing answers from retrieved evidence.
Failures are classified so the job queue knows whether retrying can help.
"""
import base64
import json
import threading
import time
from collections import deque

import httpx

from . import config

BASE = "https://generativelanguage.googleapis.com/v1beta/models"
EMBED_DIMS = 768


class TransientError(Exception):
    """Timeouts, rate limits, 5xx: worth retrying."""


class PermanentError(Exception):
    """Bad input or configuration: retrying cannot help."""


class Window:
    """At most `limit` items in any 60 seconds. The free tier counts every embedded text as a request."""

    def __init__(self):
        self._sent: deque = deque()  # (time, items)
        self._lock = threading.Lock()

    def acquire(self, items: int, limit: int):
        while True:
            with self._lock:
                now = time.monotonic()
                while self._sent and now - self._sent[0][0] >= 60:
                    self._sent.popleft()
                if not self._sent or sum(n for _, n in self._sent) + items <= limit:
                    self._sent.append((now, items))
                    return
                wait = 60 - (now - self._sent[0][0])
            time.sleep(wait)


def _daily_quota_spent(response) -> bool:
    try:
        return any("PerDay" in v.get("quotaId", "") for d in response.json()["error"]["details"]
                   for v in d.get("violations", []))
    except Exception:
        return False


def _retry_delay(response) -> float:
    """Seconds the provider asks us to wait after a 429, if it says."""
    try:
        for detail in response.json()["error"]["details"]:
            if "retryDelay" in detail:
                return float(detail["retryDelay"].rstrip("s"))
    except Exception:
        pass
    return 0.0


class GeminiClient:
    def __init__(self):
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self._embeddings = Window()

    def _throttle(self):
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next_slot - now)
            self._next_slot = max(now, self._next_slot) + 60.0 / max(config.GEMINI_RPM, 1)
        if wait:
            time.sleep(wait)

    def _post(self, url: str, body: dict, tries: int = 3, timeout: float | None = None,
              throttle: bool = True, patient: bool = True) -> dict:
        if not config.GEMINI_API_KEY:
            raise PermanentError("GEMINI_API_KEY is not configured on the server")
        last = ""
        for attempt in range(tries):
            if throttle:
                self._throttle()
            asked = 0.0
            try:
                r = httpx.post(url, json=body, headers={"x-goog-api-key": config.GEMINI_API_KEY},
                               timeout=timeout or config.GEMINI_TIMEOUT)
            except httpx.HTTPError as e:
                last = f"model request failed: {type(e).__name__}"
            else:
                if r.status_code == 200:
                    return r.json()
                last = f"model returned HTTP {r.status_code}"
                asked = _retry_delay(r) if r.status_code == 429 else 0.0
                if r.status_code == 429 and _daily_quota_spent(r):
                    # waiting seconds cannot help, so no retry loop; the user can retry after the reset
                    raise PermanentError("the model's daily free-tier quota is used up; retry after it resets")
                if r.status_code not in (408, 429, 500, 502, 503, 504):
                    try:
                        last += f": {r.json()['error']['message'][:200]}"
                    except Exception:
                        pass
                    raise PermanentError(last)
            if attempt < tries - 1:
                # a background job can wait as long as asked; a person waiting for an answer cannot
                time.sleep(max(5 * (attempt + 1), min(asked + 1, 65 if patient else 10)))
        raise TransientError(last)

    def generate_json(self, prompt: str, image: bytes | None = None, *, interactive: bool = False) -> dict:
        parts = [{"text": prompt}]
        if image:
            parts.append({"inline_data": {"mime_type": "image/png", "data": base64.b64encode(image).decode()}})
        data = self._post(
            f"{BASE}/{config.GEMINI_MODEL}:generateContent",
            {"contents": [{"parts": parts}],
             "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
            tries=2 if interactive else 3,
            patient=not interactive,
            timeout=45 if interactive else None,
        )
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]
                           if not p.get("thought"))
            return json.loads(text)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            raise TransientError(f"model returned an unusable response ({type(e).__name__})") from e

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        model = config.GEMINI_EMBED_MODEL
        out: list[list[float]] = []
        for start in range(0, len(texts), 40):
            batch = texts[start:start + 40]
            # indexing leaves headroom under the limit so that questions are never starved
            self._embeddings.acquire(len(batch), config.GEMINI_EMBED_RPM + (10 if query else 0))
            data = self._post(
                f"{BASE}/{model}:batchEmbedContents",
                {"requests": [{"model": f"models/{model}",
                               "content": {"parts": [{"text": t[:8000]}]},
                               "taskType": "RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT",
                               "outputDimensionality": EMBED_DIMS}
                              for t in batch]},
                tries=2 if query else 4,
                timeout=20 if query else 60,
                throttle=False,
                patient=not query,
            )
            out.extend(e["values"] for e in data["embeddings"])
        return out


client = GeminiClient()
