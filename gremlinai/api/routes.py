"""
GremlinAI — FastAPI routes (REST + WebSocket).
"""
from __future__ import annotations
import asyncio
import logging
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse

from pydantic import BaseModel
from gremlinai.config import settings
from gremlinai.db import db
from gremlinai.events import EventType, event_bus
from gremlinai.models import (
    AuthConfig, RunCreate, TestPlan, InteractionRequest,
    LiveInstructionRequest, LLMSettingsUpdate,
    SecurityScanRequest, LoadTestRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Per-run cancel events (run_id → asyncio.Event)
_cancel_events: dict[str, asyncio.Event] = {}


class PlanRequest(BaseModel):
    url: str
    story: str
    auth: AuthConfig | None = None


def _mask_key(key: str) -> str:
    # Only the last 4 characters are ever shown — enough to recognise a key,
    # not enough to help anyone who sees the screen or a screenshot.
    k = (key or "").strip()
    if not k:
        return ""
    return "••••••••" + k[-4:] if len(k) > 4 else "••••"


_ALLOWED_API_BASES = {
    "meta": {"https://api.meta.ai/v1"},
    "gemini": {"https://generativelanguage.googleapis.com/v1beta/openai/"},
    "openai": {"https://api.openai.com/v1"},
}


def _provider_has_key(provider: str) -> bool:
    if provider == "mock":
        return True
    if provider == "meta":
        return bool(settings.meta_api_key.strip())
    if provider == "gemini":
        return bool(settings.gemini_api_key.strip())
    if provider == "openai":
        return bool(settings.openai_api_key.strip())
    return False


def _models_for_provider(p: str) -> tuple[str, str]:
    if p == "meta":
        return settings.meta_model_fast or "muse-spark-1.3", settings.meta_model_vision or "muse-spark-1.3"
    if p == "gemini":
        return settings.gemini_model_fast or "gemini-flash-lite-latest", settings.gemini_model_vision or "gemini-flash-lite-latest"
    if p == "openai":
        return settings.openai_model_fast or "gpt-4o-mini", settings.openai_model_vision or "gpt-4o-mini"
    return "mock-fast", "mock-vision"


def _persist_env_updates(updates: dict[str, str]) -> None:
    """Update or append key=value entries in local .env safely."""
    env_path = Path(".env")
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        k, _ = line.split("=", 1)
        k_clean = k.strip()
        if k_clean in remaining:
            new_lines.append(f"{k_clean}={remaining.pop(k_clean)}")
        else:
            new_lines.append(line)
    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


# ── REST ──────────────────────────────────────────────────────────────────────

@router.get("/api/info")
async def provider_info():
    """Which provider/models are active and what they cost (shown in the UI header)."""
    from gremlinai.llm.router import price_for

    fp = settings.llm_fast_provider or settings.llm_provider
    vp = settings.llm_vision_provider or settings.llm_provider
    fast, vision = _models_for_provider(fp)[0], _models_for_provider(vp)[1]
    import os
    demo_url = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/demo/"
    return {
        "demo_url": demo_url,
        "provider": settings.llm_provider,
        "has_api_key": _provider_has_key(fp),
        "fast_provider": fp, "fast_model": fast, "fast_price": price_for(fast),
        "vision_provider": vp, "vision_model": vision, "vision_price": price_for(vision),
    }


@router.get("/api/settings")
async def get_llm_settings():
    """Return current LLM configuration with masked API keys (never raw secrets)."""
    return {
        "llm_provider": settings.llm_provider,
        "reasoning_effort_fast": settings.llm_reasoning_effort_fast,
        "reasoning_effort_vision": settings.llm_reasoning_effort_vision,
        "max_cost_usd_per_run": settings.max_cost_usd_per_run,
        "providers": {
            "meta": {
                "has_key": bool(settings.meta_api_key.strip()),
                "key_preview": _mask_key(settings.meta_api_key),
                "api_base": settings.meta_api_base or "https://api.meta.ai/v1",
                "model_fast": settings.meta_model_fast or "muse-spark-1.3",
                "model_vision": settings.meta_model_vision or "muse-spark-1.3",
            },
            "gemini": {
                "has_key": bool(settings.gemini_api_key.strip()),
                "key_preview": _mask_key(settings.gemini_api_key),
                "api_base": settings.gemini_base_url or "https://generativelanguage.googleapis.com/v1beta/openai/",
                "model_fast": settings.gemini_model_fast or "gemini-flash-lite-latest",
                "model_vision": settings.gemini_model_vision or "gemini-flash-lite-latest",
            },
            "openai": {
                "has_key": bool(settings.openai_api_key.strip()),
                "key_preview": _mask_key(settings.openai_api_key),
                "api_base": settings.openai_base_url or "https://api.openai.com/v1",
                "model_fast": settings.openai_model_fast or "gpt-4o-mini",
                "model_vision": settings.openai_model_vision or "gpt-4o-mini",
            },
            "mock": {
                "has_key": True,
                "key_preview": "No key required",
                "api_base": "",
                "model_fast": "mock-fast",
                "model_vision": "mock-vision",
            },
        },
    }


@router.post("/api/settings")
async def update_llm_settings(body: LLMSettingsUpdate):
    """Update active LLM provider, models, base URL, and API key from the UI."""
    env_updates: dict[str, str] = {}

    if body.llm_provider is not None:
        settings.llm_provider = body.llm_provider
        # Clear role overrides so UI provider selection takes effect cleanly
        settings.llm_fast_provider = ""
        settings.llm_vision_provider = ""
        env_updates["LLM_PROVIDER"] = body.llm_provider

    prov = settings.llm_provider

    if prov == "meta":
        if body.api_key is not None and body.api_key.strip():
            settings.meta_api_key = body.api_key.strip()
            env_updates["META_API_KEY"] = settings.meta_api_key
        if body.api_base is not None and body.api_base.strip():
            candidate = body.api_base.strip()
            if candidate not in _ALLOWED_API_BASES["meta"]:
                raise HTTPException(400, "That API base URL isn't recognised for Meta. "
                                          "Changing it could leak your key to another server.")
            settings.meta_api_base = candidate
            env_updates["META_API_BASE"] = settings.meta_api_base
        if body.model_fast is not None and body.model_fast.strip():
            settings.meta_model_fast = body.model_fast.strip()
            env_updates["META_MODEL_FAST"] = settings.meta_model_fast
        if body.model_vision is not None and body.model_vision.strip():
            settings.meta_model_vision = body.model_vision.strip()
            env_updates["META_MODEL_VISION"] = settings.meta_model_vision
    elif prov == "gemini":
        if body.api_key is not None and body.api_key.strip():
            settings.gemini_api_key = body.api_key.strip()
            env_updates["GEMINI_API_KEY"] = settings.gemini_api_key
        if body.api_base is not None and body.api_base.strip():
            candidate = body.api_base.strip()
            if candidate not in _ALLOWED_API_BASES["gemini"]:
                raise HTTPException(400, "That API base URL isn't recognised for Gemini. "
                                          "Changing it could leak your key to another server.")
            settings.gemini_base_url = candidate
            env_updates["GEMINI_BASE_URL"] = settings.gemini_base_url
        if body.model_fast is not None and body.model_fast.strip():
            settings.gemini_model_fast = body.model_fast.strip()
            env_updates["GEMINI_MODEL_FAST"] = settings.gemini_model_fast
        if body.model_vision is not None and body.model_vision.strip():
            settings.gemini_model_vision = body.model_vision.strip()
            env_updates["GEMINI_MODEL_VISION"] = settings.gemini_model_vision
    elif prov == "openai":
        if body.api_key is not None and body.api_key.strip():
            settings.openai_api_key = body.api_key.strip()
            env_updates["OPENAI_API_KEY"] = settings.openai_api_key
        if body.api_base is not None and body.api_base.strip():
            candidate = body.api_base.strip()
            if candidate not in _ALLOWED_API_BASES["openai"] and not candidate.startswith("https://"):
                raise HTTPException(400, "A custom OpenAI-compatible base URL must use https://.")
            settings.openai_base_url = candidate
            env_updates["OPENAI_BASE_URL"] = settings.openai_base_url
        if body.model_fast is not None and body.model_fast.strip():
            settings.openai_model_fast = body.model_fast.strip()
            env_updates["OPENAI_MODEL_FAST"] = settings.openai_model_fast
        if body.model_vision is not None and body.model_vision.strip():
            settings.openai_model_vision = body.model_vision.strip()
            env_updates["OPENAI_MODEL_VISION"] = settings.openai_model_vision

    if body.reasoning_effort_fast is not None:
        settings.llm_reasoning_effort_fast = body.reasoning_effort_fast
        env_updates["LLM_REASONING_EFFORT_FAST"] = body.reasoning_effort_fast
    if body.reasoning_effort_vision is not None:
        settings.llm_reasoning_effort_vision = body.reasoning_effort_vision
        env_updates["LLM_REASONING_EFFORT_VISION"] = body.reasoning_effort_vision
    if body.max_cost_usd_per_run is not None:
        settings.max_cost_usd_per_run = body.max_cost_usd_per_run
        env_updates["MAX_COST_USD_PER_RUN"] = str(body.max_cost_usd_per_run)

    if body.persist_env and env_updates:
        try:
            _persist_env_updates(env_updates)
        except Exception as exc:
            logger.warning("Could not persist .env updates: %s", exc)

    info = await provider_info()
    full_settings = await get_llm_settings()
    return {"ok": True, "info": info, "settings": full_settings}


@router.post("/api/plan")
async def generate_plan_preview(body: PlanRequest):
    """
    Generate an editable test plan without running tests yet.
    Allows user to review, edit, add or remove steps before execution.
    """
    from gremlinai.agent.planner import plan
    from gremlinai.llm.router import LLMRouter
    router_llm = LLMRouter(settings)
    try:
        test_plan = await plan(body.story, router_llm, body.auth)
        return test_plan.model_dump()
    except Exception as exc:
        logger.exception("Failed to generate test plan: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to generate test plan: {str(exc)}")
    finally:
        await router_llm.aclose()


@router.post("/api/runs")
async def create_run(body: RunCreate, background_tasks: BackgroundTasks):
    run_id = str(uuid4())
    cancel = asyncio.Event()
    _cancel_events[run_id] = cancel

    auth = body.auth
    initial_status = "interactive" if body.run_mode == "interactive" else "planning"
    await db.create_run(
        run_id=run_id,
        url=body.url,
        story=body.story or body.instruction or f"Run ({body.run_mode})",
        auth_mode=auth.mode if auth else "none",
        auth_username=auth.username if auth else "",
        auth_login_url=auth.login_url or "" if auth else "",
    )

    from gremlinai.agent.runner import execute_run
    background_tasks.add_task(execute_run, run_id, body, settings, event_bus, cancel, db)

    return {"run_id": run_id, "status": initial_status}


@router.post("/api/runs/{run_id}/interact")
async def interact_run(run_id: str, body: InteractionRequest):
    """Direct mouse, wheel, keyboard, or navigation action on the live browser."""
    from gremlinai.agent.runner import execute_live_interaction
    res = await execute_live_interaction(
        run_id,
        action=body.action,
        x=body.x,
        y=body.y,
        delta_x=body.delta_x,
        delta_y=body.delta_y,
        text=body.text,
        key=body.key,
        url=body.url,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Interaction failed"))
    return res


@router.post("/api/runs/{run_id}/instruct")
async def instruct_run(run_id: str, body: LiveInstructionRequest):
    """Execute a direct live instruction or task on the running browser session."""
    from gremlinai.agent.runner import execute_live_instruction
    res = await execute_live_instruction(
        run_id,
        instruction=body.instruction,
        expected=body.expected,
        mode=body.mode,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Live instruction failed"))
    return res


@router.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    row = await db.get_run(run_id)
    if not row:
        raise HTTPException(status_code=404, detail="Run not found")
    steps = await db.get_step_results(run_id)
    bugs = await db.get_bug_reports(run_id)
    return {**row, "step_results": steps, "bug_reports": bugs}


@router.post("/api/runs/{run_id}/stop")
async def stop_run(run_id: str):
    if run_id in _cancel_events:
        _cancel_events[run_id].set()
        return {"status": "cancelling"}
    raise HTTPException(status_code=404, detail="Run not found or already completed")


@router.get("/api/runs/{run_id}/report")
async def get_report(run_id: str):
    from pathlib import Path
    html_path = Path("runs") / run_id / "signoff_report.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="Report not yet generated")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@router.get("/api/runs/{run_id}/report.pdf")
async def get_report_pdf(run_id: str):
    from pathlib import Path
    pdf_path = Path("runs") / run_id / "signoff_report.pdf"
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="PDF not yet generated")
    return FileResponse(str(pdf_path), media_type="application/pdf")


@router.post("/api/bugs/{bug_id}/github")
async def export_github(bug_id: str):
    if not settings.github_token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN not configured")

    row = await db.get_bug(bug_id)
    if not row:
        raise HTTPException(status_code=404, detail="Bug not found")

    import json
    from gremlinai.models import BugReport
    from gremlinai.reporting.github import create_issue, GitHubNotConfigured

    bug = BugReport(
        id=row["id"],
        run_id=row["run_id"],
        step_id=row["step_id"],
        criterion_id=row.get("criterion_id"),
        title=row["title"],
        severity=row["severity"],
        repro_steps=json.loads(row["repro_steps_json"] or "[]"),
        expected=row["expected"],
        actual=row["actual"],
        screenshot_annotated=row["screenshot_annotated"] or "",
        console_errors=json.loads(row["console_errors_json"] or "[]"),
        failed_requests=json.loads(row["failed_requests_json"] or "[]"),
        page_url=row["page_url"] or "",
    )

    try:
        url = await create_issue(bug, settings.github_token, settings.github_repo)
        return {"issue_url": url}
    except GitHubNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/runs/{run_id}/pause")
async def pause_run(run_id: str):
    """Pauses between steps (takes effect at the next step boundary, not
    mid-action). Use live click/type/instruct while paused, then /resume."""
    from gremlinai.agent.runner import get_active_session
    session = get_active_session(run_id)
    if not session:
        raise HTTPException(status_code=404, detail="No active session for this run.")
    session["resume_event"].clear()
    await session["bus"].publish_simple(run_id, EventType.RUN_PAUSED, {"reason": "manual"})
    return {"ok": True}


@router.post("/api/runs/{run_id}/resume")
async def resume_run(run_id: str):
    """Resumes a paused run — whether paused manually, or automatically after
    the AI got stuck on a step (an AWAITING_USER event). Continues with the
    next step in the original plan; nothing is re-planned or lost."""
    from gremlinai.agent.runner import get_active_session
    session = get_active_session(run_id)
    if not session:
        raise HTTPException(status_code=404, detail="No active session for this run.")
    session["resume_event"].set()
    await session["bus"].publish_simple(run_id, EventType.RUN_RESUMED, {})
    return {"ok": True}


# ── Security: tamper checks + load check ────────────────────────────────────
# Both of these actually send traffic to a live site (tampered requests, or a
# burst of concurrent requests), so both REQUIRE confirmed_authorized=true.
# This is not a full penetration test — see each module's docstring.

def _require_authorization(confirmed: bool) -> None:
    if not confirmed:
        raise HTTPException(
            status_code=403,
            detail="Confirm you are authorised to test this URL before running a security "
                   "or load check (tick the authorization checkbox).",
        )


@router.post("/api/security/tamper")
async def security_tamper_scan(body: SecurityScanRequest):
    """Runs three detection-only checks against a site the caller has confirmed
    they're authorised to test: request tampering, exposed debug/admin
    surfaces, and unescaped-reflection (XSS-shaped) probes. None of these
    execute code or commands on the target — see each result's "note"."""
    _require_authorization(body.confirmed_authorized)
    from gremlinai.security.scan import run_tamper_scan
    try:
        return await run_tamper_scan(
            url=body.url, username=body.username, password=body.password, login_url=body.login_url)
    except Exception as exc:
        logger.exception("Security scan failed")
        raise HTTPException(status_code=500, detail=f"Security scan failed: {exc}")


@router.post("/api/security/loadtest")
async def security_load_test(body: LoadTestRequest):
    """Single url (body.url) or several endpoints at once (body.targets) — the
    latter spreads the same capped concurrency across all of them, a closer
    approximation of real traffic than hammering one URL."""
    _require_authorization(body.confirmed_authorized)
    from gremlinai.security.loadtest import RequestSpec, run_multi_load_check
    if body.targets:
        specs = [RequestSpec(method=t.method, url=t.url, json_body=t.json_body) for t in body.targets]
    elif body.url:
        specs = [RequestSpec(method=body.method, url=body.url, json_body=body.json_body)]
    else:
        raise HTTPException(status_code=400, detail="Give at least one URL (url or targets).")
    result = await run_multi_load_check(specs, concurrency=body.concurrency, duration_s=body.duration_s)
    return result.summary()


# ── WebSocket ─────────────────────────────────────────────────────────────────

@router.websocket("/ws/runs/{run_id}")
async def ws_run(websocket: WebSocket, run_id: str):
    q = event_bus.subscribe(run_id)
    await websocket.accept()

    # Async receiver for client-sent interaction events over WebSocket
    async def _client_receiver():
        from gremlinai.agent.runner import execute_live_interaction
        try:
            while True:
                msg = await websocket.receive_json()
                if msg.get("type") == "interact":
                    await execute_live_interaction(
                        run_id,
                        action=msg.get("action", "click"),
                        x=msg.get("x"),
                        y=msg.get("y"),
                        delta_x=msg.get("delta_x", 0),
                        delta_y=msg.get("delta_y", 0),
                        text=msg.get("text"),
                        key=msg.get("key"),
                    )
        except Exception:
            pass

    recv_task = asyncio.create_task(_client_receiver())

    try:
        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=30)
            except asyncio.TimeoutError:
                # Send a keepalive ping
                try:
                    await websocket.send_text('{"type":"ping"}')
                except Exception:
                    break
                continue

            try:
                await websocket.send_text(event.model_dump_json())
            except Exception:
                break

            if event.type == EventType.RUN_ERROR:
                break
    except WebSocketDisconnect:
        pass
    finally:
        recv_task.cancel()
        event_bus.unsubscribe(run_id, q)


@router.get("/api/runs/{run_id}/download/{kind}")
async def download_report(run_id: str, kind: str):
    """Download the sign-off report as an attachment (kind = html | pdf)."""
    from fastapi import HTTPException
    from fastapi.responses import FileResponse
    if kind not in ("html", "pdf"):
        raise HTTPException(404, "Unknown format")
    path = Path("runs") / run_id / f"signoff_report.{kind}"
    if not path.exists():
        raise HTTPException(404, f"{kind.upper()} report not available")
    media = "text/html" if kind == "html" else "application/pdf"
    return FileResponse(path, media_type=media, filename=f"GremlinAI_signoff_{run_id[:8]}.{kind}")
