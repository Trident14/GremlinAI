"""
GremlinAI — FastAPI application entry point.
"""
from __future__ import annotations
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from starlette.types import Scope


class _SafeRunsFiles(StaticFiles):
    """Serves screenshots/reports from /runs but blocks session secrets.

    auth_state.json holds a live login session (cookies) for a run; it must
    never be reachable over the public static mount, even briefly while a
    run is in progress.
    """

    async def get_response(self, path: str, scope: Scope):
        if path.endswith("auth_state.json") or ".." in path:
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)

from gremlinai.api.routes import router
from gremlinai.db import db
from gremlinai.config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="GremlinAI", version="0.1.0")

# Mount static web files
_WEB_DIR = Path(__file__).parent / "web"
app.mount("/static", StaticFiles(directory=str(_WEB_DIR)), name="static")
app.mount("/demo", StaticFiles(directory=str(_WEB_DIR / "demo"), html=True), name="demo")  # built-in test site

# Mount runs directory for artifacts, screenshots & reports
_RUNS_DIR = Path("runs")
_RUNS_DIR.mkdir(exist_ok=True)
app.mount("/runs", _SafeRunsFiles(directory=str(_RUNS_DIR)), name="runs")

# Include all API routes
app.include_router(router)


@app.on_event("startup")
async def startup():
    Path("runs").mkdir(exist_ok=True)
    await db.init()
    logger.info(
        "GremlinAI started — provider=%s | fast=%s | vision=%s",
        settings.llm_provider,
        settings.gemini_model_fast if settings.llm_provider == "gemini"
            else (settings.meta_model_fast if settings.llm_provider == "meta" else "mock"),
        settings.gemini_model_vision if settings.llm_provider == "gemini"
            else (settings.meta_model_vision if settings.llm_provider == "meta" else "mock"),
    )


@app.get("/", response_class=HTMLResponse)
async def index():
    return (_WEB_DIR / "index.html").read_text(encoding="utf-8")
