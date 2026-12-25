"""
test_approval.py — the tool-call approval gate.

A risky call does not run: it waits, the answer is a person's decision, and the call runs exactly once
with its exact arguments. The tests drive the registry through recorders, never a real tool: no test
here sends a command that could reach a shell, and no test relies on a dangerous string to look risky
(the recorder is wired to the tool name, so the text is just "echo approval-test").

RED first: this file was written against risk.py, the registry's pending queue, and the API
endpoints, none of which existed.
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
    reg._dispatch["shell_run"] = Recorder("shell_run")
    reg._dispatch["fs_write"] = Recorder("fs_write")
    reg._dispatch["desktop_click"] = Recorder("desktop_click")
    reg._dispatch["desktop_type"] = Recorder("desktop_type")
    reg._dispatch["fs_read"] = Recorder("fs_read")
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


def test_risk_by_target_and_key():
    assert risk.risk_of("desktop_click", {"name": "Send"})[0] is True
    assert risk.risk_of("desktop_click", {"name": "Cancel"})[0] is False
    assert risk.risk_of("desktop_click", {"x": 100, "y": 200})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": ["ctrl", "enter"]})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": ["ctrl", "c"]})[0] is False
    assert risk.risk_of("desktop_hotkey", {"keys": "alt+f4"})[0] is True
    assert risk.risk_of("desktop_type", {"element_name": "Password", "text": "hunter2"})[0] is True
    assert risk.risk_of("desktop_type", {"element_name": "Search box", "text": "hello"})[0] is False


def test_risk_masks_a_token_and_a_password_field():
    assert risk.mask_arguments("shell_run", {"command": "g" * 40})["command"].endswith("***")
    masked = risk.mask_arguments("desktop_type", {"name": "Password", "text": "hunter2"})
    assert masked["text"] == "***"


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
    # the private real-arguments field never reaches the list
    assert all("_real_args" not in p for p in pending)


@pytest.mark.asyncio
async def test_a_timed_out_call_runs_nothing_and_says_denied(registry):
    """10 minutes with no answer is a denial, and the model is told."""
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    approval_id = pending["error"]["approval_id"]
    registry.expire_approvals(pending["error"]["expires_at"] + 1)
    assert registry.pending_approvals() == []
    assert _shell(registry).calls == []
    assert registry.denied_reason(approval_id) == "timed out"


# ---------------------------------------------------------------------------
# Every registered tool is in a written class
# ---------------------------------------------------------------------------

def test_every_registered_tool_is_in_a_written_risk_class():
    """A new tool cannot start life unguarded: it must be in risk.py's lists or be judged.

    The walk uses the real registry's schemas, so a tool added without a risk decision fails here.
    """
    registry = ToolRegistry({"safety": {"approval": "risky"}, "tools": {}})
    unknown = []
    for schema in registry.schemas:
        name = schema["function"]["name"]
        risky, reason = risk.risk_of(name, {})
        if risky and "not a known tool" in reason:
            unknown.append(name)
    assert unknown == [], f"these tools are in no written class: {unknown}"


def test_the_registry_schemas_include_the_real_hotkey_and_click_shapes():
    """The risk table is checked against the schemas the model is actually offered."""
    registry = ToolRegistry({"safety": {"approval": "risky"}, "tools": {}})
    names = {schema["function"]["name"] for schema in registry.schemas}
    assert "desktop_hotkey" in names
    assert "desktop_click" in names
    assert "desktop_type" in names
    assert "fs_write" in names
    assert "shell_run" in names


@pytest.mark.asyncio
async def test_an_approved_call_still_runs_dry_run(registry):
    """Approval skips the queue and nothing else: dry-run still short-circuits."""
    registry._safety_cfg = {**registry._safety_cfg, "dry_run": True}
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], True)
    assert json.loads(out["result"])["dry_run"] is True
    assert _shell(registry).calls == []


@pytest.mark.asyncio
async def test_an_approved_call_is_scope_checked_again(registry):
    """A call allowed outside safety.allowed_apps is still refused after approval."""
    registry._safety_cfg = {**registry._safety_cfg, "allowed_apps": ["not-this-app"]}
    registry._backend_caps = {"get_active_window": True}
    backend = Recorder("backend")
    backend.invalidate_cache = lambda: None

    async def _window():
        return {"found": True, "window": {"title": "some title", "app": "some-app"}}

    backend.get_active_window = _window
    registry._backend = backend
    pending = json.loads(await registry.dispatch("desktop_click", {"name": "Send"}))
    out = await registry.resolve_approval(pending["error"]["approval_id"], True)
    assert "Action scope" in out["result"] or "scope" in out["result"].lower()


@pytest.mark.asyncio
async def test_a_timed_out_call_tells_the_model_it_was_denied(registry):
    """The denial reaches the caller as a result, so the model is told rather than left waiting."""
    pending = json.loads(await registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    approval_id = pending["error"]["approval_id"]
    registry.expire_approvals(pending["error"]["expires_at"] + 1)
    assert registry.denied_reason(approval_id) == "timed out"


def test_masking_reaches_nested_values():
    masked = risk.mask_arguments("desktop_type", {
        "target": {"name": "Password", "fields": [{"value": "hunter2"}]},
    })
    assert masked["target"]["fields"][0]["value"] == "***"


def test_masking_hides_a_token_in_a_nested_list():
    masked = risk.mask_arguments("browser_type", {"fields": [{"value": "g" * 40}]})
    assert masked["fields"][0]["value"].endswith("***")
