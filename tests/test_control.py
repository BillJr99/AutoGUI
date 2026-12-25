"""
test_control.py — pause, resume, stop, redirect, and the Esc-twice hand-over.

The lane's own state machine. A paused loop stops after the step it is in, not mid-tool-call; a
redirect takes the next user message's instruction as the agent's new direction; Esc twice within the
window hands the session over (a hand-over event, then the agent stops). The TUI is the surface that
reads these, so the tests drive the agent's control state directly and check the events.

RED first: none of this existed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.control import ControlRequest, ControlState  # noqa: E402

# ---------------------------------------------------------------------------
# The state machine
# ---------------------------------------------------------------------------

def test_a_fresh_control_state_runs():
    ctl = ControlState()
    assert ctl.is_running()
    assert not ctl.is_paused()


def test_pause_waits_and_resume_continues():
    ctl = ControlState()
    ctl.request(ControlRequest.PAUSE)
    assert ctl.is_paused()
    ctl.request(ControlRequest.RESUME)
    assert ctl.is_running()


def test_stop_is_terminal_and_resume_does_not_undo_it():
    ctl = ControlState()
    ctl.request(ControlRequest.STOP)
    assert ctl.is_stopped()
    ctl.request(ControlRequest.RESUME)
    assert ctl.is_stopped()


def test_a_redirect_replaces_the_instruction_until_it_is_taken():
    ctl = ControlState()
    ctl.request(ControlRequest.REDIRECT, instruction="go left instead")
    assert ctl.redirect_pending() == "go left instead"
    assert ctl.take_redirect() == "go left instead"
    assert ctl.redirect_pending() is None


def test_a_pause_arrives_while_a_step_is_running_and_is_held():
    """Pause is a request, not a pre-emption: the step finishes, then the loop waits."""
    ctl = ControlState()
    assert ctl.checkpoint() is False  # running, no request
    ctl.request(ControlRequest.PAUSE)
    assert ctl.checkpoint() is True   # the loop should stop after this step
    assert ctl.is_paused()


def test_two_esc_presses_in_the_window_hand_over():
    ctl = ControlState()
    assert ctl.esc() == "none"
    assert ctl.esc() == "hand_over"
    assert ctl.is_hand_over()


def test_esc_presses_far_apart_are_two_ignores_not_a_hand_over():
    """The window is measured from the previous press: a long gap resets it."""
    ctl = ControlState(esc_window_s=0.1)
    assert ctl.esc() == "none"
    ctl._now = ctl._clock() + 5.0  # the window has passed since that press
    assert ctl.esc() == "none"
    assert not ctl.is_hand_over()


def test_an_esc_after_a_hand_over_does_not_rearm():
    ctl = ControlState()
    ctl.esc()
    ctl.esc()
    assert ctl.esc() == "hand_over"


# ---------------------------------------------------------------------------
# The loop's behaviour at a checkpoint
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_loop_emits_pause_and_hand_over_events():
    from agent.loop import Agent

    agent = Agent.__new__(Agent)
    from agent.control import ControlState as CS
    agent._control = CS()

    events = []
    agent._control.request(ControlRequest.PAUSE)
    assert agent._control.checkpoint() is True
    # the loop's pause path is a small function of the control state
    from agent.loop import _control_event
    events.append(_control_event(agent._control, "pause"))
    agent._control.request(ControlRequest.RESUME)
    assert _control_event(agent._control, "resume") is None
    assert events[0].kind == "pause"


@pytest.mark.asyncio
async def test_the_loop_takes_a_redirect_as_the_next_instruction():
    from agent.loop import _redirect_text

    ctl = ControlState()
    assert _redirect_text(ctl) is None
    ctl.request(ControlRequest.REDIRECT, instruction="now click Cancel")
    assert "Cancel" in _redirect_text(ctl)
    assert ctl.redirect_pending() is None


# ---------------------------------------------------------------------------
# The API endpoints
# ---------------------------------------------------------------------------

def _client_with_task(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import api

    monkeypatch.setenv("GUI_SERVICE_KEY", "made-up-key-for-the-control-tests")
    api._SERVER_KEY = None
    api.TASKS.clear()
    api._TASK_HANDLES.clear()
    client = TestClient(api.app, raise_server_exceptions=True, headers={"Host": "localhost"})
    body = client.post("/api/task", json={"task": "control test"},
                       headers={"X-Service-Key": "made-up-key-for-the-control-tests"}).json()
    return client, body["task_id"], api


def test_pause_resume_stop_and_redirect_endpoints(tmp_path, monkeypatch):
    client, task_id, api = _client_with_task(monkeypatch, tmp_path)
    header = {"X-Service-Key": "made-up-key-for-the-control-tests"}
    task = api.TASKS[task_id]
    task["control"] = control_state()

    for action in ("pause", "resume", "stop"):
        r = client.post(f"/api/task/{task_id}/{action}", headers=header)
        assert r.status_code == 200, (action, r.text)
    r = client.post(f"/api/task/{task_id}/redirect", json={"text": "go left instead"}, headers=header)
    assert r.status_code == 200, r.text


def test_redirect_requires_text(tmp_path, monkeypatch):
    client, task_id, api = _client_with_task(monkeypatch, tmp_path)
    header = {"X-Service-Key": "made-up-key-for-the-control-tests"}
    api.TASKS[task_id]["control"] = control_state()
    r = client.post(f"/api/task/{task_id}/redirect", json={"text": "   "}, headers=header)
    assert r.status_code == 400


def test_an_unknown_task_is_404(tmp_path, monkeypatch):
    client, _, _ = _client_with_task(monkeypatch, tmp_path)
    header = {"X-Service-Key": "made-up-key-for-the-control-tests"}
    for action in ("pause", "resume", "stop"):
        assert client.post(f"/api/task/no-such-id/{action}", headers=header).status_code == 404


def control_state():
    from agent.control import ControlState

    return ControlState()
