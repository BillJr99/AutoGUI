"""
risk.py — which tool calls need a person to say yes first.

One pure function, ``risk_of(tool_name, arguments, context)``. It looks at the call, and at the
**context the registry built from its own state**, never at the words the model put in its own
arguments: a model that writes ``{"x": 5, "y": 5, "name": "logo"}`` cannot make a click harmless by
naming it. Words from the model may raise the risk, never lower it.

``context`` is built by the registry from its own last observation, the real active window and the
browser's real address. With no context there is nothing to judge, so the call waits: a caller that
builds no context gets the safe answer.

The table, by tool and by what the call plus the context say. Every name here is one the registry
really registers; a test compares this module's lists against the schemas.

* ``shell_run`` and ``desktop_launch`` always;
* a file write (``fs_write``, and any tool whose name carries a file verb);
* an unknown tool, so a new tool cannot start life unguarded;
* a key that commits or destroys: Enter, Delete, Space, Backspace, ctrl+Enter, alt+F4, cmd+q,
  ctrl+q, ctrl+shift+w, shift+Delete, win+r, cmd+Space, ctrl+alt+t; any other key waits until the
  real active window is on record. ``ctrl+s`` is deliberately absent (it only saves);
* typing into a password field, or text that presses Enter or Tab, or typing into a terminal; any
  other typing waits until the real active window is on record;
* a click whose resolved target is named send, submit, delete, buy, pay and similar; a browser click
  also reads its selector for those words;
* a click by id, mark or index whose name cannot be resolved from the last observation;
* browser navigation to another site, or to anything that is not http(s);
* ``browser_eval``, ``browser_close``, ``skill_run``, ``skill_save`` and ``memory_note`` always;
* ``ask_subagent`` only when the helper's own calls go through the same gate
  (``context['subagent_gated']``, which the registry sets by checking the helper's allow-list);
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

# Tools that only read or move the pointer. Everything not here and not matched below is an unknown
# tool, which is risky: a new tool cannot start life unguarded. Names are the real registry's schemas.
SAFE_TOOLS = frozenset({
    "desktop_screenshot", "desktop_screenshot_marked", "desktop_list_windows",
    "desktop_get_active_window", "desktop_find_element", "desktop_find_text",
    "desktop_get_window_tree", "desktop_get_window_text", "desktop_describe_screen",
    "desktop_get_cursor_pos", "desktop_mouse_move", "desktop_wait_for",
    "desktop_activate_window",
    "fs_read", "fs_list",
    "browser_get_text", "browser_screenshot", "browser_back", "browser_forward",
    "browser_reload",
    "plan_get", "plan_update_step", "checkpoint", "budget_status",
    "skill_list", "list_artifacts", "get_artifact", "memory_get",
})

# Tools that change state but are judged by their arguments below, not always risky.
JUDGED_TOOLS = frozenset({
    "desktop_click", "desktop_click_text", "desktop_click_mark", "desktop_click_element",
    "desktop_type", "desktop_hotkey", "desktop_scroll", "browser_fill",
    "browser_navigate", "browser_click", "browser_press",
    "ask_subagent", "fs_write",
})

# Tools that always wait, whatever their arguments. browser_close shuts the page down, so it is here
# rather than judged: there is nothing in its (empty) arguments to judge.
ALWAYS_TOOLS = frozenset({
    "browser_eval", "browser_close", "skill_run", "skill_save", "memory_note",
})

# Any tool whose name carries one of these is a file change.
_FILE_VERBS = ("write", "delete", "remove", "mkdir", "move", "rename", "copy", "chmod", "truncate")

# Keys that commit, close or destroy. A chord is compared as a set of its parts: ctrl+enter is
# {"ctrl", "enter"}, so both "ctrl+enter" and ["ctrl","enter"] match.
_RISKY_KEYS = frozenset({"enter", "return", "delete", "backspace", "escape", "esc", "space"})
# Chords that open a run box or a terminal, or quit and close. ctrl+s is deliberately absent: it only
# saves, which the model does often and a person can undo.
_RISKY_CHORDS = (
    frozenset({"ctrl", "enter"}), frozenset({"ctrl", "return"}),
    frozenset({"ctrl", "w"}), frozenset({"cmd", "w"}), frozenset({"alt", "f4"}),
    frozenset({"cmd", "q"}), frozenset({"ctrl", "q"}),
    frozenset({"ctrl", "shift", "w"}), frozenset({"shift", "delete"}),
    frozenset({"win", "r"}), frozenset({"cmd", "space"}),
    frozenset({"ctrl", "alt", "t"}),
)

# Words in a target's name or role that mean a click or invoke does something irreversible.
# Matched on word boundaries, so "Shopping list" and "Opinion" are not "send" or "pin".
_COMMIT_WORDS = (
    "send", "submit", "delete", "remove", "buy", "pay", "order", "post", "publish",
    "install", "uninstall", "accept", "allow", "sign in", "signin", "log in", "login",
    "transfer", "format", "reset", "shut down", "shutdown", "erase", "wipe", "confirm",
)
_COMMIT_RE = re.compile(
    r"\b(" + "|".join(re.escape(w) for w in _COMMIT_WORDS) + r")\b", re.I)

# A password field, by its role or its name. Words are whole words ("pin" does not match "shopping"),
# and a *value* key only counts when the call names the field it belongs to, never from the key alone.
_PASSWORD_HINT = re.compile(
    r"\bpass(?:word|wd)?\b|\bpasswd\b|\bpin\b|\bsecret\b|credential|\botp\b|\b2fa\b", re.I)
_PASSWORD_FIELD_KEYS = ("element_name", "name", "target", "control_type", "role",
                        "description", "window_title")
_URL = re.compile(r"https?://([^\s/]+)", re.I)
_HTTP = re.compile(r"^https?://", re.I)
# A terminal-looking window, from the registry's context (never the model's words).
_TERMINAL_HINT = re.compile(
    r"\b(term(?:inal)?|console|shell|powershell|cmd|iterm|alacritty|kitty)\b", re.I)

# A secret-looking run inside a longer value. The scheme word and its value are matched as one
# unit (``Bearer <token>``, ``Basic <token>``) at any length, so the generic ``key=value`` rule
# cannot eat "Authorization: Bearer" and leave the token on screen. Then an attached client flag
# (``mysql -phunter22``), an unattached ``--password VALUE``, and a bare long token.
_AUTH_SCHEME = re.compile(
    r"(?P<prefix>(?:[A-Za-z][A-Za-z0-9_-]*)\s*:\s*)?(?P<scheme>\b(?:[Bb]earer|[Bb]asic)\s+[^\s'\"]+)"
)
_SECRET_KEY = r"(?i:api[_-]?key|token|secret|password|passwd|authorization)"
# The auth scheme is matched as its own pattern first and replaced as a unit, so the later
# ``key=value`` pattern cannot eat "Authorization: Bearer" and leave the token on screen. A single
# alternation cannot do this: the leftmost alternative wins, and both rules start at "Authorization".
_SECRET_PARTS = tuple(
    re.compile(pattern)
    for pattern in (
        _AUTH_SCHEME,
        re.compile(r"-(?:p|P)[A-Za-z0-9!@#$%^&*_+=.@-]{6,}\b"),
        re.compile(r"--?(?:password|token|secret|api[_-]?key)[ =]\S+"),
        re.compile(r"\b(?:api[_-]?key|token|secret|password|passwd)\s*[:=]\s*\S+"),
        re.compile(r"[A-Za-z0-9_\-]{20,}"),
    )
)

def _text(*values: Any) -> str:
    """The lower-cased text of the arguments, for matching. Never raises."""
    return " ".join(str(v) for v in values if v is not None).lower()


def _mask(value: str) -> str:
    """A secret-looking argument, hidden from the approval request the model and the person see."""
    if len(value) <= 8:
        return "***"
    return value[:3] + "***"


def mask_arguments(tool_name: str, arguments: dict) -> dict:
    """*arguments* with secret-looking parts hidden, for the approval step and the log.

    A password field's value is hidden whatever it is (the field's name says what it holds), a long
    single token is hidden, and a secret *inside* a longer value is hidden while the rest stays
    readable (``curl -H 'Bearer ***' https://…``).
    """
    arguments = arguments or {}
    password_field = _password_field(arguments)
    masked: dict = {}
    for key, value in arguments.items():
        if password_field and str(key).lower() in ("text", "value", "typed_text", "content"):
            masked[key] = "***"
        else:
            masked[key] = _mask_value(str(key), value, password_field)
    return masked


def _password_field(arguments: dict) -> bool:
    """Whether the call names a password field.

    Only the keys that name a field count. The second loop that used to read the constant names
    ``text``/``value``/... could never match anything and is gone: a typing call whose *field* is a
    password box is caught by ``mask_arguments`` reading the same keys.
    """
    for key in _PASSWORD_FIELD_KEYS:
        if _PASSWORD_HINT.search(str(arguments.get(key) or "")):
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
    return _mask_parts(text)


def _mask_one(run: str) -> str:
    """One matched secret run, masked: keep a scheme word or the key of a key=value."""
    words = run.split(None, 1)
    if len(words) == 2 and words[0].lower() in ("bearer", "basic"):
        return f"{words[0]} ***"
    match = re.match(r"^(--?[A-Za-z_]+)?([=:])(\s*)(\S+)$", run)
    if match:
        prefix, sep, space, _value = match.groups()
        return f"{prefix}{sep}{space}***"
    if run[:2] in ("-p", "-P"):
        return run[:2] + "***"
    return "***"

def _mask_parts(text: str) -> str:
    """Mask the secret-looking runs inside *text* and leave the rest readable.

    Each shape has its own pattern, tried longest-first (see ``_SECRET_PARTS``). A scheme keeps its
    word (``Authorization: Bearer ***``) because that tells the person which credential was used; an
    attached flag keeps its dash (``mysql -p***``); everything else becomes ``***``.
    """
    if not text:
        return text
    masked = text
    for index, pattern in enumerate(_SECRET_PARTS):
        if index == 0:
            # the auth pattern carries the readable "Authorization:" prefix as a named group
            masked = pattern.sub(
                lambda m: f"{m.group('prefix') or ''}{_mask_one(m.group('scheme'))}", masked)
        else:
            masked = pattern.sub(lambda m: _mask_one(m.group(0)), masked)
    return masked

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


def _rect_of(candidate: dict) -> tuple | None:
    """An element's rectangle as (x, y, width, height), from whatever shape carries it."""
    rect = candidate.get("rect") or candidate.get("bounds") or {}
    try:
        x = int(rect.get("x", candidate.get("x", 0)))
        y = int(rect.get("y", candidate.get("y", 0)))
        w = int(rect.get("width", rect.get("w", candidate.get("width", 0))))
        h = int(rect.get("height", rect.get("h", candidate.get("height", 0))))
        return x, y, w, h
    except (TypeError, ValueError):
        return None


def _point_inside(point: tuple, rect: tuple) -> bool:
    """Whether (x, y) lies in a rectangle."""
    px, py = point
    rx, ry, rw, rh = rect
    return rx <= px < rx + rw and ry <= py < ry + rh


def _target_name(arguments: dict, context: dict) -> str:
    """The target's name from the registry's observation, not from the model's words.

    A mark or an element id is looked up by identity in the marks and elements the registry really
    recorded, and an unresolved id is left unresolved (the caller waits). A coordinate click is
    judged on the element whose rectangle contains the point; nothing else may stand in for it.
    A browser target must be found on the page the registry read. The model's own name or text is
    never used to resolve a target.
    """
    ctx = context or {}
    observation = ctx.get("observation") or {}
    wanted = arguments.get("mark_id")
    if wanted is None:
        wanted = arguments.get("element_id")
    if wanted is None:
        wanted = arguments.get("index")
    # mark_id looks only in marks; element_id and index only in elements. ``marks or elements``
    # made an index match a mark and judged the wrong control.
    candidates = observation.get("marks" if "mark_id" in arguments else "elements") or []
    if wanted is not None:
        for candidate in candidates:
            if str(candidate.get("id")) == str(wanted) \
                    or str(candidate.get("mark_id")) == str(wanted) \
                    or str(candidate.get("element_id")) == str(wanted):
                return _text(candidate.get("name"), candidate.get("role"), candidate.get("description"))
        # the id was addressed and is not in the observation: unresolved, so the caller waits
        return ""
    # A browser target is not matched here at all: the page itself answers which element its selector
    # hits (``context["browser_target"]``, from describe()). A Python substring match would judge a
    # different element than Playwright clicks.

    # A coordinate click: the element whose rectangle holds the point, and no other.
    point = (arguments.get("x"), arguments.get("y"))
    if point[0] is not None and point[1] is not None:
        under = ctx.get("element_at_point")
        if isinstance(under, dict):
            rect = _rect_of(under)
            if rect is not None and _point_inside(point, rect):
                return _text(under.get("name"), under.get("role"))
        # The smallest rectangle holding the point wins: a window's rect contains the button in it,
        # so the first hit would name the window rather than the control under the pointer.
        hits = [(rect, c) for rect, c in ((_rect_of(c), c) for c in candidates)
                if rect is not None and _point_inside(point, rect)]
        if not hits:
            return ""
        rect, candidate = min(hits, key=lambda item: item[0][2] * item[0][3])
        return _text(candidate.get("name"), candidate.get("role"), candidate.get("description"))
    return ""

def _browser_element_risk(name: str, args: dict, ctx: dict, target: str) -> tuple[bool, str]:
    """Judge a browser call on the element the page itself says its selector hits.

    ``ctx["browser_target"]`` comes from ``describe(selector)``, which uses the same engine Playwright
    clicks with (``locator(selector).first``), so what is judged is what will be clicked. No target, an
    error, or more than one match means unknown, and unknown waits. A submitting control and a password
    box always wait.
    """
    if not ctx.get("browser_url"):
        return True, "the browser's real address is unknown"
    element = ctx.get("browser_target")
    if not isinstance(element, dict) or element.get("error"):
        return True, "the selector could not be described on the page"
    fields = _text(element.get("text"), element.get("parent_text"), element.get("aria"),
                   element.get("title"), element.get("value"))
    kind = str(element.get("tag") or "").lower()
    role_type = str(element.get("type") or "").lower()
    if name == "browser_fill" and role_type == "password":
        return True, "the selector is a password field"
    if role_type == "submit" or kind == "button":
        return True, "the selector submits a form"
    if _COMMIT_RE.search(fields):
        return True, "the target is named a committing word"
    return False, ""


def risk_of(tool_name: str, arguments: dict, context: dict | None = None) -> tuple[bool, str]:
    """``(risky, reason)`` for one call. Pure: no config, no screen text, no state.

    *context* is the registry's own view (observation, active window, browser address). With none,
    a call that needs a context to be judged waits.
    """
    args = arguments or {}
    ctx = context or {}
    name = (tool_name or "").strip()

    if not name:
        return True, "no tool name"

    if name in RISKY_TOOLS:
        return True, f"{name} runs a command on this machine"

    if any(verb in name for verb in _FILE_VERBS):
        return True, f"{name} changes the filesystem"

    if name in ALWAYS_TOOLS:
        return True, f"{name} acts without anything to judge"

    # ── Keys ──────────────────────────────────────────────────────────────
    # M4: a real key rule needs a single key or a chord of two or three parts. The old rule read
    # "ctrl+a" as the set {ctrl, a} and let it run: it dropped the modifier and matched on "a".
    if name in ("desktop_hotkey", "browser_press"):
        raw = args.get("keys", args.get("key", args.get("hotkeys")))
        keys = _keyset(raw)
        if not keys:
            return True, "no key was given"
        if len(keys) > 4:
            return True, "an implausible number of keys"
        hit = keys & _RISKY_KEYS
        if hit:
            return True, f"the {sorted(hit)[0]} key commits or closes"
        for chord in _RISKY_CHORDS:
            if chord <= keys:
                return True, "a chord quits or closes"
        # Any other key or chord still goes to whatever has focus. It is judged as strictly as a
        # click: with no real active window on record it waits, and with one it runs.
        if not ctx.get("active_window"):
            return True, "the real active window is unknown"
        return False, ""

    # ── Typing ─────────────────────────────────────────────────────────────
    # A typing call goes to whatever has focus. With no real active window on record there is nothing
    # safe to judge it against, so it waits; a plain letter key the model asks for is no different.
    if name in ("desktop_type", "browser_fill"):
        target = _text(_target_name(args, ctx))
        element = ctx.get("element")
        if isinstance(element, dict):
            target = _text(target, element.get("name"), element.get("role"))
        # The page's own answer for this selector decides: describe() used the same engine the click
        # would. A fill the page says nothing about waits rather than typing blind into a guess.
        described = ctx.get("browser_target")
        if isinstance(described, dict):
            if not described.get("error") and str(described.get("type") or "").lower() == "password":
                return True, "typing into a password field"
        elif described is not None:
            return True, "the selector could not be described on the page"
        if _password_field(args) or _PASSWORD_HINT.search(target):
            return True, "typing into a password field"
        if name == "browser_fill" and args.get("selector") and described is None:
            return True, "the selector matched nothing on the page"
        typed = str(args.get("text", args.get("value", "")))
        if re.search(r"[\r\n\t]", typed):
            return True, "the text presses Enter or Tab"
        window = _text(ctx.get("active_window"))
        if _TERMINAL_HINT.search(window):
            return True, "typing into a terminal"
        if not window:
            return True, "the real active window is unknown"
        return False, ""

    # ── Clicks ─────────────────────────────────────────────────────────────
    if name in ("desktop_click", "desktop_click_text", "desktop_click_mark",
                "desktop_click_element", "browser_click"):
        target = _target_name(args, ctx)
        if _COMMIT_RE.search(target):
            return True, "the target is named a committing word"
        addressed = any(args.get(k) is not None for k in ("mark_id", "element_id", "index"))
        # An index of 0 is a real target, so the test is ``is not None`` and not truthiness.
        if addressed and not target:
            return True, "the target's name could not be resolved from the observation"
        if name == "desktop_click" and not target and not addressed:
            return True, "a coordinate click with no known element"
        # A browser call resolves its element on the page the registry just read (textContent,
        # aria-label, id, name, type). No match means the page says nothing about the selector, so it
        # waits; a match whose type is password or whose words commit also waits.
        if name in ("browser_click", "browser_fill"):
            return _browser_element_risk(name, args, ctx, target)
        # a lie in the model's own name can only raise the risk
        claimed = _text(args.get("name"), args.get("text"), args.get("description"),
                        args.get("element_name"))
        if not _COMMIT_RE.search(target) and _COMMIT_RE.search(claimed):
            return True, "the model's own description says the target commits"
        if not target:
            return True, "the click's target is unknown"
        return False, ""

    # ── Browser navigation ─────────────────────────────────────────────────
    if name in ("browser_navigate",):
        url = str(args.get("url") or args.get("href") or "")
        if not _HTTP.match(url):
            return True, f"{url or 'no url'} is not http(s)"
        # The real address only: a current_url in the model's own arguments is a claim, not a fact.
        current = ctx.get("browser_url")
        match = _URL.search(url)
        if current:
            here = _URL.search(str(current))
            if here and match and match.group(1).lower() != here.group(1).lower():
                return True, "browser navigation to another site"
        else:
            # no real address to compare with: the model's claim is not one
            return True, "the browser's real address is unknown"
        return False, ""

    # ── Subagent ───────────────────────────────────────────────────────────
    if name == "ask_subagent":
        if not ctx.get("subagent_gated"):
            return True, "the subagent's own calls do not go through the same gate"
        return False, ""

    # ── Anything else ──────────────────────────────────────────────────────
    if name in SAFE_TOOLS or name in JUDGED_TOOLS:
        return False, ""
    return True, f"{name} is not a known tool"
