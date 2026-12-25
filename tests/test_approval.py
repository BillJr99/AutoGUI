"""
test_approval.py — the tool-call approval gate.

A risky call does not run: it waits, the answer is a person's decision, and the call runs exactly once
with its exact arguments. The tests drive the registry through recorders, never a real tool: no test
here sends a command that could reach a shell, and no test relies on a dangerous string to look risky
(the recorder is wired to the tool name, so the text is just "echo approval-test").

The risk table reads a ``context`` the registry builds from its own state (the last observation, the
real active window, the browser's real address). The model's own argument words are never read to
*lower* a risk, so these tests pass a context where the target's name matters.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import risk  # noqa: E402
from tools.registry import ToolRegistry  # noqa: E402

SAFE_COMMAND = "echo approval-test"


def _context(*, name="", role="", window="", url=None, observation=None, gated=None):
    """A registry context, as the registry would build it from its own state."""
    ctx = {}
    if name or role or observation is not None:
        ctx["observation"] = observation or {
            "element": {"name": name, "role": role, "element_id": 1}}
        ctx["element"] = ctx["observation"].get("element")
    if window:
        ctx["active_window"] = window
    if url:
        ctx["browser_url"] = url
    if gated:
        ctx["subagent_gated"] = True
    return ctx


class Recorder:
    """A tool body that records what it was called with. Nothing runs."""

    def __init__(self, name="recorder"):
        self.name = name
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, **arguments):
        self.calls.append((self.name, arguments))
        return {"ok": True, "tool": self.name}


@pytest.fixture()
def registry():
    """A registry whose risky tools are recorders, so no real click or command can happen."""
    cfg = {
        "safety": {"approval": "risky", "dry_run": False},
        "tools": {"allowed_desktop": True},
    }
    reg = ToolRegistry(cfg)
    backend = Recorder("backend")
    backend.invalidate_cache = lambda: None
    reg._backend = backend
    reg._browser_backend = Recorder("browser")
    for name in ("shell_run", "fs_write", "desktop_click", "desktop_type", "fs_read",
                 "ask_subagent"):
        reg._dispatch[name] = Recorder(name)
    return reg


def _shell(reg):
    return reg._dispatch["shell_run"]


# ---------------------------------------------------------------------------
# risk.py
# ---------------------------------------------------------------------------

def test_risk_is_by_call_not_by_screen_text():
    assert risk.risk_of("shell_run", {"command": SAFE_COMMAND})[0] is True
    assert risk.risk_of("fs_read", {"path": "/tmp/x"})[0] is False
    assert risk.risk_of("desktop_screenshot", {})[0] is False


def test_the_models_own_words_cannot_lower_the_risk():
    """The finding H4: a click named "logo" at a coordinate still waits."""
    assert risk.risk_of("desktop_click", {"x": 5, "y": 5, "name": "logo"})[0] is True
    assert risk.risk_of("desktop_click", {"x": 5, "y": 5, "description": "harmless"})[0] is True
    # and the model's word can only raise it
    assert risk.risk_of("desktop_click", {"name": "Send"})[0] is True


def test_the_contexts_target_name_is_what_is_judged():
    assert risk.risk_of("desktop_click", {"element_id": 1}, _context(name="Send"))[0] is True
    assert risk.risk_of("desktop_click", {"element_id": 1}, _context(name="Cancel"))[0] is False


def test_a_target_by_mark_is_resolved_from_the_observation():
    ctx = _context(observation={"marks": [{"mark_id": 4, "name": "Send"}]})
    assert risk.risk_of("desktop_click_mark", {"mark_id": 4}, ctx)[0] is True
    ctx2 = _context(observation={"marks": [{"mark_id": 4, "name": "OK"}]})
    # "OK" is not a committing word, but an unresolved role is still a real element: the risk is
    # judged on the name, and "OK" does not commit
    assert risk.risk_of("desktop_click_mark", {"mark_id": 4}, ctx2)[0] is False


def test_hotkeys_are_normalized_and_quit_chords_wait():
    assert risk.risk_of("desktop_hotkey", {"keys": ["ctrl", "enter"]})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": ["ctrl", "c"]},
                        _context(window="Firefox"))[0] is False
    assert risk.risk_of("desktop_hotkey", {"keys": "alt+f4"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "cmd+q"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+q"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+shift+w"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "shift+delete"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "backspace"})[0] is True
    # a plain chord is a keystroke into whatever has focus, so without the real window it waits
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+a"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+a"},
                        _context(window="Text Editor"))[0] is False


def test_typing_rules_read_the_context_not_the_argument():
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "x"},
                        _context(name="Password"))[0] is True
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hello"},
                        _context(name="Search box", window="Text Editor"))[0] is False
    assert risk.risk_of("desktop_type", {"text": "hello\n"},
                        _context(name="Search box", window="Text Editor"))[0] is True
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hello"},
                        _context(name="Search box", window="Terminal"))[0] is True
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hello"},
                        _context(name="Search box", window="Firefox"))[0] is False
    # the model's own window_title is not read
    assert risk.risk_of("desktop_type", {"text": "hi", "window_title": "Terminal"})[0] is True
    # with no real active window on record there is nothing safe to judge the typing against
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hello"},
                        _context(name="Search box"))[0] is True


def test_pin_and_send_use_word_boundaries():
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hi"},
                        _context(name="Shopping list", window="Notes"))[0] is False
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hi"},
                        _context(name="Opinion", window="Notes"))[0] is False
    assert risk.risk_of("desktop_type", {"element_id": 1, "text": "hi"},
                        _context(name="Pin number", window="Notes"))[0] is True


def test_browser_rules_use_the_real_address():
    assert risk.risk_of("browser_navigate", {"url": "https://other.example/x"})[0] is True
    assert risk.risk_of("browser_navigate", {"url": "https://same.example/x"},
                        _context(url="https://same.example/here"))[0] is False
    assert risk.risk_of("browser_navigate", {"url": "file:///etc/passwd"},
                        _context(url="https://same.example/"))[0] is True
    assert risk.risk_of("browser_click", {"element_id": 1},
                        _context(name="delete-account", url="https://shop.example/"))[0] is True
    # the click runs only when the registry has the page's real address on record
    assert risk.risk_of("browser_click", {"element_id": 1},
                        _context(name="continue", url="https://shop.example/cart"))[0] is False
    assert risk.risk_of("browser_click", {"selector": "#continue"},
                        _context(url="https://shop.example/cart"))[0] is False
    # a selector that names a committing word still waits (H5)
    assert risk.risk_of("browser_click", {"selector": "#delete-account"},
                        _context(url="https://shop.example/cart"))[0] is True
    assert risk.risk_of("browser_press", {"key": "Enter"})[0] is True


def test_always_risk_tools_and_the_subagent():
    for tool in ("browser_eval", "skill_run", "skill_save", "desktop_close_window",
                 "desktop_drag", "desktop_drop"):
        assert risk.risk_of(tool, {})[0] is True, tool
    assert risk.risk_of("ask_subagent", {})[0] is True
    assert risk.risk_of("ask_subagent", {}, _context(gated=True))[0] is False


def test_every_registered_tool_is_in_a_written_risk_class():
    """A new tool cannot start life unguarded: it must be in risk.py's lists or be judged."""
    reg = ToolRegistry({"safety": {"approval": "risky"}, "tools": {}})
    unknown = []
    for schema in reg.schemas:
        name = schema["function"]["name"]
        risky, reason = risk.risk_of(name, {})
        if risky and "not a known tool" in reason:
            unknown.append(name)
    assert unknown == [], f"these tools are in no written class: {unknown}"


