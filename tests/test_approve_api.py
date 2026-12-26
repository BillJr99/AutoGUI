"""
test_approve_api.py — POST /api/task/{id}/approve, the contract's body.

Exactly ``{"approval_id": ..., "approved": bool}``. A missing field or a non-bool ``approved`` is
422, an unknown or already answered id is 409, and nothing defaults to a decision. The queued calls
come from a recorder-wired registry, so no real tool runs and no command text is dangerous.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")
_KEY = Path(__file__).resolve().parent / ".test-service-key"
_KEY.write_text("made-up-test-key-0123456789abcdef0123456789abcdef\n", encoding="ascii")
os.environ["GUI_SERVICE_KEY_FILE"] = str(_KEY)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
from tools.registry import ToolRegistry  # noqa: E402

KEY_HEADER = {"X-Service-Key": "made-up-test-key-0123456789abcdef0123456789abcdef",
              "Host": "localhost"}
SAFE_COMMAND = "echo approval-test"


class Recorder:
    """A tool body that records its arguments. Nothing runs."""

    def __init__(self, name):
        self.name = name
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, **arguments):
        self.calls.append((self.name, arguments))
        return {"ok": True}


@pytest.fixture()
def client():
    api._SERVER_KEY = None
    api.TASKS.clear()
    api._TASK_HANDLES.clear()
    return TestClient(api.app, raise_server_exceptions=True, headers=KEY_HEADER)


def _task_with_registry(client):
    """A task entry whose agent carries the registry we control.

    The store keeps the agent under "agent" once the loop starts; the test creates that entry
    directly so the endpoint has a registry to resolve against, rather than racing the loop.
    """
    recorder = Recorder("shell_run")
    registry = ToolRegistry({"safety": {"approval": "risky", "dry_run": False}, "tools": {}})
    registry._dispatch["shell_run"] = recorder

    class Agent:
        _registry = registry

    body = client.post("/api/task", json={"task": "approval test"}, headers=KEY_HEADER).json()
    task_id = body["task_id"]
    api.TASKS[task_id]["agent"] = Agent()
    return task_id, registry, recorder


def test_a_nonexistent_task_is_404(client):
    r = client.post("/api/task/no-such-id/approve",
                    json={"approval_id": "x", "approved": True}, headers=KEY_HEADER)
    assert r.status_code == 404


def test_a_missing_field_is_422(client):
    task_id, _, _ = _task_with_registry(client)
    assert client.post(f"/api/task/{task_id}/approve", json={"approval_id": "x"},
                       headers=KEY_HEADER).json()["error"]["code"] == "validation_error"
    assert client.post(f"/api/task/{task_id}/approve", json={"approved": True},
                       headers=KEY_HEADER).json()["error"]["code"] == "validation_error"


def test_a_non_boolean_approved_is_422(client):
    task_id, _, _ = _task_with_registry(client)
    body = client.post(f"/api/task/{task_id}/approve",
                       json={"approval_id": "x", "approved": "yes"}, headers=KEY_HEADER).json()
    assert body["error"]["code"] == "validation_error"


def test_an_unknown_approval_id_is_409(client):
    task_id, _, _ = _task_with_registry(client)
    r = client.post(f"/api/task/{task_id}/approve",
                    json={"approval_id": "nope", "approved": True}, headers=KEY_HEADER)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_resolved"


def test_deny_runs_nothing_and_a_second_answer_is_a_conflict(client):
    task_id, registry, recorder = _task_with_registry(client)
    pending = json.loads(asyncio.run(registry.dispatch("shell_run", {"command": SAFE_COMMAND})))
    approval_id = pending["error"]["approval_id"]

    r = client.post(f"/api/task/{task_id}/approve",
                    json={"approval_id": approval_id, "approved": False}, headers=KEY_HEADER)
    assert r.json()["ok"] is False
    assert recorder.calls == []
    assert registry.pending_approvals() == []

    r2 = client.post(f"/api/task/{task_id}/approve",
                     json={"approval_id": approval_id, "approved": True}, headers=KEY_HEADER)
    assert r2.status_code == 409
    assert recorder.calls == []


def test_approve_runs_the_call_once_with_its_exact_arguments(client):
    task_id, registry, recorder = _task_with_registry(client)
    args = {"command": SAFE_COMMAND}
    pending = json.loads(asyncio.run(registry.dispatch("shell_run", args)))
    approval_id = pending["error"]["approval_id"]

    r = client.post(f"/api/task/{task_id}/approve",
                    json={"approval_id": approval_id, "approved": True}, headers=KEY_HEADER)
    assert r.json()["ok"] is True
    assert recorder.calls == [("shell_run", args)]


def test_the_pending_list_carries_masked_arguments_only(client):
    task_id, registry, recorder = _task_with_registry(client)
    asyncio.run(registry.dispatch("shell_run", {"command": "g" * 40}))
    listed = client.get("/api/approvals", headers=KEY_HEADER).json()["approvals"]
    assert listed, "the waiting call is listed"
    assert "***" in listed[0]["args"]["command"]
    assert all("_real_args" not in entry for entry in listed)
