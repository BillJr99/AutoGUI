"""
test_api.py — pytest tests for the FastAPI REST API in api.py.

All tests run with AUTOGUI_DRY_RUN=true (set in pytest env or CI) so the
DryRunAgent is used instead of the real agent, meaning no display,
OpenWebUI instance, or real desktop is required.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

# Force dry-run mode before api.py is imported (it reads env at module load).
# Use unconditional assignment so an existing env value cannot silently
# override the test fixtures and cause tests to hit the real Agent or config.
os.environ["AUTOGUI_DRY_RUN"] = "true"
# Every route takes the GUI service key. The tests use one made-up key in a tmp
# file, never a real one: the header is a fixture, and the key is never read back.
_KEY_FILE = Path(__file__).resolve().parent / ".test-service-key"
_KEY_FILE.write_text("made-up-test-key-0123456789abcdef0123456789abcdef\n", encoding="ascii")
os.environ["GUI_SERVICE_KEY_FILE"] = str(_KEY_FILE)
# Use a clearly-nonexistent filename so api.py takes the env-var-defaults path
# cleanly without Path("") accidentally resolving to the current directory.
os.environ["AUTOGUI_CONFIG"] = "__no_config__.json"

from fastapi.testclient import TestClient  # noqa: E402 — must come after env setup

from api import _TASK_HANDLES, TASKS, app  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fresh_client() -> TestClient:
    """Return a TestClient with a clean TASKS store.

    Cancels any outstanding background asyncio tasks before clearing so that
    lingering coroutines don't crash with KeyError when they next access TASKS.
    """
    for task_id, async_task in list(_TASK_HANDLES.items()):
        if not async_task.done():
            async_task.cancel()
    _TASK_HANDLES.clear()
    for task in list(TASKS.values()):
        asyncio_task = task.get("_asyncio_task")
        if asyncio_task and not asyncio_task.done():
            asyncio_task.cancel()
    TASKS.clear()
    return TestClient(app, raise_server_exceptions=True)


TEST_KEY = "made-up-test-key-0123456789abcdef0123456789abcdef"
KEY_HEADER = {"X-Service-Key": TEST_KEY}


def _wait_for_status(client: TestClient, task_id: str, target_statuses: set[str], timeout: float = 5.0) -> dict:
    """
    Poll GET /api/task/{task_id} until status is one of *target_statuses*.
    Returns the final response JSON.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/api/task/{task_id}", headers=KEY_HEADER)
        assert r.status_code == 200
        data = r.json()
        if data["status"] in target_statuses:
            return data
        time.sleep(0.05)
    pytest.fail(f"Task {task_id!r} did not reach {target_statuses} within {timeout}s; last status={data['status']}")


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestHealthz:
    def test_returns_200(self):
        client = _fresh_client()
        r = client.get("/api/healthz", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_ok_true(self):
        client = _fresh_client()
        data = client.get("/api/healthz", headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_has_version(self):
        client = _fresh_client()
        data = client.get("/api/healthz", headers=KEY_HEADER).json()
        assert "version" in data
        assert isinstance(data["version"], str)

    def test_has_uptime(self):
        client = _fresh_client()
        data = client.get("/api/healthz", headers=KEY_HEADER).json()
        assert "uptime_s" in data
        assert data["uptime_s"] >= 0


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------

class TestCapabilities:
    def test_returns_200(self):
        client = _fresh_client()
        r = client.get("/api/capabilities", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_ok_true(self):
        client = _fresh_client()
        data = client.get("/api/capabilities", headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_has_dry_run_flag(self):
        client = _fresh_client()
        data = client.get("/api/capabilities", headers=KEY_HEADER).json()
        assert "dry_run" in data
        # We set AUTOGUI_DRY_RUN=true at module load
        assert data["dry_run"] is True

    def test_has_surfaces(self):
        client = _fresh_client()
        data = client.get("/api/capabilities", headers=KEY_HEADER).json()
        assert "surfaces" in data
        surfaces = data["surfaces"]
        assert isinstance(surfaces, dict)
        for key in ("desktop", "shell", "browser"):
            assert key in surfaces, f"missing surfaces.{key}"
            assert isinstance(surfaces[key], bool)


# ---------------------------------------------------------------------------
# Tools list
# ---------------------------------------------------------------------------

class TestTools:
    def test_returns_200(self):
        client = _fresh_client()
        r = client.get("/api/tools", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_ok_true(self):
        client = _fresh_client()
        data = client.get("/api/tools", headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_has_tools_list(self):
        client = _fresh_client()
        data = client.get("/api/tools", headers=KEY_HEADER).json()
        assert "tools" in data
        assert isinstance(data["tools"], list)

    def test_dry_run_returns_empty_list(self):
        """In dry-run mode no real ToolRegistry is built — list must be empty."""
        client = _fresh_client()
        data = client.get("/api/tools", headers=KEY_HEADER).json()
        # api.py returns [] in DRY_RUN mode
        assert data["tools"] == []


# ---------------------------------------------------------------------------
# POST /api/task — task creation
# ---------------------------------------------------------------------------

class TestCreateTask:
    def test_returns_202(self):
        client = _fresh_client()
        r = client.post("/api/task", json={"task": "do something"}, headers=KEY_HEADER)
        assert r.status_code == 202

    def test_ok_true(self):
        client = _fresh_client()
        data = client.post("/api/task", json={"task": "do something"}, headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_returns_task_id(self):
        client = _fresh_client()
        data = client.post("/api/task", json={"task": "do something"}, headers=KEY_HEADER).json()
        assert "task_id" in data
        assert isinstance(data["task_id"], str)
        assert len(data["task_id"]) > 0

    def test_each_task_gets_unique_id(self):
        client = _fresh_client()
        id1 = client.post("/api/task", json={"task": "task one"}, headers=KEY_HEADER).json()["task_id"]
        id2 = client.post("/api/task", json={"task": "task two"}, headers=KEY_HEADER).json()["task_id"]
        assert id1 != id2

    def test_empty_task_returns_error(self):
        client = _fresh_client()
        r = client.post("/api/task", json={"task": ""}, headers=KEY_HEADER)
        data = r.json()
        assert data["ok"] is False
        assert "error" in data

    def test_whitespace_only_task_returns_error(self):
        client = _fresh_client()
        r = client.post("/api/task", json={"task": "   "}, headers=KEY_HEADER)
        data = r.json()
        assert data["ok"] is False

    def test_dry_run_flag_in_request(self):
        """Explicit dry_run=true in the request body should also succeed."""
        client = _fresh_client()
        r = client.post("/api/task", json={"task": "do something", "dry_run": True}, headers=KEY_HEADER)
        assert r.status_code == 202
        assert r.json()["ok"] is True

    def test_task_appears_in_store(self):
        """After creation, GET /api/task/{id} must return the task."""
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "store test"}, headers=KEY_HEADER).json()["task_id"]
        r = client.get(f"/api/task/{task_id}", headers=KEY_HEADER)
        assert r.status_code == 200
        data = r.json()
        assert data["task_id"] == task_id
        assert data["task"] == "store test"


# ---------------------------------------------------------------------------
# GET /api/task/{task_id} — task status
# ---------------------------------------------------------------------------

class TestGetTask:
    def test_returns_200_for_existing_task(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "status test"}, headers=KEY_HEADER).json()["task_id"]
        r = client.get(f"/api/task/{task_id}", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_returns_404_for_unknown_task(self):
        client = _fresh_client()
        r = client.get("/api/task/nonexistent-task-id", headers=KEY_HEADER)
        assert r.status_code == 404

    def test_404_has_error_envelope(self):
        """404 errors must use the top-level {ok, error} envelope (via HTTPException handler)."""
        client = _fresh_client()
        data = client.get("/api/task/no-such-id", headers=KEY_HEADER).json()
        assert data["ok"] is False
        assert "error" in data
        assert "code" in data["error"]
        assert "message" in data["error"]

    def test_task_has_expected_fields(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "field check"}, headers=KEY_HEADER).json()["task_id"]
        data = client.get(f"/api/task/{task_id}", headers=KEY_HEADER).json()
        for field in ("task_id", "task", "status", "steps", "started_at", "finished_at"):
            assert field in data, f"missing field: {field}"

    def test_task_status_is_valid(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "valid status"}, headers=KEY_HEADER).json()["task_id"]
        data = client.get(f"/api/task/{task_id}", headers=KEY_HEADER).json()
        valid_statuses = {"pending", "running", "done", "error", "cancelled"}
        assert data["status"] in valid_statuses

    def test_task_completes_in_dry_run(self):
        """DryRunAgent finishes quickly; wait for done/error status.

        Uses a context-manager TestClient so Starlette's anyio event loop
        stays alive for the duration of the test, preventing the background
        asyncio task from being spuriously cancelled when the client is GC'd.
        """
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "complete me"}, headers=KEY_HEADER).json()["task_id"]
            data = _wait_for_status(client, task_id, {"done", "error"}, timeout=10.0)
            assert data["status"] == "done"

    def test_completed_task_has_steps(self):
        """After completion, steps list should be non-empty."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "steps check"}, headers=KEY_HEADER).json()["task_id"]
            data = _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            assert isinstance(data["steps"], list)
            assert len(data["steps"]) > 0

    def test_completed_task_has_timestamps(self):
        """started_at and finished_at should be set after completion."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "timestamp check"}, headers=KEY_HEADER).json()["task_id"]
            data = _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            assert data["started_at"] is not None
            assert data["finished_at"] is not None

    def test_steps_have_expected_fields(self):
        """Each step should have seq, kind, content, data.

        Uses a context-manager TestClient so the event loop stays alive and
        the background task is not spuriously cancelled before steps are written.
        """
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "step fields"}, headers=KEY_HEADER).json()["task_id"]
            data = _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            for step in data["steps"]:
                for field in ("seq", "kind", "content", "data"):
                    assert field in step, f"step missing field: {field}"

    def test_step_kinds_from_dry_run(self):
        """DryRunAgent should produce plan, text, tool_call, tool_result, done events.

        Uses a context-manager TestClient so the event loop stays alive and
        the background task is not spuriously cancelled before all events are
        emitted.
        """
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "event kinds"}, headers=KEY_HEADER).json()["task_id"]
            data = _wait_for_status(client, task_id, {"done"}, timeout=10.0)
            kinds = {step["kind"] for step in data["steps"]}
            # DryRunAgent always yields at least these
            assert "plan" in kinds
            assert "done" in kinds