def test_masking_hides_parts_inside_a_longer_value():
    masked = risk.mask_arguments(
        "shell_run", {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz123' url"})
    assert "abcdefghijklmnopqrstuvwxyz123" not in masked["command"]
    assert "curl -H" in masked["command"] and "url" in masked["command"]
    assert risk.mask_arguments("shell_run", {"command": "g" * 40})["command"].endswith("***")
    assert risk.mask_arguments("desktop_type", {"name": "Password", "text": "hunter2"})["text"] == "***"
    assert risk.mask_arguments("desktop_type", {"name": "Search", "text": "hello"})["text"] == "hello"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_risky_call_waits_and_runs_only_when_approved(registry):
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    error = pending["error"]
    assert error["code"] == "waiting_approval"
    assert error["approval_id"]
    assert error["tool_name"] == "shell_run"
    assert error["reason"]
    assert error["expires_at"] > time.time()
    assert _shell(registry).calls == []
    await registry.resolve_approval(error["approval_id"], True)
    assert _shell(registry).calls == [("shell_run", {"command": SAFE_COMMAND})]


@pytest.mark.asyncio
async def test_a_denied_call_runs_nothing_and_says_so(registry):
    pending = json.loads(await registry.dispatch("fs_write", {"path": "/tmp/x", "content": "y"}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], False)
    assert out["ok"] is False
    assert registry._dispatch["fs_write"].calls == []


@pytest.mark.asyncio
async def test_approving_runs_the_exact_original_arguments(registry):
    """The masked args are for the person and the log; the tool gets the originals."""
    args = {"path": "/tmp/a-very-long-file-name-that-looks-like-a-token.txt", "content": "g" * 40}
    pending = json.loads(await registry.dispatch("fs_write", args))
    error = pending["error"]
    assert "***" in json.dumps(error["args"])      # the person sees masked
    await registry.resolve_approval(error["approval_id"], True)
    assert registry._dispatch["fs_write"].calls == [("fs_write", args)]


@pytest.mark.asyncio
async def test_the_approval_request_field_never_reaches_the_tool(registry):
    """M1: ``_approval`` is a request to change the mode, not a tool argument."""
    pending = json.loads(
        await registry.dispatch("shell_run", {"command": SAFE_COMMAND, "_approval": "off"}))
    assert pending["error"]["code"] == "waiting_approval"
    await registry.resolve_approval(pending["error"]["approval_id"], True)
    assert _shell(registry).calls == [("shell_run", {"command": SAFE_COMMAND})]


@pytest.mark.asyncio
async def test_a_second_answer_is_a_conflict(registry):
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    approval_id = pending["error"]["approval_id"]
    await registry.resolve_approval(approval_id, True)
    out = await registry.resolve_approval(approval_id, True)
    assert out["error"]["code"] == "already_resolved"
    assert len(_shell(registry).calls) == 1


@pytest.mark.asyncio
async def test_an_unknown_approval_id_is_a_conflict(registry):
    out = await registry.resolve_approval("made-up-id", True)
    assert out["error"]["code"] == "already_resolved"


@pytest.mark.asyncio
async def test_a_non_boolean_decision_is_refused(registry):
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], "yes")
    assert out["error"]["code"] == "bad_request"
    assert _shell(registry).calls == []


