"""api.py — FastAPI REST API server for AutoGUI.

Exposes the AutoGUI Agent as a network-accessible API so that external
processes, web UIs, and automation scripts can submit desktop tasks,
stream live events, and inspect task history — without coupling to the
Textual TUI or the CLI entry point.

Quick start::

    # With config.json already present:
    python api.py

    # Without a config file — use environment variables:
    OPENWEBUI_BASE_URL=http://localhost:3000 \\
    OPENWEBUI_API_KEY=sk-... \\
    OPENWEBUI_MODEL=llama3.1:70b \\
    python api.py

    # Test without a real desktop or OpenWebUI instance:
    AUTOGUI_DRY_RUN=true python api.py

Environment variables
---------------------
AUTOGUI_CONFIG      Path to config.json (default: ``config.json``).
                    An empty string is treated as "no config file".
AUTOGUI_DRY_RUN     ``true`` forces all tasks through DryRunAgent.
AUTOGUI_API_PORT    Listening port (default: ``8002``).
AUTOGUI_API_HOST    Bind address (default: ``127.0.0.1``).
                    The default binds to loopback only.  Set
                    ``AUTOGUI_API_HOST=0.0.0.0`` to explicitly opt in to
                    exposing the API on all interfaces (e.g. for Docker
                    deployments where the container boundary provides
                    isolation).  The API takes the GUI service key (X-Service-Key) on
                    every route but /api/healthz — a
                    prominent warning is logged whenever the effective
                    bind address is not loopback.
OPENWEBUI_BASE_URL  OpenWebUI base URL when no config file is present.
OPENWEBUI_API_KEY   API key when no config file is present.
OPENWEBUI_MODEL     Model name when no config file is present.

All HTTP responses follow the shape ``{ok: true|false, ...}``.
Errors follow ``{ok: false, error: {code: str, message: str}}``.

No authentication is enforced — this API is designed to run inside a
trusted network boundary.  The default loopback bind keeps it local;
opting in to ``0.0.0.0`` is safe only when the surrounding runtime
(container, VM, firewall) provides the isolation.  Do not expose it to
untrusted networks without adding your own auth layer.
"""

import asyncio
import json
import logging
import logging.handlers
import os
import secrets
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

