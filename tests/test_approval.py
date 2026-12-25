"""
test_approval.py — the tool-call approval gate.

A risky call does not run: it waits, the result says so, and a person can allow it, deny it, or set it
to run one step or every time. The tests drive the registry's dispatch through a stub backend, so no
real click or command happens, and the callers (the loop, the controller) get a plain dict.

RED first: this file was written against risk.py, the registry's pending queue, and the four API
endpoints, none of which existed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import risk  # noqa: E402
from tools.registry import ToolRegistry  # noqa: E402


class StubBackend:
    """A backend that records every call: no real tool runs in these tests."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def capabilities(self):
        return {"desktop_control": True, "browser": False, "os": "test"}

    def configure_cache(self, ttl):
        pass

    def invalidate_cache(self):
        pass

    async def execute(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        return {"ok": True, "tool": tool_name}


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    """A registry with the risky tools wired to a recording stub."""
    cfg = {
        "safety": {"approval": "risky", "dry_run": False},
        "tools": {"allowed_desktop": True},
    }
    reg = ToolRegistry(cfg)
    stub = StubBackend()
    reg._backend = stub
    reg._dispatch["shell_run"] = lambda command="": stub.execute("shell_run", {"command": command})
    reg._dispatch["fs_write"] = lambda path="", content="": stub.execute("fs_write", {"path": path})
    reg._dispatch["desktop_click"] = (
        lambda name="", x=0, y=0: stub.execute("desktop_click", {"name": name})
    )
    reg._dispatch["desktop_type"] = lambda text="", name="": stub.execute("desktop_type", {"text": text})
    reg._dispatch["fs_read"] = lambda path="": stub.execute("fs_read", {"path": path})
    yield reg


# ---------------------------------------------------------------------------
# risk.py
# ---------------------------------------------------------------------------

def test_risk_is_by_call_not_by_screen_text():
    assert risk.risk_of("shell_run", {"command": "ls -la"})[0] is True
    assert risk.risk_of("shell_run", {"command": "echo hello"})[0] is True
    assert risk.risk_of("fs_read", {"path": "/tmp/x"})[0] is False
    assert risk.risk_of("desktop_screenshot", {})[0] is False


def test_risk_by_target_and_key():
    assert risk.risk_of("desktop_click", {"name": "Send"})[0] is True
    assert risk.risk_of("desktop_click", {"name": "Cancel"})[0] is False
    assert risk.risk_of("desktop_click", {"x": 100, "y": 200})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+enter"})[0] is True
    assert risk.risk_of("desktop_hotkey", {"keys": "ctrl+c"})[0] is False
    assert risk.risk_of("desktop_type", {"element_name": "Password"})[0] is True
    assert risk.risk_of("desktop_type", {"element_name": "Search box"})[0] is False


def test_risk_masks_secrets_and_keeps_a_reason():
    # a long single token is a key or a token, so it is masked
    assert risk.mask_arguments("shell_run", {"command": "a" * 40})["command"].endswith("***")
    assert risk.mask_arguments("desktop_type", {"text": "gAAAAAB" + "x" * 30})["text"].endswith("***")
    # and a plain value is left alone, so the person can see what runs
    assert risk.mask_arguments("shell_run", {"command": "ls -la"})["command"] == "ls -la"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_risky_call_waits_and_runs_only_when_allowed(registry):
    pending = await registry.dispatch("shell_run", {"command": "rm -rf /"})
    body = json.loads(pending)
    assert body["error"]["code"] == "ApprovalRequired"
    assert registry.backend.calls == []
    call_id = body["error"]["call_id"]
    await registry.resolve_approval(call_id, "allow_once")
    assert registry.backend.calls == [("shell_run", {"command": "rm -rf /"})]


@pytest.mark.asyncio
async def test_a_denied_call_runs_nothing_and_says_so(registry):
    pending = json.loads(await registry.dispatch("fs_write", {"path": "/tmp/x", "content": "y"}))
    await registry.resolve_approval(pending["error"]["call_id"], "deny")
    assert registry.backend.calls == []


@pytest.mark.asyncio
async def test_allow_once_only_allows_that_one_call(registry):
    first = json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    json.loads(await registry.dispatch("shell_run", {"command": "two"}))
    await registry.resolve_approval(first["error"]["call_id"], "allow_once")
    assert registry.backend.calls == [("shell_run", {"command": "one"})]
    assert json.loads(await registry.dispatch("shell_run", {"command": "three"}))["error"]["code"] == "ApprovalRequired"


@pytest.mark.asyncio
async def test_allow_all_runs_the_rest(registry):
    first = json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    await registry.resolve_approval(first["error"]["call_id"], "allow_all")
    await registry.dispatch("shell_run", {"command": "two"})
    await registry.dispatch("fs_write", {"path": "/tmp/x"})
    # the allowed call plus the two after it
    assert len(registry.backend.calls) == 3


@pytest.mark.asyncio
async def test_allow_all_is_only_offered_with_the_config_on(registry):
    registry._safety_cfg = {**registry._safety_cfg, "approval_allow_all": False}
    pending = json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    assert "allow_all" not in pending["error"]["options"]


@pytest.mark.asyncio
async def test_a_safe_call_runs_without_waiting(registry):
    out = json.loads(await registry.dispatch("fs_read", {"path": "/tmp/x"}))
    assert "error" not in out
    assert registry.backend.calls == [("fs_read", {"path": "/tmp/x"})]


@pytest.mark.asyncio
async def test_approval_each_waits_for_a_safe_call_too(registry):
    registry._safety_cfg = {**registry._safety_cfg, "approval": "each"}
    pending = json.loads(await registry.dispatch("fs_read", {"path": "/tmp/x"}))
    assert pending["error"]["code"] == "ApprovalRequired"


@pytest.mark.asyncio
async def test_approval_off_never_waits(registry):
    registry._safety_cfg = {**registry._safety_cfg, "approval": "off"}
    out = json.loads(await registry.dispatch("shell_run", {"command": "rm -rf /"}))
    assert "error" not in out


@pytest.mark.asyncio
async def test_the_queue_is_one_per_call_and_the_pending_list_is_ordered(registry):
    first = json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    second = json.loads(await registry.dispatch("shell_run", {"command": "two"}))
    pending = registry.pending_approvals()
    assert [p["call_id"] for p in pending] == [
        first["error"]["call_id"], second["error"]["call_id"]]
    assert {p["tool"] for p in pending} == {"shell_run"}

    await registry.resolve_approval(first["error"]["call_id"], "deny")
    assert len(registry.pending_approvals()) == 1


@pytest.mark.asyncio
async def test_a_timed_out_call_runs_nothing_and_is_gone(registry):
    json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    registry.expire_approvals(0)
    assert registry.pending_approvals() == []
    assert registry.backend.calls == []


@pytest.mark.asyncio
async def test_allow_all_expires_by_ttl(registry):
    first = json.loads(await registry.dispatch("shell_run", {"command": "one"}))
    await registry.resolve_approval(first["error"]["call_id"], "allow_all")
    assert registry.approval_all_active()
    registry.expire_approvals(0)
    assert not registry.approval_all_active()
    assert json.loads(await registry.dispatch("shell_run", {"command": "two"}))["error"]["code"] == "ApprovalRequired"
