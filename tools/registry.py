"""
tools.registry — the ToolRegistry: JSON Schema catalog + async dispatch.

Architecture after the platform-specific backend refactor
----------------------------------------------------------
Desktop tool implementations live in the backends/ package; shell and
filesystem implementations live in tools.shell_fs.  This module retains
ToolRegistry itself — schema catalog, dispatch table, argument aliasing
and the action-scope safety gate.

At construction time, ToolRegistry calls platform_detect.detect() and
backends.get_backend() to instantiate the correct desktop backend.  All
desktop tool functions in the registry then delegate to backend methods.

New LLM tools (platform-dependent)
-----------------------------------
  desktop_find_element   — find a UI element by accessibility properties.
                           Supported: Windows (uiautomation), Linux X11 +
                           Wayland (AT-SPI via pyatspi), WSL (PowerShell
                           UIAutomation), or via OS Screen Observer.
  desktop_get_window_tree — dump the accessibility tree for a window.
                           Supported: Windows, or via OS Screen Observer.
  desktop_describe_screen — combined a11y+OCR+VLM description via OS Screen Observer.

These tools are registered only when the active backend reports support for
them via capabilities()["find_element"] / capabilities()["get_window_tree"] /
capabilities()["screen_observer"].
"""

import asyncio
import inspect
import json
import logging
import re
import secrets
import time
import traceback
from typing import Any, Callable

import platform_detect
import risk
from backends import get_backend

from .browser import BrowserToolsMixin
from .desktop import DesktopToolsMixin
from .shell_fs import ShellFsToolsMixin

logger = logging.getLogger(__name__)

# A waiting call with no answer for this long is a denial, and the model is told.
APPROVAL_TIMEOUT_S = 600.0


# ---------------------------------------------------------------------------
# Tool Registry
# ---------------------------------------------------------------------------