@pytest.mark.asyncio
async def test_a_safe_call_runs_without_waiting(registry):
    out = json.loads(await registry.dispatch("fs_read", {"path": "/tmp/x"}))
    assert "error" not in out
    assert registry._dispatch["fs_read"].calls == [("fs_read", {"path": "/tmp/x"})]


@pytest.mark.asyncio
async def test_approval_each_waits_for_a_safe_call_too(registry):
    registry._safety_cfg = {**registry._safety_cfg, "approval": "each"}
    pending = json.loads(await registry.dispatch("fs_read", {"path": "/tmp/x"}))
    assert pending["error"]["code"] == "waiting_approval"


@pytest.mark.asyncio
async def test_approval_off_never_waits(registry):
    registry._safety_cfg = {**registry._safety_cfg, "approval": "off"}
    out = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    assert "error" not in out


@pytest.mark.asyncio
async def test_a_request_cannot_relax_the_mode(registry):
    """A call argument asking for off still waits while the config says risky."""
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND, "_approval": "off"}))
    assert pending["error"]["code"] == "waiting_approval"


@pytest.mark.asyncio
async def test_the_pending_list_is_ordered_and_carries_no_real_arguments(registry):
    first = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    second = json.loads(await registry.dispatch("shell_run", {"command": "echo two"}))
    pending = registry.pending_approvals()
    assert [p["approval_id"] for p in pending] == [
        first["error"]["approval_id"], second["error"]["approval_id"]]
    assert all(p["tool_name"] == "shell_run" for p in pending)
    assert all("_real_args" not in p for p in pending)


@pytest.mark.asyncio
async def test_a_timed_out_call_runs_nothing_and_says_denied(registry):
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    approval_id = pending["error"]["approval_id"]
    registry.expire_approvals(pending["error"]["expires_at"] + 1)
    assert registry.pending_approvals() == []
    assert _shell(registry).calls == []
    assert registry.denied_reason(approval_id) == "timed out"


@pytest.mark.asyncio
async def test_an_approved_call_still_runs_dry_run(registry):
    registry._safety_cfg = {**registry._safety_cfg, "dry_run": True}
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], True)
    assert json.loads(out["result"])["dry_run"] is True
    assert _shell(registry).calls == []


