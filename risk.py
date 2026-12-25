"""
risk.py — which tool calls need a person to say yes first.

One pure function, ``risk_of(tool_name, arguments) -> (risky, reason)``. It looks at the call, never at
the screen text the model quotes back: a model that reads "Delete my photos" off the screen cannot
lower the risk of the click that follows it.

The table is by tool and by what the arguments say. Risky by contract:

* ``shell_run`` and ``desktop_launch`` always;
* a file write or delete (``fs_write``, ``fs_delete``, any tool whose name says so);
* an unknown tool, so a new tool cannot start life unguarded;
* a key that commits or destroys: Enter, Delete, ctrl+Enter, alt+F4;
* typing into a password field;
* a click or invoke whose target text matches a committing word (send, submit, delete, buy, pay...);
* browser navigation to a new site;
* a coordinate click with no known element behind it.

``safety.approval`` decides how the risk is used: ``risky`` (the default, only the risky ones wait),
``each`` (every call waits), ``off`` (nothing waits). A request can only make it stricter.
"""

from __future__ import annotations

import re
from typing import Any

RISKY_TOOLS = frozenset({
    "shell_run",
    "desktop_launch",
})

# Tools that only read. Everything not here and not matched below is an unknown tool, which is risky:
# a new tool cannot start life unguarded.
SAFE_TOOLS = frozenset({
    "desktop_screenshot", "desktop_screenshot_marked", "desktop_list_windows",
    "desktop_get_active_window", "desktop_find_element", "desktop_get_window_tree",
    "desktop_describe_screen", "desktop_get_monitors", "desktop_get_mouse_position",
    "desktop_observe", "desktop_wait_for",
    "fs_read", "fs_list", "fs_stat",
    "browser_snapshot", "browser_screenshot", "browser_get_url",
    "plan_get", "plan_update_step", "checkpoint",
    "skill_list", "skill_run", "skill_save",
    "ask_subagent", "get_artifact", "list_artifacts",
    "desktop_wait_for",
})

# Any tool whose name carries one of these is a file change.
_FILE_VERBS = ("write", "delete", "remove", "mkdir", "move", "rename", "copy", "chmod", "truncate")

# Keys that commit, close or destroy.
_RISKY_KEYS = frozenset({
    "enter", "return", "delete", "backspace", "ctrl+enter", "ctrl+return",
    "alt+f4", "ctrl+w", "cmd+w", "escape", "esc",
})

# Words in a target's name or role that mean a click or invoke does something irreversible.
_COMMIT_WORDS = (
    "send", "submit", "delete", "remove", "buy", "pay", "order", "post", "publish",
    "install", "uninstall", "accept", "allow", "sign in", "signin", "log in", "login",
    "transfer", "format", "reset", "shut down", "shutdown", "erase", "wipe", "confirm",
)

# A password field, by its role or its name.
_PASSWORD_HINT = re.compile(r"pass(word|wd)?|passwd|pin|secret|credential|otp|2fa", re.I)
_URL = re.compile(r"https?://([^\s/]+)", re.I)


def _text(*values: Any) -> str:
    """The lower-cased text of the arguments, for matching. Never raises."""
    return " ".join(str(v) for v in values if v is not None).lower()


def _mask(value: str) -> str:
    """A secret-looking argument, hidden from the approval request the model and the person see."""
    if len(value) <= 8:
        return "***"
    return value[:3] + "***"


def mask_arguments(tool_name: str, arguments: dict) -> dict:
    """*arguments* with secret-looking values masked, for the approval step and the log."""
    masked: dict = {}
    for key, value in (arguments or {}).items():
        text = str(value)
        # A value that is itself a long single token is a key or a token, so it is masked. Anything
        # else is shown, so the person can see what is about to run; the element's name (which names
        # a password field) is shown deliberately, it tells them what is at stake.
        if re.fullmatch(r"[A-Za-z0-9_\-]{20,}", text):
            masked[key] = _mask(text)
        else:
            masked[key] = value
    return masked


def risk_of(tool_name: str, arguments: dict) -> tuple[bool, str]:
    """``(risky, reason)`` for one call. Pure: no config, no screen text, no state."""
    args = arguments or {}
    name = (tool_name or "").strip()

    if not name:
        return True, "no tool name"

    if name in RISKY_TOOLS:
        return True, f"{name} runs a command on this machine"

    if any(verb in name for verb in _FILE_VERBS):
        return True, f"{name} changes the filesystem"

    # ── Keys ──────────────────────────────────────────────────────────────
    if name in ("desktop_hotkey", "desktop_key", "desktop_press", "desktop_send_keys"):
        keys = _text(args.get("keys"), args.get("key"), args.get("hotkeys"))
        pressed = {part.strip().lower() for part in re.split(r"[+\s]+", keys) if part.strip()}
        for key in pressed:
            if key in _RISKY_KEYS:
                return True, f"the {key} key commits or closes"
        return False, ""

    # ── Typing ─────────────────────────────────────────────────────────────
    if name in ("desktop_type", "desktop_type_text", "desktop_set_value", "element_set_value"):
        target = _text(args.get("element_name"), args.get("name"), args.get("control_type"),
                       args.get("target"), args.get("element_id"))
        if _PASSWORD_HINT.search(target):
            return True, "typing into a password field"
        return False, ""

    # ── Clicks and invokes ─────────────────────────────────────────────────
    if name in ("desktop_click", "desktop_click_text", "desktop_click_mark",
                "desktop_click_element", "desktop_invoke", "element_click", "element_invoke",
                "desktop_double_click", "desktop_right_click"):
        target = _text(args.get("element_name"), args.get("name"), args.get("text"),
                       args.get("mark_id"), args.get("element_id"), args.get("control_type"))
        for word in _COMMIT_WORDS:
            if word in target:
                return True, f"the target is named {word!r}"
        # a coordinate click with no known element behind it
        if name == "desktop_click" and not any(
            args.get(k) for k in ("element_name", "name", "text", "mark_id", "element_id")
        ):
            return True, "a coordinate click with no known element"
        return False, ""

    # ── Browser navigation ─────────────────────────────────────────────────
    if name in ("browser_navigate", "browser_open", "browser_goto", "browser_new_tab"):
        url = str(args.get("url") or args.get("href") or "")
        match = _URL.search(url)
        if match and str(args.get("same_site", "")).lower() not in ("1", "true", "yes"):
            return True, "browser navigation to another site"
        return False, ""

    # ── Anything else the model invents ────────────────────────────────────
    if name in SAFE_TOOLS:
        return False, ""
    return True, f"{name} is not a known tool"