class ToolRegistry(
    ShellFsToolsMixin,
    DesktopToolsMixin,
    BrowserToolsMixin,
):
    """
    Manages the tool catalog (JSON Schemas sent to the LLM) and dispatch table
    (Python callables invoked when the LLM issues tool_calls).

    Desktop tools are resolved at construction time via platform_detect + backends.
    Shell and filesystem tools are always registered.
    Extended tools (find_element, get_window_tree) are conditionally registered
    based on the active backend's reported capabilities().
    """

    def __init__(self, cfg: dict):
        self._cfg = cfg
        # Approval: a risky call waits here until a person answers. Keyed by approval id.
        self._pending: dict[str, dict] = {}
        self._denied: dict[str, str] = {}
        # The registry's own view of the world, for the risk table (never the model's words).
        self._last_observation: dict | None = None
        self._pending_tool_name: str = ""
        self._pending_arguments: dict = {}
        self._active_window: str | None = None
        self._real_browser_url: str | None = None
        self._subagent_gated: bool = False
        # The result of each approved call, so the loop can read it back after the wait.
        self._approved_results: dict[str, str] = {}
        # An approved call that has been answered and is still running, keyed by approval id.
        self._running: dict[str, Any] = {}
        self._running_tool: dict[str, str] = {}
        self._tools_cfg = cfg.get("tools", {})
        self._agent_cfg = cfg.get("agent", {})
        self._safety_cfg = cfg.get("safety", {})
        self._dispatch: dict[str, Callable] = {}
        self._schemas: list[dict] = []

        # Platform detection and backend selection
        self._platform_info = platform_detect.detect()
        logger.info("[tools.py] Platform: %s", platform_detect.summarize(self._platform_info))

        self._backend = None
        self._backend_caps = {}
        if self._tools_cfg.get("allowed_desktop", True):
            try:
                self._backend = get_backend(self._platform_info)
                # Attach OS Screen Observer client before querying capabilities so
                # capabilities() can reflect its availability.
                _oso_cfg = cfg.get("screen_observer", {})
                if _oso_cfg.get("enabled"):
                    try:
                        from screen_observer_client import ScreenObserverClient as _OSO
                        self._backend.set_screen_observer(_OSO(_oso_cfg))
                        logger.info(
                            "[tools.py] OS Screen Observer enabled: %s",
                            _oso_cfg.get("base_url", "http://127.0.0.1:5001"),
                        )
                    except Exception as _oso_err:
                        logger.warning("[tools.py] OS Screen Observer init failed: %s", _oso_err)
                self._backend_caps = self._backend.capabilities()
                logger.info("[tools.py] Backend capabilities: %s", self._backend_caps)
                cache_ttl = self._tools_cfg.get("perception_cache_ttl_seconds", 0.5)
                self._backend.configure_cache(cache_ttl)
            except Exception as e:
                print(f"[tools.py:ToolRegistry.__init__] Backend init failed: {e}")
                traceback.print_exc()

        # Browser backend wiring.  Dependencies (Playwright + Chromium)
        # are NOT installed by the registry — that's the job of
        # `scripts/install-dependencies.*`, run either by hand or
        # automatically via the top-level `install_dependencies` config
        # flag in build_components.  If browser tools are enabled but
        # the deps are missing, the BrowserBackend simply returns a
        # helpful "please install" error on first call.
        self._browser_backend = None
        if self._tools_cfg.get("allowed_browser", False):
            try:
                from browser_backend import BrowserBackend
                browser_cfg = cfg.get("browser", {}) or {}
                self._browser_backend = BrowserBackend(
                    headless=bool(browser_cfg.get("headless", False)),
                    screenshot_dir=browser_cfg.get(
                        "screenshot_dir", "screenshots/browser"
                    ),
                    user_data_dir=browser_cfg.get("user_data_dir") or None,
                    viewport=browser_cfg.get("viewport") or None,
                )
            except Exception as e:
                logger.warning("[tools.py] BrowserBackend init failed: %s", e)
                self._browser_backend = None

        self._build()

    def _register(self, schema: dict, fn: Callable):
        self._schemas.append(schema)
        self._dispatch[schema["function"]["name"]] = fn

    def add_tool(self, schema: dict, fn: Callable):
        """
        Public hook so callers (e.g. the agent) can extend the catalog
        after construction.  Used to inject skill_save / skill_list /
        skill_run since those need access to the agent's session state.
        """
        self._register(schema, fn)

    def _build(self):
        # Registration order is preserved from the original single-module
        # tools.py: shell, filesystem, desktop, browser, desktop_wait_for.
        self._build_shell_fs_tools()
        self._build_desktop_tools()
        self._build_browser_tools()
        self._build_wait_for_tool()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def schemas(self) -> list[dict]:
        return list(self._schemas)

    # Common parameter name aliases: models sometimes use these instead of the
    # canonical schema names.  Applied before every dispatch call.
    _ARG_ALIASES: dict[str, dict[str, str]] = {
        "shell_run": {
            "cmd": "command", "command_string": "command",
            "wd": "working_dir", "cwd": "working_dir", "dir": "working_dir",
        },
        "desktop_launch": {
            "app": "application", "program": "application",
            "name": "application", "exe": "application", "path": "application",
            "binary": "application",
        },
        "desktop_click": {
            "pos_x": "x", "posx": "x", "xpos": "x", "column": "x",
            "pos_y": "y", "posy": "y", "ypos": "y", "row": "y",
            "btn": "button", "num_clicks": "clicks",
        },
        "desktop_type": {
            "string": "text", "content": "text", "message": "text",
            "input": "text", "value": "text",
        },
        "desktop_hotkey": {
            "key": "keys", "shortcut": "keys", "hotkeys": "keys",
        },
        "desktop_mouse_move": {
            "x": "dx", "delta_x": "dx", "offset_x": "dx",
            "y": "dy", "delta_y": "dy", "offset_y": "dy",
            "button_click": "click", "left_click": "click",
        },
        "desktop_activate_window": {
            "window_title": "title", "name": "title", "process": "title",
            "process_id": "pid",
            "id": "window_id", "handle": "window_id", "wid": "window_id",
            "application": "app", "process_name": "app", "exe": "app",
        },
        "fs_read": {"file": "path", "filename": "path", "filepath": "path"},
        "fs_write": {"file": "path", "filename": "path", "filepath": "path",
                     "text": "content", "data": "content"},
        "fs_list": {"dir": "path", "directory": "path", "folder": "path"},
    }

    # Tools that mutate desktop / system state — perception cache must be
    # flushed after them, and they're the ones that dry-run / scoping gate.
    _STATE_CHANGING_TOOLS = frozenset({
        "desktop_click", "desktop_click_mark", "desktop_click_text",
        "desktop_type", "desktop_hotkey", "desktop_scroll",
        "desktop_launch", "desktop_activate_window", "desktop_mouse_move",
        "shell_run", "fs_write", "skill_run",
    })

    # Tools that affect the GUI specifically — used by action scoping to
    # decide whether the active window should be checked against the
    # allow / block lists.
    _GUI_ACTION_TOOLS = frozenset({
        "desktop_click", "desktop_click_mark", "desktop_click_text",
        "desktop_type", "desktop_hotkey", "desktop_scroll",
        "desktop_mouse_move",
    })

    async def _check_action_scope(
        self,
        tool_name: str,
        arguments: dict,
    ) -> dict | None:
        """
        Apply the safety.allowed_apps / safety.blocked_window_titles policy.
        Returns a dict (passed back as the tool result) when the action is
        blocked, or None when it should proceed.

        Both lists default to empty (no enforcement).
        """
        allowed = [a.lower() for a in self._safety_cfg.get("allowed_apps") or []]
        blocked_titles = self._safety_cfg.get("blocked_window_titles") or []

        if not allowed and not blocked_titles:
            return None

        # desktop_launch: gate on the application argument itself.
        if tool_name == "desktop_launch":
            if not allowed:
                return None
            app = str(arguments.get("application", "")).lower()
            stem = app.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].rsplit(".", 1)[0]
            for entry in allowed:
                if entry in app or entry in stem:
                    return None
            return {
                "error": (
                    f"Action scope: application {app!r} is not in safety.allowed_apps "
                    f"{allowed!r}. Update config or pick a permitted app."
                )
            }

        if tool_name not in self._GUI_ACTION_TOOLS:
            return None

        # GUI action: consult the active window via the backend, if it has
        # a get_active_window capability.  Without that capability we can't
        # enforce, so let the action through — better than silent blocking.
        if self._backend is None or not self._backend_caps.get("get_active_window"):
            return None
        try:
            info = await self._backend.get_active_window()
        except Exception as e:
            logger.debug("[scope] get_active_window failed: %s", e)
            return None
        if not isinstance(info, dict) or not info.get("found"):
            return None
        win = info.get("window") or info
        title = str(win.get("title", "") or "").lower()
        app = str(win.get("app", "") or "").lower()

        for pat in blocked_titles:
            try:
                if re.search(pat, title, re.IGNORECASE):
                    return {
                        "error": (
                            f"Action scope: active window title {title!r} matches "
                            f"safety.blocked_window_titles pattern {pat!r}."
                        )
                    }
            except re.error:
                continue

        if allowed:
            for entry in allowed:
                if entry in app or entry in title:
                    return None
            return {
                "error": (
                    f"Action scope: active window app={app!r} title={title!r} "
                    f"is not in safety.allowed_apps {allowed!r}."
                )
            }
        return None

    # ------------------------------------------------------------------
    # Approval
    # ------------------------------------------------------------------
    @property
    def backend(self):
        """The active backend (the tests' recording stub, or the real one)."""
        return self._backend

    def approval_mode(self) -> str:
        """``risky`` (default), ``each`` or ``off``."""
        mode = str((self._safety_cfg or {}).get("approval", "risky") or "risky").lower()
        return mode if mode in ("risky", "each", "off") else "risky"

    def _needs_approval(self, tool_name: str, arguments: dict,
                        context: dict | None = None) -> tuple[bool, str]:
        """Whether this call waits, and why. ``approval=off`` never waits."""
        mode = self.approvals_cfg(arguments)
        if mode == "off":
            return False, ""
        if mode == "each":
            return True, "safety.approval is each: every call waits"
        return risk.risk_of(tool_name, arguments, context)

    async def risk_context(self) -> dict:
        """What the risk table may read about the world, from this registry's own live state.

        The model's own argument words are deliberately absent: a model that names its click "logo"
        cannot make it safe. The active window is taken from memory when a recent observing call left
        one and asked of the backend otherwise, so a call whose screen changed is never judged against
        the previous call's window. A browser selector is looked up on the page itself (text,
        aria-label, id, name, type), so a nameless selector cannot run on a guess.
        """
        context: dict = {}
        observation = self._last_observation
        if observation:
            context["observation"] = observation
            context["element"] = observation.get("element")
        active = await self.real_active_window() or self._active_window
        if active:
            context["active_window"] = active
        address = self._real_browser_url or self._browser_url()
        if address:
            context["browser_url"] = address
        target = await self.browser_target()
        if target is not None:
            context["browser_target"] = target
        if self._subagent_gated:
            context["subagent_gated"] = True
        return context

    # The calls that need the real page element to judge. Everything else must not touch the browser.
    _NEEDS_BROWSER_TARGET = frozenset({"browser_click", "browser_fill", "browser_press"})

    def _browser_url(self) -> str | None:
        """The browser backend's current address, if one is attached and reports it.

        Playwright has no ``current_url``; its address arrives in a tool result and is kept in
        ``_real_browser_url``. This stays for other backends, so it must never launch anything.
        """
        backend = getattr(self, "_browser_backend", None)
        if backend is None:
            return None
        getter = getattr(backend, "current_url", None)
        if getter is None:
            return None
        try:
            value = getter() if not inspect.iscoroutinefunction(getter) else None
        except Exception:
            return None
        return value if isinstance(value, str) else None

    async def real_active_window(self) -> str | None:
        """The active window from the backend right now, best-effort. None when it cannot be read."""
        backend = getattr(self, "_backend", None)
        getter = getattr(backend, "get_active_window", None) if backend is not None else None
        if getter is None:
            return None
        try:
            info = await getter()
        except Exception:
            return None
        if not isinstance(info, dict) or not info.get("found"):
            return None
        win = info.get("window") or info
        title = str(win.get("title") or "") if isinstance(win, dict) else ""
        if title:
            self._active_window = title
        return title or None

    def remember_observation(self, observation: dict) -> None:
        """Record the last observation, so the next risky call can be judged against it."""
        self._last_observation = observation

    def remember_active_window(self, title: str) -> None:
        """Record the real active window's title, for the terminal rule."""
        self._active_window = title

    # Tools whose result carries the world the risk table may read. Keys are the registry's own.
    _OBSERVATION_KEYS = frozenset({
        "desktop_screenshot_marked", "desktop_find_element", "desktop_get_window_tree",
        "desktop_click_text", "desktop_click_mark", "desktop_click_element",
        "browser_get_text", "browser_navigate", "desktop_list_windows",
        "desktop_get_active_window", "desktop_wait_for",
    })

    # A call that changes the screen leaves the recorded observation stale: the next risky call
    # must be judged on a fresh one, so these drop what was remembered.
    # A call that changes the screen leaves the recorded observation and window stale. The drop
    # happens AFTER the call (in _remember_real_observation), so the call itself is judged against
    # what the observing tool last saw; a later click finds nothing and waits.
    _STALE_AFTER = frozenset({
        "desktop_click", "desktop_click_mark", "desktop_click_text", "desktop_click_element",
        "desktop_type", "desktop_hotkey", "desktop_scroll", "desktop_launch",
        "desktop_activate_window", "browser_navigate", "browser_click", "browser_fill",
        "browser_press", "browser_close",
    })

    def _remember_real_observation(self, tool_name: str, arguments: dict, result: Any) -> None:
        """Record what a call really saw, for the next risk judgement (H4).

        The risk table must never trust the model's words, so the registry keeps the one element a
        caller actually acted on (the resolved mark, the text that was clicked, the element behind a
        coordinate) plus the real active window. Best-effort: a result with none of these changes
        nothing, and a caller that never runs an observing tool leaves the context empty, which makes
        a context-dependent call wait.
        """
        if tool_name in self._STALE_AFTER:
            # the screen changed: what was remembered no longer describes it
            self._last_observation = None
            self._active_window = None
        if not isinstance(result, dict) or result.get("error"):
            return
        window = self._window_from_result(result)
        if window:
            self._active_window = window
        if tool_name == "desktop_find_element" and result.get("window_title"):
            self._active_window = str(result["window_title"])
        if tool_name == "desktop_click_text" and isinstance(result.get("resolved_to"), dict):
            # click_text reports the window it found the text in, which is the real focus
            self._active_window = str(result["resolved_to"].get("window_title") or "") or self._active_window
        if tool_name == "desktop_list_windows":
            wins = result.get("windows") or []
            focused = next(
                (w for w in wins if isinstance(w, dict) and (w.get("focused") or w.get("active"))),
                None,
            )
            self._active_window = str((focused or {}).get("title") or "") or self._active_window
        if tool_name not in self._OBSERVATION_KEYS:
            return
        element: dict | None = None
        if tool_name == "desktop_find_element":
            # find_element returns the element itself (name/control_type/rect from OSO or the native API)
            element = {k: result[k] for k in ("name", "role", "control_type", "text", "element_id",
                                             "mark_id", "id") if result.get(k) is not None}
        elif tool_name == "desktop_get_window_tree":
            tree = result.get("tree") or result.get("structure") or {}
            self._remember_tree(tree)
            return
        elif tool_name in ("desktop_click_text", "desktop_click_mark", "desktop_click_element"):
            resolved = result.get("resolved_to")
            if isinstance(resolved, dict):
                element = {k: v for k, v in resolved.items()
                           if k in ("name", "role", "control_type", "description", "element_id")}
            elif result.get("name"):
                element = {"name": result.get("name"), "role": result.get("role", ""),
                           "description": result.get("text", "")}
        elif tool_name == "browser_get_text":
            body = str(result.get("text") or "")
            self._last_observation = {
                "page_elements": [{"text": body[:2000], "selector": "", "role": ""}]
            }
            return
        elif tool_name == "desktop_screenshot_marked":
            # the numbered boxes the model will click by id are the real observation of the screen
            marks = result.get("marks") or []
            if marks:
                self._last_observation = {"marks": [
                    {k: m.get(k) for k in ("id", "name", "role", "kind")} for m in marks
                ]}
            return
        if element is None and arguments.get("x") is not None and arguments.get("y") is not None:
            self._element_at_point(int(arguments["x"]), int(arguments["y"]))
            return
        self._last_observation = {"element": element} if element else None

    def _remember_tree(self, tree: dict) -> None:
        """Flatten an accessibility tree into the elements the risk table may match a click against."""
        elements: list[dict] = []

        def walk(node: Any, depth: int = 0) -> None:
            if not isinstance(node, dict) or depth > 12:
                return
            name = node.get("name") or node.get("label") or ""
            role = node.get("role") or node.get("type") or node.get("control_type") or ""
            if name or role:
                elements.append({"name": name, "role": role,
                                 "element_id": node.get("element_id") or node.get("id")})
            for child in (node.get("children") or []):
                walk(child, depth + 1)

        walk(tree)
        if elements:
            self._last_observation = {"elements": elements}

    def _window_from_result(self, result: dict) -> str:
        """The real active window's title from a tool result, when it carries one."""
        if result.get("window_title"):
            return str(result["window_title"])
        if result.get("found") and isinstance(result.get("window"), dict):
            return str(result["window"].get("title") or "")
        return ""

    def _remember_browser_url(self, tool_name: str, result: Any) -> None:
        """Record the browser's real address (``browser_url`` in the context), from its own results.

        ``_browser_url`` asks the backend for ``current_url``; Playwright exposes ``page.url`` instead,
        so the address is taken here from the only place that really knows it.
        """
        url = result.get("url") if isinstance(result, dict) else None
        self._real_browser_url = str(url) if url else getattr(self, "_real_browser_url", None)

    def _element_at_point(self, x: int, y: int) -> None:
        """The element under a coordinate, from the last marks or tree the backend holds.

        Shared with the backend so a click by coordinates is judged on what is really there rather
        than on what the model named. Failures leave the point unresolved, which makes the click wait.
        """
        backend = getattr(self, "_backend", None)
        if backend is None:
            return
        marks = getattr(backend, "_last_marks", None) or []
        for mark in marks:
            try:
                inside = (int(mark.get("x", 0)) <= x < int(mark.get("x", 0)) + int(mark.get("width", 0))
                          and int(mark.get("y", 0)) <= y < int(mark.get("y", 0)) + int(mark.get("height", 0)))
            except (TypeError, ValueError):
                continue
            if inside:
                self._last_observation = {
                    "element_at_point": {
                        "name": mark.get("name", ""), "role": mark.get("role", ""),
                        "mark_id": mark.get("id", mark.get("mark_id")),
                    }
                }
                return
        self._last_observation = {"element_at_point": None}

    # The tools a subagent may hold. Every one is in risk.SAFE_TOOLS, so the gate lets its own calls
    # through; anything else a subagent asks for waits, and nobody is there to answer.
    SUBAGENT_SAFE_TOOLS = frozenset({"fs_read", "fs_list", "browser_get_text"})

    def set_subagent_gated(self, gated: bool) -> None:
        """Whether the subagent's own tool calls go through this gate."""
        self._subagent_gated = bool(gated)

    def subagent_is_gated(self, allowed_tools) -> bool:
        """True only when every tool a subagent will hold is read-only under this gate.

        ``allowed_tools`` comes from ``Subagent``. It is checked against the registry's own risk table,
        not trusted: an allow-list that names a click or a write means the helper's calls do not go
        through the same gate, so ``ask_subagent`` waits.
        """
        if allowed_tools is None:
            return False
        return all(str(t) in self.SUBAGENT_SAFE_TOOLS for t in allowed_tools)

    def approvals_cfg(self, arguments: dict) -> str:
        """The mode for this call: a request field can only make it stricter."""
        mode = self.approval_mode()
        requested = str((arguments or {}).get("_approval", "") or "").lower()
        if requested in ("risky", "each", "off"):
            # stricter only: off cannot be relaxed by a request, and a stricter mode wins
            order = {"off": 0, "risky": 1, "each": 2}
            return requested if order[requested] > order[mode] else mode
        return mode

    def _approval_gate(self, tool_name: str, arguments: dict, context: dict) -> dict | None:
        """``None`` to run now, else the pending-call dict that makes dispatch wait.

        The queued entry keeps the real arguments in a private field (``_real_args``) that
        ``pending_approvals`` and the log never carry: the person and the model see the masked ones.
        """
        risky, reason = self._needs_approval(tool_name, arguments, context)
        if not risky:
            return None
        approval_id = secrets.token_urlsafe(16)
        now = time.time()
        entry = {
            "approval_id": approval_id,
            "tool_name": tool_name,
            "reason": reason,
            "args": risk.mask_arguments(tool_name, arguments),
            "expires_at": now + APPROVAL_TIMEOUT_S,
            "queued_at": now,
            "_real_args": arguments,
        }
        self._pending[approval_id] = entry
        logger.info("[tools.py:approval] %s waits for approval: %s", tool_name, reason)
        return {
            "error": {
                "code": "waiting_approval",
                "message": f"{tool_name} needs approval: {reason}",
                "approval_id": approval_id,
                "tool_name": tool_name,
                "reason": reason,
                "args": entry["args"],
                "expires_at": entry["expires_at"],
            }
        }

    def pending_approvals(self) -> list[dict]:
        """The calls waiting, oldest first. No real arguments, ever."""
        return [
            {k: v for k, v in entry.items() if not k.startswith("_")}
            for entry in self._pending.values()
        ]

    async def resolve_approval(self, approval_id: str, approved) -> dict:
        """Approve or deny one waiting call, exactly once.

        ``approved`` is a bool; anything else (a missing field, a string) is refused rather than
        defaulted, so a caller that sends no decision cannot run the call.

        Approval runs the call through ``dispatch`` again with a private flag, so the approved call
        takes the same path as any other: dry-run, action scope and the tool's own checks are all
        applied again. A second answer, an unknown id, or an expired one is a conflict and runs
        nothing.
        """
        if not isinstance(approved, bool):
            return {"error": {"code": "bad_request",
                              "message": "approved must be a boolean"}}
        # The entry moves to ``running`` rather than being dropped: the caller waits for the
        # finished result, so a slow approved tool is not read as "not waiting, not denied".
        entry = self._pending.pop(approval_id, None)
        if entry is None:
            running = self._running.get(approval_id)
            if running is not None and not running.done():
                return {"ok": True, "tool_name": self._running_tool.get(approval_id, ""),
                        "result": await running}
            return {"error": {"code": "already_resolved",
                              "message": f"no waiting approval {approval_id}"}}
        if time.time() > entry["expires_at"]:
            self._denied[approval_id] = "timed out"
            return {"error": {"code": "already_resolved", "message": "approval timed out"}}
        if not approved:
            self._denied[approval_id] = "denied"
            logger.info("[tools.py:approval] denied: %s", entry["tool_name"])
            return {"ok": False, "denied": True, "tool_name": entry["tool_name"],
                    "reason": "denied"}
        # The approved call goes through the normal dispatch body, so dry-run, action scope and the
        # tool's own checks are applied again rather than skipped. It runs as a task the caller can
        # await, and its result is recorded for anyone who asks again.
        loop = asyncio.get_event_loop()
        task = loop.create_task(self._run_approved(approval_id, entry))
        self._running[approval_id] = task
        self._running_tool[approval_id] = entry["tool_name"]
        result = await task
        return {"ok": True, "tool_name": entry["tool_name"], "result": result}

    async def _run_approved(self, approval_id: str, entry: dict) -> str:
        """Run one approved call and record its result. A failure is recorded, never raised."""
        try:
            result = await self.dispatch(
                entry["tool_name"], entry["_real_args"], _approved=approval_id)
            self._approved_results[approval_id] = result
            return result
        finally:
            self._running.pop(approval_id, None)
            self._running_tool.pop(approval_id, None)

    def deny_all(self, reason: str = "stopped") -> int:
        """Deny every waiting call (stop, hand-over, shutdown). Returns how many."""
        ids = list(self._pending)
        for approval_id in ids:
            self._denied[approval_id] = reason
            del self._pending[approval_id]
        return len(ids)

    def approved_result(self, approval_id: str) -> str:
        """The result an approved call produced, for the loop that waited for it."""
        return self._approved_results.get(approval_id, "{}")

    def denied_reason(self, approval_id: str) -> str | None:
        """Why an approval was denied (a timeout or a person), for the model's message."""
        return self._denied.get(approval_id)

    def expire_approvals(self, now: float | None = None) -> int:
        """Deny every waiting call past its deadline. Returns how many were denied.

        ``now`` is a test hook: pass a time after every deadline to deny the whole queue at once.
        """
        now = time.time() if now is None else now
        expired = [k for k, v in self._pending.items() if now > v["expires_at"]]
        for approval_id in expired:
            self._denied[approval_id] = "timed out"
            del self._pending[approval_id]
        return len(expired)

    async def dispatch(self, tool_name: str, arguments: dict, *, _approved: str | None = None) -> str:
        """Run one tool call. ``_approved`` marks a call a person has approved: it skips the queue
        but nothing else, so dry-run, action scope and the tool's own checks run again."""
        fn = self._dispatch.get(tool_name)
        if fn is None:
            return json.dumps({"error": f"Unknown tool: {tool_name}"})

        # Normalize any aliased parameter names before calling.
        aliases = self._ARG_ALIASES.get(tool_name, {})
        if aliases:
            arguments = {aliases.get(k, k): v for k, v in arguments.items()}
        # ``_approval`` is a request to change the mode, not a tool argument: a call that carries it
        # would reach fn(**arguments) as an unknown keyword.
        arguments = {k: v for k, v in arguments.items() if k != "_approval"}

        # Approval: a risky call waits for a person. It is queued, and the caller (the loop, the
        # controller, the REST API) gets a plain dict saying so; nothing has run.
        # The tool being judged, so risk_context knows whether this call may look at the page.
        self._pending_tool_name = tool_name
        self._pending_arguments = arguments
        # One live context per call: the world can change between two probes.
        context = await self.risk_context()
        if _approved is None:
            gate = self._approval_gate(tool_name, arguments, context)
            if gate is not None:
                return json.dumps(gate)

        # Dry-run: short-circuit any state-changing tool with a synthetic
        # result.  Read-only tools still execute so the model can reason
        # over real screen / filesystem state.
        if (
            self._safety_cfg.get("dry_run", False)
            and tool_name in self._STATE_CHANGING_TOOLS
        ):
            return json.dumps({
                "dry_run": True,
                "would_execute": {"tool": tool_name, "args": arguments},
                "note": "safety.dry_run is on — no real action was taken.",
            })

        # Action scoping: refuse if the request falls outside the allow list
        # or hits the block list.
        block = await self._check_action_scope(tool_name, arguments)
        if block is not None:
            return json.dumps(block)

        try:
            logger.info("[tools.py:dispatch] %s(%s)", tool_name, list(arguments.keys()))
            result = await fn(**arguments)
            if tool_name in self._STATE_CHANGING_TOOLS and self._backend is not None:
                self._backend.invalidate_cache()
            self._remember_real_observation(tool_name, arguments, result)
            self._remember_browser_url(tool_name, result)
            return json.dumps(result, default=str)
        except TypeError as e:
            # Print argument types to help diagnose "not str/PathLike" errors
            type_info = {k: type(v).__name__ for k, v in arguments.items()}
            msg = f"{e}  [arg types: {type_info}]"
            print(f"[tools.py:dispatch:{tool_name}] TypeError: {msg}")
            traceback.print_exc()
            return json.dumps({"error": msg})
        except Exception as e:
            print(f"[tools.py:dispatch:{tool_name}] {e}")
            traceback.print_exc()
            return json.dumps({"error": str(e)})

    def list_tools(self) -> list[str]:
        return sorted(self._dispatch.keys())

    def platform_summary(self) -> str:
        return platform_detect.summarize(self._platform_info)

    async def browser_target(self) -> dict | None:
        """The element the current call's selector really hits, read from the page itself.

        Asked only for ``browser_click``/``browser_fill``/``browser_press``, because every other
        call (fs_read, desktop_click, ...) must not wake the browser. ``describe`` never launches
        one: with no page open it returns an error, which the risk table reads as "unknown" and
        waits. Returns None when there is nothing to describe.
        """
        backend = getattr(self, "_browser_backend", None)
        describe = getattr(backend, "describe", None) if backend is not None else None
        if describe is None:
            return None
        pending_name = self._pending_tool_name
        if pending_name not in self._NEEDS_BROWSER_TARGET:
            return None
        selector = str(self._pending_arguments.get("selector") or "")
        if not selector:
            return {"error": "no selector"}
        try:
            out = await describe(selector)
        except Exception as e:
            return {"error": f"describe failed: {e}"}
        return out if isinstance(out, dict) else {"error": "describe returned nothing"}

    def backend_capabilities(self) -> dict:
        return dict(self._backend_caps)