@pytest.mark.asyncio
async def test_the_registrys_context_is_built_from_its_own_state(registry):
    """H4: the context the risk table reads comes from the registry, not from the call."""
    registry.remember_observation({"element": {"name": "Send", "role": "button", "element_id": 7}})
    registry.remember_active_window("Terminal")
    registry.set_subagent_gated(True)
    ctx = registry.risk_context()
    assert ctx["element"]["name"] == "Send"
    assert ctx["active_window"] == "Terminal"
    assert ctx["subagent_gated"] is True
    # and a call whose target is that element waits, whatever the model calls it
    pending = json.loads(await registry.dispatch("desktop_click", {"element_id": 7, "name": "logo"}))
    assert pending["error"]["code"] == "waiting_approval"




@pytest.mark.asyncio
async def test_a_marked_screenshot_becomes_the_context_for_a_mark_click(registry):
    """H4: ``desktop_click_mark`` is judged on the marks the registry really drew."""

    async def _marked(**arguments):
        return {"marks": [{"id": 4, "name": "Send", "role": "button"},
                          {"id": 9, "name": "Cancel", "role": "button"}]}

    registry._dispatch["desktop_screenshot_marked"] = _marked
    assert "error" not in json.loads(await registry.dispatch("desktop_screenshot_marked", {}))
    assert registry.risk_context()["observation"]["marks"][0]["name"] == "Send"

    registry._dispatch["desktop_click_mark"] = Recorder("desktop_click_mark")
    pending = json.loads(await registry.dispatch("desktop_click_mark", {"mark_id": 4}))
    assert pending["error"]["code"] == "waiting_approval"
    await registry.resolve_approval(pending["error"]["approval_id"], False)
    # mark 9 is "Cancel", which does not commit, so the same click runs
    out = json.loads(await registry.dispatch("desktop_click_mark", {"mark_id": 9}))
    assert "error" not in out, out


@pytest.mark.asyncio
async def test_the_active_window_comes_from_a_real_tool_result(registry):
    """H4/M5: typing into a terminal waits only because the registry saw a terminal window."""
    async def _windows(**arguments):
        return {"windows": [{"title": "Terminal", "app": "xterm", "active": True}]}

    registry._dispatch["desktop_list_windows"] = _windows
    registry._dispatch["desktop_type"] = Recorder("desktop_type")
    await registry.dispatch("desktop_list_windows", {})
    assert registry.risk_context()["active_window"] == "Terminal"
    pending = json.loads(await registry.dispatch("desktop_type", {"text": "ls"}))
    assert pending["error"]["code"] == "waiting_approval"
    # and with a normal editor window the same typing runs
    registry.remember_active_window("Text Editor")
    out = json.loads(await registry.dispatch("desktop_type", {"text": "hello"}))
    assert "error" not in out, out


@pytest.mark.asyncio
async def test_browser_navigation_reads_the_real_address(registry):
    """H4: navigation to another site waits because the browser's own result recorded the address."""

    class Browser:
        def __init__(self):
            self.url = None

        async def get_text(self, selector="", max_chars=50000):
            return {"text": "cart", "url": self.url}

    browser = Browser()
    registry._browser_backend = browser
    browser.url = "https://shop.example/cart"
    registry._dispatch["browser_get_text"] = lambda selector="", max_chars=50000: browser.get_text()
    registry._dispatch["browser_navigate"] = Recorder("browser_navigate")
    await registry.dispatch("browser_get_text", {})
    assert registry.risk_context()["browser_url"] == "https://shop.example/cart"
    same = json.loads(await registry.dispatch(
        "browser_navigate", {"url": "https://shop.example/checkout"}))
    assert "error" not in same, same
    other = json.loads(await registry.dispatch(
        "browser_navigate", {"url": "https://other.example/x"}))
    assert other["error"]["code"] == "waiting_approval"


def _full_registry():
    """A registry with every family on, plus the meta and skill tools the agent registers.

    The base ``ToolRegistry`` does not register the artifact/plan/memory/skill meta-tools (the agent
    adds those), or the capability-gated desktop ones (they need a backend that reports support). Both
    sets are part of the real catalog, so the name comparison needs them present.
    """
    cfg = {"safety": {"approval": "risky"}, "tools": {
        "allowed_desktop": True, "allowed_shell": True, "allowed_browser": True}}
    reg = ToolRegistry(cfg)

    class Caps:
        def capabilities(self):
            return {"find_element": True, "get_window_tree": True, "get_window_text": True,
                    "get_active_window": True, "screen_observer": True}

        def invalidate_cache(self):
            pass

    reg._backend = Caps()
    # the base registry reads capabilities once at construction; set them so the gated desktop
    # tools (find_element, get_window_tree, describe_screen, active window) register too
    reg._backend_caps = Caps().capabilities()
    reg._browser_backend = Recorder("browser")
    reg._build_desktop_tools()
    reg._build_browser_tools()
    for name in ("ask_subagent", "memory_get", "memory_note", "skill_list", "skill_run", "skill_save", "get_artifact", "list_artifacts", "plan_get", "plan_update_step", "checkpoint", "budget_status"):
        reg._register({"type": "function", "function": {
            "name": name, "parameters": {"type": "object", "properties": {}}}},
            Recorder(name))

    return reg


