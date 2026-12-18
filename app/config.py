"""Configuration from environment variables (a local .env file is read if present)."""
import os
from pathlib import Path

_env = Path(__file__).resolve().parent.parent / ".env"
if _env.exists():
    for _line in _env.read_text(encoding="utf-8-sig").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"'))


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name) or default)


DATABASE_URL = os.environ.get("DATABASE_URL") or "postgresql://practice:practice@localhost:5433/practice"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
GEMINI_EMBED_MODEL = os.environ.get("GEMINI_EMBED_MODEL") or "gemini-embedding-2"
GEMINI_RPM = _int("GEMINI_RPM", 10)
GEMINI_EMBED_RPM = _int("GEMINI_EMBED_RPM", 85)  # texts per minute
GEMINI_TIMEOUT = _int("GEMINI_TIMEOUT", 120)
RUN_WORKER = os.environ.get("RUN_WORKER", "1") == "1"
WORKER_THREADS = _int("WORKER_THREADS", 2)
DEMO_FAULTS = os.environ.get("DEMO_FAULTS", "0") == "1"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"

# Input limits (documented in README)
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100
MAX_IMAGE_PIXELS = 40_000_000
MAX_PDFS_PER_WORKSPACE = 50
MAX_IMAGES_PER_WORKSPACE = 50

# Jobs
MAX_ATTEMPTS = 3
LEASE_SECONDS = 90
RETRY_BACKOFF_SECONDS = _int("RETRY_BACKOFF_SECONDS", 15)
MAX_RUNNING_PER_FIRM = 1

# Search
CACHE_MAX_ENTRIES = 256
CACHE_TTL_SECONDS = 600