import service_key
from agent.control import ControlRequest

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _setup_api_logging() -> None:
    """Configure file + stderr logging when not already set up by main.py.

    When api.py is imported by main.py the root logger already has a
    RotatingFileHandler from setup_logging().  In that case this is a
    no-op so we don't add duplicate handlers.  When api.py is run
    standalone (python api.py) we set up our own file handler writing
    to logs/api.log beside the process working directory.
    """
    root = logging.getLogger()
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        return  # already configured by main.py

    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    root.setLevel(logging.DEBUG)

    fh = logging.handlers.RotatingFileHandler(
        log_dir / "api.log", maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setLevel(logging.WARNING)
    sh.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(sh)


_setup_api_logging()
logger = logging.getLogger("autogui.api")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Treat an empty AUTOGUI_CONFIG as "no config file" so that Path("") (which
# resolves to the current directory) never triggers a spurious open() call.
# CONFIG_PATH is None when the env var is absent or empty — _load_config()
# skips file loading in that case and falls back to env-var defaults.
_config_env = os.environ.get("AUTOGUI_CONFIG", "config.json").strip()
CONFIG_PATH: Optional[Path] = Path(_config_env) if _config_env else None

DRY_RUN: bool = os.environ.get("AUTOGUI_DRY_RUN", "false").lower() == "true"
API_VERSION = "1.0.0"
_START_TIME = time.monotonic()

# ---------------------------------------------------------------------------
# Default bind host/port — shared with main.py's background launcher.
# Environment overrides take precedence; main.py imports these names so the
# CLI launcher does not duplicate the defaults.
# ---------------------------------------------------------------------------

DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 8002


def get_api_host() -> str:
    """Return the effective bind host, honouring ``AUTOGUI_API_HOST``.

    Defaults to loopback (``127.0.0.1``).  Setting
    ``AUTOGUI_API_HOST=0.0.0.0`` is the explicit opt-in for exposing the
    API without the service key on all interfaces (e.g. inside a Docker container
    whose boundary provides the isolation).
    """
    return os.environ.get("AUTOGUI_API_HOST", DEFAULT_API_HOST)


def is_loopback_host(host: str) -> bool:
    """Return True when *host* is a loopback-only bind address."""
    h = host.strip().lower()
    return h in ("localhost", "::1") or h.startswith("127.")


def warn_if_nonloopback_host(host: str) -> bool:
    """Log a prominent warning when *host* exposes the API beyond loopback.

    Returns True when a warning was emitted (i.e. the host is not a
    loopback address), False otherwise.  Shared by the standalone
    ``python api.py`` entry point and main.py's background launcher so
    both paths surface the same message.
    """
    if is_loopback_host(host):
        return False
    logger.warning(
        "SECURITY: desktop-control API exposed to the network "
        "(binding to %s). Anyone who can reach this address can control the "
        "desktop. Set AUTOGUI_API_HOST=127.0.0.1 for loopback-only use, or "
        "ensure the runtime boundary (container/VM/firewall) provides isolation.",
        host,
    )
    return True


def get_api_port() -> int:
    """Return the effective listening port, honouring ``AUTOGUI_API_PORT``."""
    return int(os.environ.get("AUTOGUI_API_PORT", str(DEFAULT_API_PORT)))


def _load_config() -> dict:
    """Load config.json if it exists as a file; otherwise build defaults from env vars."""
    if CONFIG_PATH is not None and CONFIG_PATH.exists() and CONFIG_PATH.is_file():
        try:
            with CONFIG_PATH.open() as fh:
                cfg = json.load(fh)
            logger.info("Loaded config from %s", CONFIG_PATH)
            return cfg
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to parse %s: %s — using env-var defaults", CONFIG_PATH, exc)

    if CONFIG_PATH is None:
        logger.info("AUTOGUI_CONFIG is empty — building config from environment variables")
    else:
        logger.info(
            "Config file %s not found — building config from environment variables",
            CONFIG_PATH,
        )
    return {
        "openwebui": {
            "base_url": os.environ.get("OPENWEBUI_BASE_URL", "http://localhost:3000"),
            "api_key": os.environ.get("OPENWEBUI_API_KEY", ""),
            "model": os.environ.get("OPENWEBUI_MODEL", ""),
        },
        "tools": {
            "allowed_desktop": True,
            "allowed_shell": True,
            "allowed_browser": False,  # off by default; opt-in per config or per request
        },
    }


BASE_CONFIG: dict = _load_config()

# ---------------------------------------------------------------------------
# In-memory task store
# ---------------------------------------------------------------------------
# TASKS maps task_id -> task dict.
# task dict shape:
#   task_id               : str
#   task                  : str          — original task string
#   status                : str          — "pending", "running", "done", "error", "cancelled"
#   steps                 : list[dict]   — accumulated events (append-only; safe to read at any offset)
#   started_at            : str | None   — ISO-8601
#   finished_at           : str | None   — ISO-8601
#   cancellation_requested: bool         — set by cancel_task; checked in _run_task_async

TASKS: dict[str, dict] = {}

# Module-level dict that maps task_id -> asyncio.Task handle so that
# cancel_task can cancel the handle and test teardown can await it.
_TASK_HANDLES: dict[str, asyncio.Task] = {}

# Maximum number of tasks to keep in TASKS before evicting completed ones.
MAX_TASKS = 500

# ---------------------------------------------------------------------------
# TUI notification bridge
# ---------------------------------------------------------------------------
_tui_event_callback: Optional[Callable[[str, dict], None]] = None


def register_tui_callback(cb: Callable[[str, dict], None]) -> None:
    """Called by the TUI on mount to receive REST API task events."""
    global _tui_event_callback
    _tui_event_callback = cb


def unregister_tui_callback() -> None:
    """Called by the TUI on unmount."""
    global _tui_event_callback
    _tui_event_callback = None


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="AutoGUI REST API",
    description=(
        "Programmatic access to the AutoGUI desktop automation agent. "
        "Submit tasks, stream live events via SSE, and inspect history."
    ),
    version=API_VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
)

# ---------------------------------------------------------------------------
# The service key and the browser checks
# ---------------------------------------------------------------------------
# Every route takes X-Service-Key (hmac-compared as bytes) except /api/healthz, which answers only
# {"ok":true,"auth":"required"} without it. The browser checks run first: a cross-site request is 403
# even with the right key, so the key is not the only thing standing between the desktop and a page.
# The key never reaches a response, a log line or a URL.

_SERVER_KEY: bytes | None = None
_PUBLIC_PATHS = {"/api/healthz"}
_origin_host = ""


def _server_key() -> bytes:
    """The key this server serves with, made and written once at startup."""
    global _SERVER_KEY
    if _SERVER_KEY is None:
        _SERVER_KEY = service_key.ensure_key(siblings=service_key.SIBLING_KEY_DIRS_BWU) or b""
        if not _SERVER_KEY:
            raise RuntimeError("no GUI service key available; run scripts/generate_service_key.py")
    return _SERVER_KEY


def _host_ok(host: str) -> bool:
    """A loopback name, or one the config names. ``[::1]:port`` is a loopback name.

    A request with no Host at all is not a browser request the check is about (a test client, a
    healthcheck, a curl on the loopback socket): it is passed to the key, which is the thing that
    stops it.
    """
    if not host:
        return True
    name = host.strip().lower()
    if name.startswith("["):
        name = name[1:].split("]", 1)[0]
    elif ":" in name:
        name = name.rsplit(":", 1)[0]
    if name in ("localhost", "::1") or name.startswith("127."):
        return True
    allowed = BASE_CONFIG.get("server", {}).get("allowed_hosts", []) or []
    return name in [str(a).strip().lower() for a in allowed]


def _origin_ok(origin: str | None) -> bool:
    """The server's own origin, or one in the CORS list. A page's origin is never a pass by itself."""
    if not origin:
        return True
    # The request's own Host, once _host_ok has accepted it: comparing with the bind address would
    # refuse the page when the server binds 0.0.0.0 or the caller used localhost against 127.0.0.1.
    host = _origin_host
    if host:
        for scheme in ("http", "https"):
            if origin == f"{scheme}://{host}":
                return True
    allowed = BASE_CONFIG.get("server", {}).get("cors", []) or []
    return origin in [str(a) for a in allowed]


@app.middleware("http")
async def _service_key_gate(request: Request, call_next):
    # The browser checks, for every path including the public ones.
    if not _host_ok(request.headers.get("host", "")):
        return JSONResponse(status_code=403, content={"ok": False, "error": {"code": "Forbidden", "message": "host not allowed"}})
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return JSONResponse(status_code=403, content={"ok": False, "error": {"code": "Forbidden", "message": "cross-site request"}})
    if not _origin_ok(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"ok": False, "error": {"code": "Forbidden", "message": "origin not allowed"}})
    _origin_host = request.headers.get("host", "")
    path = request.url.path
    if path in _PUBLIC_PATHS:
        return await call_next(request)
    # The inspector's own session cookie stands in for the key, same-origin only. The cookie value is
    # one this server issued: a made-up one is a 401.
    provided = request.headers.get(service_key.HEADER, "").encode()
    if not provided:
        cookie = request.cookies.get(service_key.COOKIE_NAME)
        if cookie and _session_ok(cookie, request):
            provided = _server_key()
    if not service_key.key_matches(provided, _server_key()):
        return JSONResponse(status_code=401, content={"ok": False, "error": {"code": "Unauthorized"}})
    return await call_next(request)