# ---------------------------------------------------------------------------
# POST /api/task/{task_id}/cancel
# ---------------------------------------------------------------------------

class TestCancelTask:
    def test_cancel_returns_200(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "cancel me"}, headers=KEY_HEADER).json()["task_id"]
        r = client.post(f"/api/task/{task_id}/cancel", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_cancel_ok_true(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "cancel me"}, headers=KEY_HEADER).json()["task_id"]
        data = client.post(f"/api/task/{task_id}/cancel", headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_cancel_finished_task_returns_ok(self):
        """Cancelling an already-finished task should still return ok."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "finish first"}, headers=KEY_HEADER).json()["task_id"]
            _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            data = client.post(f"/api/task/{task_id}/cancel", headers=KEY_HEADER).json()
            assert data["ok"] is True

    def test_cancel_nonexistent_task_returns_404(self):
        client = _fresh_client()
        r = client.post("/api/task/no-such-id/cancel", headers=KEY_HEADER)
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# POST /api/task/{task_id}/approve
# ---------------------------------------------------------------------------

class TestApproveTask:
    def test_approve_existing_task_returns_200(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "approve me"}, headers=KEY_HEADER).json()["task_id"]
        r = client.post(f"/api/task/{task_id}/approve", headers=KEY_HEADER)
        assert r.status_code == 200

    def test_approve_ok_true(self):
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "approve me"}, headers=KEY_HEADER).json()["task_id"]
        data = client.post(f"/api/task/{task_id}/approve", headers=KEY_HEADER).json()
        assert data["ok"] is True

    def test_approve_nonexistent_task_returns_404(self):
        client = _fresh_client()
        r = client.post("/api/task/no-such-id/approve", headers=KEY_HEADER)
        assert r.status_code == 404

    def test_approve_includes_stub_note(self):
        """The stub implementation should include a 'note' field."""
        client = _fresh_client()
        task_id = client.post("/api/task", json={"task": "approve stub"}, headers=KEY_HEADER).json()["task_id"]
        data = client.post(f"/api/task/{task_id}/approve", headers=KEY_HEADER).json()
        assert "note" in data


# ---------------------------------------------------------------------------
# SSE stream — basic smoke test (not a full event-stream parse)
# ---------------------------------------------------------------------------

class TestStreamTask:
    def test_stream_already_done_task_returns_200(self):
        """For a completed task, the stream endpoint should respond with 200."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "stream me"}, headers=KEY_HEADER).json()["task_id"]
            _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            r = client.get(f"/api/task/{task_id}/stream", headers=KEY_HEADER)
            assert r.status_code == 200

    def test_stream_content_type_is_event_stream(self):
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "stream ct"}, headers=KEY_HEADER).json()["task_id"]
            _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            r = client.get(f"/api/task/{task_id}/stream", headers=KEY_HEADER)
            assert "text/event-stream" in r.headers.get("content-type", "")

    def test_stream_nonexistent_task_returns_404(self):
        client = _fresh_client()
        r = client.get("/api/task/no-such-id/stream", headers=KEY_HEADER)
        assert r.status_code == 404

    def test_stream_body_contains_data_lines(self):
        """SSE format: each event should be a 'data: ...' line."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "stream body"}, headers=KEY_HEADER).json()["task_id"]
            _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            r = client.get(f"/api/task/{task_id}/stream", headers=KEY_HEADER)
            body = r.text
            data_lines = [line for line in body.splitlines() if line.startswith("data:")]
            assert len(data_lines) > 0

    def test_stream_contains_done_event(self):
        """The stream must include a terminal 'done' sentinel."""
        import json as _json
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            task_id = client.post("/api/task", json={"task": "stream done"}, headers=KEY_HEADER).json()["task_id"]
            _wait_for_status(client, task_id, {"done", "error", "cancelled"}, timeout=10.0)
            r = client.get(f"/api/task/{task_id}/stream", headers=KEY_HEADER)
            body = r.text
            found_done = False
            for line in body.splitlines():
                if line.startswith("data:"):
                    try:
                        payload = _json.loads(line[len("data:"):].strip())
                        if payload.get("kind") == "done":
                            found_done = True
                            break
                    except _json.JSONDecodeError:
                        pass
            assert found_done, "stream did not include a 'done' event"


# ---------------------------------------------------------------------------
# POST /api/task?stream=true — direct SSE run endpoint
# ---------------------------------------------------------------------------

class TestCreateTaskStreaming:
    def test_stream_true_returns_event_stream(self):
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            r = client.post("/api/task?stream=true", json={"task": "run streamed"}, headers=KEY_HEADER)
            assert r.status_code == 200
            assert "text/event-stream" in r.headers.get("content-type", "")

    def test_stream_true_emits_task_created_then_events_then_done(self):
        import json as _json
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            r = client.post("/api/task?stream=true", json={"task": "run streamed events"}, headers=KEY_HEADER)
            payloads = []
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    try:
                        payloads.append(_json.loads(line[len("data:"):].strip()))
                    except _json.JSONDecodeError:
                        pass
            assert payloads, "no SSE data frames in response"
            # First frame announces the task id so the caller can poll/cancel.
            assert payloads[0].get("kind") == "task_created"
            task_id = payloads[0].get("task_id")
            assert task_id in TASKS
            # The stream carries AgentEvents and closes with the done sentinel.
            kinds = [p.get("kind") for p in payloads[1:]]
            assert "done" in kinds
            assert any(k not in ("task_created", "done") for k in kinds)

    def test_stream_false_path_unchanged(self):
        """Without ?stream=true, the endpoint still returns 202 + task_id JSON."""
        TASKS.clear()
        _TASK_HANDLES.clear()
        with TestClient(app, raise_server_exceptions=True) as client:
            r = client.post("/api/task", json={"task": "plain submit"}, headers=KEY_HEADER)
            assert r.status_code == 202
            data = r.json()
            assert data["ok"] is True
            assert data["task_id"] in TASKS


# ---------------------------------------------------------------------------
# Error shape consistency
# ---------------------------------------------------------------------------

class TestErrorShapes:
    """Verify that all 4xx responses follow the top-level {ok, error: {code, message}} shape.

    The HTTPException handler in api.py normalises all HTTPExceptions so the
    body is always at the top level (not wrapped under 'detail').
    """

    def test_get_unknown_task_error_shape(self):
        client = _fresh_client()
        data = client.get("/api/task/bogus", headers=KEY_HEADER).json()
        assert data["ok"] is False
        assert "error" in data
        assert "code" in data["error"]
        assert "message" in data["error"]

    def test_cancel_unknown_task_error_shape(self):
        client = _fresh_client()
        data = client.post("/api/task/bogus/cancel", headers=KEY_HEADER).json()
        assert data["ok"] is False
        assert "error" in data

    def test_approve_unknown_task_error_shape(self):
        client = _fresh_client()
        data = client.post("/api/task/bogus/approve", headers=KEY_HEADER).json()
        assert data["ok"] is False
        assert "error" in data


# ---------------------------------------------------------------------------
# Bind-host security defaults
# ---------------------------------------------------------------------------

class TestBindHostDefaults:
    """The API must default to loopback; 0.0.0.0 is an explicit opt-in."""

    def test_default_host_is_loopback(self, monkeypatch):
        import api

        monkeypatch.delenv("AUTOGUI_API_HOST", raising=False)
        assert api.DEFAULT_API_HOST == "127.0.0.1"
        assert api.get_api_host() == "127.0.0.1"

    def test_env_var_opts_in_to_all_interfaces(self, monkeypatch):
        import api

        monkeypatch.setenv("AUTOGUI_API_HOST", "0.0.0.0")
        assert api.get_api_host() == "0.0.0.0"

    def test_is_loopback_host(self):
        import api

        assert api.is_loopback_host("127.0.0.1")
        assert api.is_loopback_host("127.0.0.53")
        assert api.is_loopback_host("localhost")
        assert api.is_loopback_host("::1")
        assert not api.is_loopback_host("0.0.0.0")
        assert not api.is_loopback_host("192.168.1.10")

    def test_warning_logged_for_nonloopback_host(self, caplog):
        import api

        with caplog.at_level("WARNING", logger="autogui.api"):
            warned = api.warn_if_nonloopback_host("0.0.0.0")
        assert warned is True
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "desktop-control API exposed to the network" in m
            for m in messages
        )

    def test_no_warning_for_loopback_host(self, caplog):
        import api

        with caplog.at_level("WARNING", logger="autogui.api"):
            warned = api.warn_if_nonloopback_host("127.0.0.1")
        assert warned is False
        assert not [
            r for r in caplog.records
            if "exposed to the network" in r.getMessage()
        ]
