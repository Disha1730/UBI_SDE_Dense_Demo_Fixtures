import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, worker
from .routes import auth, chat, documents, workspaces

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_schema()
    stop = threading.Event()
    if config.RUN_WORKER:
        worker.start_threads(stop)
    yield
    stop.set()


app = FastAPI(title="Practice Desk", lifespan=lifespan)


@app.middleware("http")
async def security(request: Request, call_next):
    # A custom header cannot be sent cross-site without CORS approval, which is never given.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "practice-desk":
        return JSONResponse({"detail": "Missing X-Requested-With: practice-desk header"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/api/health")
def health():
    db.one("SELECT 1 AS ok")
    return {"ok": True}


for module in (auth, workspaces, documents, chat):
    app.include_router(module.router)

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