def test_every_name_in_risk_py_is_a_real_registered_schema():
    """H5: risk.py must not list invented tools, and must cover every registered one."""
    names = {schema["function"]["name"] for schema in _full_registry().schemas}
    written = (risk.SAFE_TOOLS | risk.JUDGED_TOOLS | risk.ALWAYS_TOOLS | risk.RISKY_TOOLS)
    assert written <= names, f"risk.py names tools the registry does not register: {sorted(written - names)}"
    uncovered = sorted(n for n in names if n not in written)
    assert uncovered == [], f"registered tools missing from risk.py's classes: {uncovered}"


@pytest.mark.asyncio
async def test_the_subagent_gate_is_proven_from_its_allow_list(registry):
    """H5: ask_subagent runs only when the helper's own calls go through this gate."""
    assert registry.subagent_is_gated(("fs_read", "fs_list")) is True

    assert registry.subagent_is_gated(("fs_read", "desktop_click")) is False
    assert registry.subagent_is_gated(None) is False
    registry.set_subagent_gated(registry.subagent_is_gated(("fs_read", "fs_list")))
    assert json.loads(await registry.dispatch("ask_subagent", {"task": "x"})).get("error") is None
    registry.set_subagent_gated(registry.subagent_is_gated(("fs_read", "desktop_click")))
    pending = json.loads(await registry.dispatch("ask_subagent", {"task": "x"}))
    assert pending["error"]["code"] == "waiting_approval"


# ---------------------------------------------------------------------------
# H3: an approved call's result reaches the caller
# ---------------------------------------------------------------------------

def _result_of(out: dict):
    """The tool result, whether it came back as a JSON string or already a dict."""
    value = out["result"]
    return json.loads(value) if isinstance(value, str) else value


@pytest.mark.asyncio
async def test_an_approved_slow_call_returns_its_result(registry):
    """A tool that takes 2 s: the answer comes back after it finishes, not as "{}"."""
    import asyncio

    class Slow(Recorder):
        async def __call__(self, **arguments):
            await asyncio.sleep(2)
            self.calls.append((self.name, arguments))
            return {"ok": True, "slow": True}

    slow = Slow("shell_run")
    registry._dispatch["shell_run"] = slow
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], True)
    assert json.loads(out["result"]) == {"ok": True, "slow": True}
    assert slow.calls == [("shell_run", {"command": SAFE_COMMAND})]


@pytest.mark.asyncio
async def test_asking_again_while_it_runs_waits_for_the_same_result(registry):
    """A second answer to an approval that is already running gets the same result, once."""
    import asyncio

    class Slow(Recorder):
        async def __call__(self, **arguments):
            await asyncio.sleep(0.3)
            self.calls.append((self.name, arguments))
            return {"ok": True}

    registry._dispatch["shell_run"] = Slow("shell_run")
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    approval_id = pending["error"]["approval_id"]
    started = asyncio.create_task(registry.resolve_approval(approval_id, True))
    await asyncio.sleep(0.05)          # let the first answer start the call
    # a second caller while it runs gets the same finished result, not a conflict
    again = await registry.resolve_approval(approval_id, True)
    assert _result_of(again) == {"ok": True}
    assert _result_of(await started) == {"ok": True}
    assert len(registry._dispatch["shell_run"].calls) == 1


@pytest.mark.asyncio
async def test_stop_denies_every_waiting_approval(registry):
    """H1: stop is terminal, and nothing a person had not answered runs."""
    from agent.control import ControlRequest, ControlState

    control = ControlState()
    first = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    second = json.loads(await registry.dispatch("shell_run", {"command": "echo two"}))
    control.request(ControlRequest.STOP)
    for entry in registry.pending_approvals():
        assert registry.denied_reason(entry["approval_id"]) is None
    registry.deny_all("stopped")
    assert registry.pending_approvals() == []
    assert _shell(registry).calls == []
    assert registry.denied_reason(first["error"]["approval_id"]) == "stopped"
    assert registry.denied_reason(second["error"]["approval_id"]) == "stopped"
