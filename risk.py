"""
risk.py — which tool calls need a person to say yes first.

One pure function, ``risk_of(tool_name, arguments) -> (risky, reason)``. It looks at the call, never at
the screen text the model quotes back: a model that reads "Delete my photos" off the screen cannot
lower the risk of the click that follows it.

The table is by tool and by what the arguments say:

* ``shell_run`` and ``desktop_launch`` always;
* a file write or delete (``fs_write``, ``fs_delete``, any tool whose name says so);
* an unknown tool, so a new tool cannot start life unguarded;
* a key that commits or destroys: Enter, Delete, ctrl+Enter, alt+F4;
* typing into a password field, or typing text that presses Enter;
* a click or invoke whose resolved target is named send, submit, delete, buy, pay and similar;
* a click by id, mark or index whose name cannot be resolved from the last observation;
* browser navigation that is not http(s) to the page's current site;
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
    "desktop_get_active_window", "desktop_find_element", "desktop_get_window_text",
    "desktop_find_text", "desktop_get_window_tree", "desktop_describe_screen",
    "desktop_get_monitors", "desktop_get_mouse_position", "desktop_get_cursor_pos",
    "desktop_observe", "desktop_wait_for", "desktop_get_active_app",
    "fs_read", "fs_list", "fs_stat",
    "browser_snapshot", "browser_screenshot", "browser_get_url",
    "plan_get", "plan_update_step", "checkpoint",
    "skill_list", "get_artifact", "list_artifacts",
})

# Tools that change state. Anything in neither list is unknown, so risky.
KNOWN_STATE_TOOLS = frozenset({
    "desktop_click", "desktop_click_text", "desktop_click_mark", "desktop_click_element",
    "desktop_double_click", "desktop_right_click", "desktop_invoke",
    "desktop_type", "desktop_type_text", "desktop_set_value", "desktop_hotkey",
    "desktop_key", "desktop_press", "desktop_send_keys", "desktop_scroll",
    "desktop_drag", "desktop_drop", "desktop_activate_window", "desktop_close_window",
    "desktop_set_clipboard", "element_click", "element_invoke", "element_set_value",
    "fs_write", "fs_delete", "fs_mkdir", "fs_move", "fs_copy", "fs_chmod",
    "browser_navigate", "browser_open", "browser_goto", "browser_new_tab",
    "browser_back", "browser_forward", "browser_reload", "browser_click",
    "browser_type", "browser_press", "browser_evaluate",
    "skill_run", "skill_save", "ask_subagent", "memory_note",
})

# Any tool whose name carries one of these is a file change.
_FILE_VERBS = ("write", "delete", "remove", "mkdir", "move", "rename", "copy", "chmod", "truncate")

# Keys that commit, close or destroy. A chord is the set of its parts: ctrl+enter is
# {"ctrl", "enter"}, so the parts are compared as a set and not as one string.
_RISKY_KEYS = frozenset({"enter", "return", "delete"})
# A single key that is a whole chord (alt+f4) is a chord, so it is caught by _RISKY_CHORDS below.
_RISKY_CHORDS = (frozenset({"ctrl", "enter"}), frozenset({"ctrl", "return"}),
                 frozenset({"ctrl", "w"}), frozenset({"cmd", "w"}),
                 frozenset({"alt", "f4"}))

# Words in a target's name or role that mean a click or invoke does something irreversible.
_COMMIT_WORDS = (
    "send", "submit", "delete", "remove", "buy", "pay", "order", "post", "publish",
    "install", "uninstall", "accept", "allow", "sign in", "signin", "log in", "login",
    "transfer", "format", "reset", "shut down", "shutdown", "erase", "wipe", "confirm",
)

# A password field, by its role or its name.
_PASSWORD_HINT = re.compile(r"pass(word|wd)?|passwd|pin|secret|credential|otp|2fa", re.I)
_URL = re.compile(r"https?://([^\s/]+)", re.I)
_HTTP = re.compile(r"^https?://", re.I)
# A terminal-looking window, for typing.
_TERMINAL_HINT = re.compile(r"\b(term|terminal|console|shell|powershell|cmd|iterm|alacritty|kitty)\b", re.I)


def _text(*values: Any) -> str:
    """The lower-cased text of the arguments, for matching. Never raises."""
    return " ".join(str(v) for v in values if v is not None).lower()


def _mask(value: str) -> str:
    """A secret-looking argument, hidden from the approval request the model and the person see."""
    if len(value) <= 8:
        return "***"
    return value[:3] + "***"


def mask_arguments(tool_name: str, arguments: dict) -> dict:
    """*arguments* with secret-looking values masked, for the approval step and the log.

    A password field's value is masked whatever it is (the field's name says what it holds), as is a
    value that is itself a long single token. Nested dicts and lists are walked.
    """
    arguments = arguments or {}
    masked: dict = {}
    for key, value in arguments.items():
        masked[key] = _mask_value(str(key), value, _password_field(arguments))
    return masked


def _password_field(arguments: dict) -> bool:
    """Whether the call names a password field: the field's own key, or a sibling that names it."""
    for key in ("element_name", "name", "target", "control_type", "id"):
        if _PASSWORD_HINT.search(str(arguments.get(key) or "")):
            return True
    for key in ("text", "value", "typed_text", "content", "fields"):
        if _PASSWORD_HINT.search(str(key)):
            return True
    return False