_SESSIONS: dict[str, float] = {}


def _session_ok(token: str, request: Request) -> bool:
    """True when this server issued that exact cookie and it has not expired."""
    issued = _SESSIONS.get(token)
    if issued is None:
        return False
    if time.monotonic() > issued:
        _SESSIONS.pop(token, None)
        return False
    # same-origin only: a cross-site request carrying the cookie is refused above, and the cookie is
    # SameSite=Strict, so this is the second line rather than the first
    return request.headers.get("sec-fetch-site", "").lower() not in ("cross-site", "cross-site-site")


def new_session() -> str:
    """A random session cookie value, valid for COOKIE_TTL_S. In memory only."""
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = time.monotonic() + service_key.COOKIE_TTL_S
    return token


# ---------------------------------------------------------------------------
# Exception handlers — ensure all errors use the {ok, error} envelope
# ---------------------------------------------------------------------------

@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Normalise HTTPException so the body is always {ok:false, error:{code,message}}."""
    if isinstance(exc.detail, dict):
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": {"code": str(exc.status_code), "message": exc.detail}},
    )


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"ok": False, "error": {"code": "validation_error", "message": str(exc)}},
    )


@app.exception_handler(Exception)
async def _global_handler(request: Request, exc: Exception) -> JSONResponse:
    # Log full details server-side; return a generic message to the client to
    # avoid leaking internal paths, config hints, or stack-adjacent information.
    logger.exception("Unhandled exception on %s", request.url)
    return JSONResponse(
        status_code=500,
        content={
            "ok": False,
            "error": {"code": "internal_error", "message": "An internal server error occurred."},
        },
    )


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------

def _err(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"ok": False, "error": {"code": code, "message": message}},
    )


def _task_or_404(task_id: str) -> dict:
    task = TASKS.get(task_id)
    if task is None:
        raise HTTPException(
            status_code=404,
            detail={"ok": False, "error": {"code": "not_found", "message": f"Task {task_id!r} not found"}},
        )
    return task


# ---------------------------------------------------------------------------
# Agent / DryRunAgent factory
# ---------------------------------------------------------------------------

def _build_agent(cfg: dict, dry_run: bool):
    """
    Return either a real Agent or a DryRunAgent.

    For DryRunAgent we skip the heavy imports (client, tools, agent modules
    which require pyautogui, textual, etc. to be installed).
    """
    if dry_run:
        from dry_run import DryRunAgent
        return DryRunAgent()

    # Lazy-import the real agent stack only when needed.
    from agent import Agent
    from client import OpenWebUIClient
    from main import build_components
    from tools import ToolRegistry

    try:
        # build_components returns (client, registry, agent)
        client, registry, agent = build_components(cfg)
        return agent
    except Exception as exc:  # noqa: BLE001
        logger.warning("build_components failed (%s); falling back to env defaults", exc)
        ow = cfg.get("openwebui") or {}
        client = OpenWebUIClient(
            base_url=ow.get("base_url") or "http://localhost:3000",
            api_key=ow.get("api_key") or "",
            model=ow.get("model") or "",
            api_path=ow.get("api_path") or "/api/chat/completions",
        )
        registry = ToolRegistry(cfg)
        return Agent(client=client, registry=registry, cfg=cfg)


def _merge_allow_overrides(cfg: dict, allow: dict | None) -> dict:
    """Return a new config dict with tools.allowed_* flags restricted by overrides.

    Per-request overrides can only *restrict* capabilities — they are ANDed
    with the server's base configuration.  A request cannot enable a surface
    (e.g. browser) that is disabled in the server config, preventing
    privilege escalation through the request body.
    """
    if not allow:
        return cfg
    import copy
    cfg2 = copy.deepcopy(cfg)
    tools_cfg = cfg2.setdefault("tools", {})
    if "desktop" in allow:
        tools_cfg["allowed_desktop"] = tools_cfg.get("allowed_desktop", True) and bool(allow["desktop"])
    if "shell" in allow:
        tools_cfg["allowed_shell"] = tools_cfg.get("allowed_shell", True) and bool(allow["shell"])
    if "browser" in allow:
        tools_cfg["allowed_browser"] = tools_cfg.get("allowed_browser", False) and bool(allow["browser"])
    if allow.get("model"):
        cfg2.setdefault("openwebui", {})["model"] = allow["model"]
    return cfg2


# ---------------------------------------------------------------------------
# Background task runner
# ---------------------------------------------------------------------------

async def _run_task_async(task_id: str, task_str: str, cfg: dict, dry_run: bool) -> None:
    """
    Drive the agent loop for a single task and persist events to TASKS.

    This coroutine is scheduled as an asyncio.Task by POST /api/task.
    It appends steps to task["steps"] so SSE subscribers can read by index
    without sharing a queue.
    """
    task = TASKS.get(task_id)
    if task is None:
        return  # Task was cleared (e.g. test teardown) before we started

    # Check if cancellation was requested before we even set status=running.
    if task.get("cancellation_requested"):
        task["status"] = "cancelled"
        task["finished_at"] = datetime.now(timezone.utc).isoformat()
        return

    task["status"] = "running"
    task["started_at"] = datetime.now(timezone.utc).isoformat()
    seq = 0

    try:
        # Coerce to str defensively — Pydantic should guarantee this, but
        # guard against null config values that could propagate as None.
        safe_task_str = str(task_str) if task_str is not None else ""
        if not safe_task_str.strip():
            raise ValueError("task string is empty or None")

        agent = _build_agent(cfg, dry_run)

        async for event in agent.run(safe_task_str):
            step = {
                "seq": seq,
                "kind": event.kind,
                "content": event.content,
                "data": event.data if isinstance(event.data, dict) else {},
            }
            task["steps"].append(step)
            seq += 1

            if _tui_event_callback is not None:
                try:
                    _tui_event_callback(task_id, step)
                except Exception as cb_exc:
                    logger.debug("[api] TUI event callback failed for task %s: %s", task_id, cb_exc)

            if event.kind == "done":
                break

        task["status"] = "done"

    except asyncio.CancelledError:
        task["status"] = "cancelled"
        logger.info("Task %s was cancelled", task_id)

    except Exception as exc:  # noqa: BLE001
        logger.exception("Task %s raised an exception", task_id)
        err_step = {
            "seq": seq,
            "kind": "error",
            "content": str(exc),
            "data": {"exception": type(exc).__name__},
        }
        task["steps"].append(err_step)
        if _tui_event_callback is not None:
            try:
                _tui_event_callback(task_id, err_step)
            except Exception as cb_exc:
                logger.debug("[api] TUI error-event callback failed for task %s: %s", task_id, cb_exc)
        task["status"] = "error"

    finally:
        # Guard against task being cleared between the early-return check above
        # and here (e.g. rapid test teardown).
        task = TASKS.get(task_id)
        if task is not None:
            task["finished_at"] = datetime.now(timezone.utc).isoformat()
        # Remove the handle from _TASK_HANDLES once the coroutine is done.
        _TASK_HANDLES.pop(task_id, None)


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class AllowOverrides(BaseModel):
    desktop: bool | None = None
    shell: bool | None = None
    browser: bool | None = None


class TaskRequest(BaseModel):
    task: str
    model: str | None = None
    allow: AllowOverrides | None = None
    dry_run: bool = False


# ---------------------------------------------------------------------------
# Helper: serialise task for API responses (strip private keys)
# ---------------------------------------------------------------------------

def _task_view(task: dict) -> dict:
    return {
        "task_id": task["task_id"],
        "task": task["task"],
        "status": task["status"],
        "steps": task["steps"],
        "started_at": task["started_at"],
        "finished_at": task["finished_at"],
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/healthz")
async def healthz(request: Request):
    """Liveness probe.

    Without the key this says only that one is required, so a healthcheck can use it without holding
    the key. With the key it gives the full details.
    """
    if not service_key.key_matches(request.headers.get(service_key.HEADER, "").encode(), _server_key()):
        return {"ok": True, "auth": "required"}
    return {
        "ok": True,
        "version": API_VERSION,
        "uptime_s": round(time.monotonic() - _START_TIME, 2),
    }


@app.get("/api/capabilities")
async def capabilities():
    """Return what the server is configured to allow."""
    tools_cfg = BASE_CONFIG.get("tools", {})
    return {
        "ok": True,
        "dry_run": DRY_RUN,
        "surfaces": {
            "desktop": bool(tools_cfg.get("allowed_desktop", True)),
            "shell": bool(tools_cfg.get("allowed_shell", True)),
            "browser": bool(tools_cfg.get("allowed_browser", False)),
        },
    }


@app.get("/api/tools")
async def list_tools():
    """
    Return the registered tool list.

    In dry-run-only mode the tool list is empty because no real ToolRegistry
    is built.  When a real Agent can be constructed, return the actual schemas.
    """
    if DRY_RUN:
        return {"ok": True, "tools": []}

    try:
        from tools import ToolRegistry
        registry = ToolRegistry(BASE_CONFIG)
        tools = [
            {
                "name": schema["function"]["name"],
                "description": schema["function"].get("description", ""),
            }
            for schema in registry.schemas  # schemas is a property, not a callable
        ]
        return {"ok": True, "tools": tools}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not build ToolRegistry for /api/tools: %s", exc)
        return {"ok": True, "tools": [], "warning": "Tool registry unavailable."}


def _task_sse_stream(task: dict) -> AsyncIterator[str]:
    """
    Shared SSE generator over a task's accumulated steps.

    Polls ``task["steps"]`` by index so every subscriber gets the full
    event history independently — events already emitted are replayed
    first, then live events follow until the task reaches a terminal
    status, when a ``{"kind": "done", "finished": true}`` sentinel closes
    the stream.
    """

    async def _event_gen() -> AsyncIterator[str]:
        sent = 0
        while True:
            # Drain any steps that have arrived since last iteration.
            steps = task["steps"]
            while sent < len(steps):
                payload = json.dumps(steps[sent], default=str)
                yield f"data: {payload}\n\n"
                sent += 1

            # Task finished — flush any trailing steps and close stream.
            if task["status"] in ("done", "error", "cancelled"):
                steps = task["steps"]
                while sent < len(steps):
                    payload = json.dumps(steps[sent], default=str)
                    yield f"data: {payload}\n\n"
                    sent += 1
                yield 'data: {"kind": "done", "finished": true}\n\n'
                return

            # Not done yet — brief poll interval (also acts as a keep-alive).
            await asyncio.sleep(0.1)

    return _event_gen()


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",  # disable Nginx buffering when behind a proxy
}


@app.post("/api/task", status_code=202)
async def create_task(req: TaskRequest, stream: bool = False):
    """Submit a new task.

    Returns immediately with a task_id, or — with ``?stream=true`` — a
    ``text/event-stream`` of the task's AgentEvents.  The streamed variant
    emits a ``{"kind": "task_created", "task_id": ...}`` frame first, then
    the same event sequence ``GET /api/task/{id}/stream`` would deliver.
    """
    logger.info("POST /api/task inbound body: %s", json.dumps(req.model_dump()))

    if not req.task.strip():
        return _err("empty_task", "The 'task' field must not be empty.")

    # Enforce task store cap: evict the oldest completed task if at capacity.
    if len(TASKS) >= MAX_TASKS:
        terminal_statuses = {"done", "error", "cancelled"}
        oldest_completed_id = next(
            (tid for tid, t in TASKS.items() if t["status"] in terminal_statuses),
            None,
        )
        if oldest_completed_id is None:
            return _err("server_busy", "Task store is full; all tasks are still running.", status=503)
        del TASKS[oldest_completed_id]
        _TASK_HANDLES.pop(oldest_completed_id, None)

    task_id = str(uuid.uuid4())
    effective_dry_run = DRY_RUN or req.dry_run

    # Build per-request config with any overrides.
    allow_dict = req.allow.model_dump(exclude_none=True) if req.allow else {}
    if req.model:
        allow_dict["model"] = req.model
    cfg = _merge_allow_overrides(BASE_CONFIG, allow_dict)

    TASKS[task_id] = {
        "task_id": task_id,
        "task": req.task,
        "status": "pending",
        "steps": [],
        "started_at": None,
        "finished_at": None,
        "cancellation_requested": False,
    }

    # Schedule the agent loop as an asyncio background task.
    async_task = asyncio.create_task(
        _run_task_async(task_id, req.task, cfg, effective_dry_run)
    )
    _TASK_HANDLES[task_id] = async_task

    logger.info("Created task %s: %r (dry_run=%s)", task_id, req.task[:80], effective_dry_run)

    if stream:
        task = TASKS[task_id]

        async def _created_then_events() -> AsyncIterator[str]:
            yield f'data: {json.dumps({"kind": "task_created", "task_id": task_id})}\n\n'
            async for frame in _task_sse_stream(task):
                yield frame

        return StreamingResponse(
            _created_then_events(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    return {"ok": True, "task_id": task_id}


@app.get("/api/task/{task_id}")
async def get_task(task_id: str):
    """Return the current state of a task including all accumulated steps."""
    task = _task_or_404(task_id)
    return {"ok": True, **_task_view(task)}


@app.get("/api/task/{task_id}/stream")
async def stream_task(task_id: str):
    """
    Stream task events as Server-Sent Events (SSE).

    Events are delivered by polling task["steps"] by index so that every
    subscriber gets the full event history independently — no shared queue
    to contend with.  Events already emitted are replayed first, then live
    events follow until the task finishes.

    Each event is a JSON object on a ``data:`` line::

        data: {"seq": 0, "kind": "plan", "content": "...", "data": {}}\n\n

    The stream closes after a ``{"kind": "done", "finished": true}`` sentinel.
    """
    task = _task_or_404(task_id)

    return StreamingResponse(
        _task_sse_stream(task),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@app.post("/api/task/{task_id}/cancel")
async def cancel_task(task_id: str):
    """Cancel a running task (best-effort)."""
    task = _task_or_404(task_id)

    # Set the flag so _run_task_async won't overwrite a cancelled status.
    task["cancellation_requested"] = True

    asyncio_task = _TASK_HANDLES.get(task_id)
    if asyncio_task and not asyncio_task.done():
        asyncio_task.cancel()
        task["status"] = "cancelled"
        task["finished_at"] = datetime.now(timezone.utc).isoformat()
        logger.info("Cancelled task %s", task_id)
        return {"ok": True}
    return {"ok": True, "note": "Task was not running"}


def _task_control(task: dict):
    """The control state for a task, made on first use. One per task, shared with its agent."""
    state = task.get("control")
    if state is None:
        from agent.control import ControlState
        state = ControlState()
        task["control"] = state
    agent = task.get("agent")
    if agent is not None and getattr(agent, "_control", None) is None:
        agent._control = state
    return state


@app.post("/api/task/{task_id}/pause")
async def pause_task(task_id: str):
    """Pause: the loop stops after the step it is in, never mid-tool-call."""
    task = _task_or_404(task_id)
    _task_control(task).request(ControlRequest.PAUSE)
    task["status"] = "paused"
    return {"ok": True, "status": "paused"}


@app.post("/api/task/{task_id}/resume")
async def resume_task(task_id: str):
    task = _task_or_404(task_id)
    _task_control(task).request(ControlRequest.RESUME)
    task["status"] = "running"
    return {"ok": True, "status": "running"}


@app.post("/api/task/{task_id}/stop")
async def stop_task(task_id: str):
    """Stop is terminal. A running model call is dropped, and nothing a person had not answered runs."""
    task = _task_or_404(task_id)
    _task_control(task).request(ControlRequest.STOP)
    registry = getattr(task.get("agent"), "_registry", None)
    if registry is not None:
        registry.deny_all("stopped")
    asyncio_task = _TASK_HANDLES.get(task_id)
    if asyncio_task and not asyncio_task.done():
        asyncio_task.cancel()
    task["status"] = "cancelled"
    task["finished_at"] = datetime.now(timezone.utc).isoformat()
    return {"ok": True, "status": "cancelled"}


@app.post("/api/task/{task_id}/redirect")
async def redirect_task(task_id: str, body: dict):
    """The text becomes the next user turn: the loop takes it once and clears it."""
    task = _task_or_404(task_id)
    text = str((body or {}).get("text") or "").strip()
    if not text:
        return JSONResponse(status_code=400, content={
            "ok": False, "error": {"code": "validation_error", "message": "text is required"}})
    _task_control(task).request(ControlRequest.REDIRECT, instruction=text)
    task["status"] = "running"
    return {"ok": True, "status": "running", "redirect": text}


@app.get("/api/approvals")
async def list_approvals():
    """The tool calls waiting for a person, oldest first. Args are masked."""
    return {"ok": True, "approvals": _registries_pending()}


@app.post("/api/task/{task_id}/approve")
async def approve_task(task_id: str, body: dict):
    """Answer one waiting call: ``{"approval_id": ..., "approved": bool}``.

    Exactly the contract's body. A missing field, a non-bool ``approved``, an unknown or already
    answered id is an error status, never a default and never "the oldest".
    """
    task = _task_or_404(task_id)
    if not isinstance(body, dict) or "approval_id" not in body or "approved" not in body:
        return JSONResponse(status_code=422, content={
            "ok": False, "error": {"code": "validation_error",
                                    "message": "approval_id and approved are required"}})
    approval_id = body["approval_id"]
    approved = body["approved"]
    if not isinstance(approved, bool):
        return JSONResponse(status_code=422, content={
            "ok": False, "error": {"code": "validation_error",
                                    "message": "approved must be a boolean"}})
    registry = getattr(task.get("agent"), "_registry", None)
    if registry is None:
        return JSONResponse(status_code=409, content={
            "ok": False, "error": {"code": "already_resolved", "message": "task has no registry"}})
    if not any(p["approval_id"] == approval_id for p in registry.pending_approvals()):
        return JSONResponse(status_code=409, content={
            "ok": False, "error": {"code": "already_resolved",
                                    "message": f"no waiting approval {approval_id}"}})
    result = await registry.resolve_approval(approval_id, approved)
    if "error" in result:
        return JSONResponse(status_code=409, content={"ok": False, "error": result["error"]})
    return {"ok": True, **result}


def _all_registries() -> list:
    """Every registry this server has made, so a waiting call is found on any of them."""
    seen = []
    for task in TASKS.values():
        agent = task.get("agent")
        registry = getattr(agent, "_registry", None) if agent is not None else None
        if registry is not None and registry not in seen:
            seen.append(registry)
    return seen


def _registries_pending() -> list[dict]:
    pending: list[dict] = []
    for registry in _all_registries():
        for entry in registry.pending_approvals():
            pending.append({**entry, "task_id": _registry_task_id(registry)})
    return sorted(pending, key=lambda e: e["queued_at"])


def _registry_task_id(registry) -> str:
    for task_id, task in TASKS.items():
        agent = task.get("agent")
        if agent is not None and getattr(agent, "_registry", None) is registry:
            return task_id
    return ""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    port = get_api_port()
    # Default binds to loopback (127.0.0.1).  Set AUTOGUI_API_HOST=0.0.0.0
    # to explicitly opt in to all-interface exposure (Docker etc.) — the API
    # has no service key and should not be reachable from untrusted networks.
    host = get_api_host()
    warn_if_nonloopback_host(host)
    logger.info("Starting AutoGUI REST API on %s:%d (dry_run=%s)", host, port, DRY_RUN)
    uvicorn.run(app, host=host, port=port)
