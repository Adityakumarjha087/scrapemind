import os
from contextlib import asynccontextmanager
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .agent import run
from .fetcher import FetchError

@asynccontextmanager
async def lifespan(_app):
    if os.getenv("SCRAPEMIND_PREWARM", "1") == "1":  # launch Chromium in the background so the first user skips the cold start
        from .renderer import warm
        threading.Thread(target=warm, daemon=True).start()
    yield


app = FastAPI(title="ScrapeMind", lifespan=lifespan)
STATIC = Path(__file__).parent / "static"


class Req(BaseModel):
    url: str
    render: str = "auto"


RATE_LIMIT = int(os.getenv("SCRAPEMIND_RATE_LIMIT", "30"))  # analyses per IP per hour
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()
_browser_slots = threading.BoundedSemaphore(int(os.getenv("SCRAPEMIND_MAX_BROWSERS", "1")))


def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        if len(_hits) > 5000:  # bound memory
            for k in [k for k, v in _hits.items() if not v][:1000]: _hits.pop(k, None)
    return False


@app.post("/api/analyze")
def analyze_url(req: Req, request: Request):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    if _rate_limited(ip):
        return JSONResponse({"error": f"Rate limit reached ({RATE_LIMIT} analyses per hour). Please try again later."}, status_code=429)
    try:
        mode = req.render if req.render in ("auto", "always", "never") else "auto"
        return run(req.url, mode)
    except FetchError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/health")
def health():
    ai_env = sorted(k for k in os.environ if "groq" in k.lower() or "anthropic" in k.lower())  # names only, never values
    return {"ok": True, "ai": {"groq_key_detected": bool(os.getenv("GROQ_API_KEY")), "claude_key_detected": bool(os.getenv("ANTHROPIC_API_KEY")),
                               "ai_related_env_names": ai_env}}


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