def _mask_value(key: str, value: Any, password_field: bool = False) -> Any:
    """One value, masked. Nested dicts and lists are walked with the same rule."""
    if isinstance(value, dict):
        return {k: _mask_value(str(k), v, password_field) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(key, item, password_field) for item in value]
    text = str(value)
    if password_field and str(key).lower() in ("text", "value", "typed_text", "content"):
        return "***"
    if _PASSWORD_HINT.search(key):
        return "***"
    if re.fullmatch(r"[A-Za-z0-9_\-]{20,}", text):
        return _mask(text)
    return value


def _keyset(keys: Any) -> set[str]:
    """A chord as a set of lower-cased key names. ``["ctrl","enter"]``, ``"ctrl+enter"`` and
    ``["alt","f4"]`` all work; a list is a sequence of keys, so each entry is taken as a chord."""
    parts: list[str] = []
    if isinstance(keys, (list, tuple)):
        for entry in keys:
            parts.extend(str(entry).replace("+", " ").split())
    else:
        parts.extend(str(keys).replace("+", " ").split())
    return {part.strip().lower() for part in parts if part.strip()}


def _resolved_target(arguments: dict) -> str:
    """The target's name from the last observation, when the call carries one.

    A click by ``mark_id``, ``element_id`` or index has no words in it, so without the resolved name
    there is nothing to judge: the caller passes the observation through ``observation``.
    """
    for key in ("element_name", "name", "text", "role", "description"):
        value = arguments.get(key)
        if value:
            return _text(value)
    observation = arguments.get("observation")
    if isinstance(observation, dict):
        wanted = arguments.get("mark_id") or arguments.get("element_id") or arguments.get("index")
        for element in (observation.get("elements") or observation.get("marks") or []):
            if str(element.get("mark_id")) == str(wanted) or str(element.get("element_id")) == str(wanted):
                return _text(element.get("name"), element.get("role"))
    return ""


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
        keys = _keyset(args.get("keys", args.get("key", args.get("hotkeys"))))
        if keys & _RISKY_KEYS:
            return True, f"the {sorted(keys & _RISKY_KEYS)[0]} key commits or closes"
        for chord in _RISKY_CHORDS:
            if chord <= keys:
                return True, "a chord commits or closes"
        return False, ""

    # ── Typing ─────────────────────────────────────────────────────────────
    if name in ("desktop_type", "desktop_type_text", "desktop_set_value", "element_set_value"):
        target = _text(args.get("element_name"), args.get("name"), args.get("control_type"),
                       args.get("target"), args.get("element_id"))
        if _PASSWORD_HINT.search(target):
            return True, "typing into a password field"
        typed = str(args.get("text", args.get("value", "")))
        if re.search(r"[\r\n\t]", typed):
            return True, "the text presses Enter or Tab"
        window = _text(args.get("window_title"), args.get("active_window"))
        if _TERMINAL_HINT.search(window):
            return True, "typing into a terminal"
        return False, ""

    # ── Clicks and invokes ─────────────────────────────────────────────────
    if name in ("desktop_click", "desktop_click_text", "desktop_click_mark",
                "desktop_click_element", "desktop_invoke", "element_click", "element_invoke",
                "desktop_double_click", "desktop_right_click"):
        target = _resolved_target(args)
        for word in _COMMIT_WORDS:
            if word in target:
                return True, f"the target is named {word!r}"
        # a click by id, mark or index whose name could not be resolved: nothing to judge
        addressed = any(args.get(k) for k in ("mark_id", "element_id", "index"))
        if addressed and not target:
            return True, "the target's name could not be resolved from the observation"
        # a coordinate click with no known element behind it
        if name == "desktop_click" and not target and not addressed:
            return True, "a coordinate click with no known element"
        return False, ""

    # ── Browser navigation ─────────────────────────────────────────────────
    if name in ("browser_navigate", "browser_open", "browser_goto", "browser_new_tab"):
        url = str(args.get("url") or args.get("href") or "")
        if not _HTTP.match(url):
            return True, f"{url or 'no url'} is not http(s)"
        current = args.get("current_url")
        match = _URL.search(url)
        if current:
            here = _URL.search(str(current))
            if here and match and match.group(1).lower() != here.group(1).lower():
                return True, "browser navigation to another site"
        return False, ""

    # ── Anything else ──────────────────────────────────────────────────────
    if name in SAFE_TOOLS:
        return False, ""
    if name in KNOWN_STATE_TOOLS:
        return False, ""
    return True, f"{name} is not a known tool"
