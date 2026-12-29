"""Retry count and predicate polling: delayed availability and no replay.

Drives Agent._run_with_controller with StubClient + StubRegistry to
prove the existing check_predicate polling tolerates GUI state that
appears a moment after the action, gives up after the configured retries, and
never re-dispatches the step's action tool.
"""

from __future__ import annotations

import json

import pytest

from agent import Agent

from .conftest import StubClient, StubRegistry, make_assistant_text, make_tool_call
from .test_controller_loop import _config, _typed_plan_response

NOTEPAD = {"id": "7", "title": "Untitled - Notepad", "app": "notepad"}


def _plan():
    return json.dumps({
        "steps": [{
            "id": "s1",
            "goal": "open Notepad",
            "expected": "a Notepad window is visible",
            "tools_hint": ["desktop_click"],
            "predicate": {"kind": "window_title_contains", "value": "notepad"},
        }],
    })


async def _run(agent, user_input="open notepad"):
    events = []
    async for event in agent.run(user_input):
        events.append(event)
    return events


@pytest.mark.asyncio
async def test_delayed_availability_is_tolerated_without_replay(tmp_path):
    cfg = _config(tmp_path)
    cfg["agent"]["controller"]["predicate_retry_count"] = 3
    cfg["agent"]["controller"]["predicate_retry_delay_seconds"] = 0.01
    client = StubClient()
    registry = StubRegistry()
    seen = {"clicks": 0, "lists": 0}

    def fake_click(**kwargs):
        seen["clicks"] += 1
        return {"ok": True}

    def fake_list_windows():
        # Cold start: nothing on the first snapshot, Notepad after.
        seen["lists"] += 1
        return {"windows": [] if seen["lists"] < 2 else [NOTEPAD]}

    registry.add_handler("desktop_click", fake_click)
    registry.add_handler("desktop_list_windows", fake_list_windows)
    client.queue(_typed_plan_response(_plan()))
    client.queue(make_tool_call("desktop_click", {"x": 100, "y": 200}))
    client.queue(make_assistant_text("STEP_DONE: Notepad window visible"))

    events = await _run(Agent(client, registry, cfg))

    preds = [e for e in events if e.kind == "predicate"]
    assert preds, "no predicate event emitted"
    assert preds[0].data["ok"] is True
    assert any(e.kind == "step_done" for e in events)
    assert seen["clicks"] == 1
    assert seen["lists"] >= 2
    # Only observation tools were dispatched after the action.
    assert sum(1 for name, _ in registry.calls if name == "desktop_click") == 1


@pytest.mark.asyncio
async def test_permanent_miss_blocks_after_configured_retries_without_replay(tmp_path):
    cfg = _config(tmp_path)
    cfg["agent"]["controller"]["predicate_retry_count"] = 2
    cfg["agent"]["controller"]["predicate_retry_delay_seconds"] = 0.01
    client = StubClient()
    registry = StubRegistry()
    seen = {"clicks": 0, "lists": 0}

    def fake_click(**kwargs):
        seen["clicks"] += 1
        return {"ok": True}

    def fake_list_windows():
        seen["lists"] += 1
        return {"windows": []}

    registry.add_handler("desktop_click", fake_click)
    registry.add_handler("desktop_list_windows", fake_list_windows)
    client.queue(_typed_plan_response(_plan()))
    client.queue(make_tool_call("desktop_click", {"x": 100, "y": 200}))
    client.queue(make_assistant_text("STEP_DONE: Notepad window visible"))
    # step_max_retries=1: the retry attempt also claims done.
    client.queue(make_assistant_text("STEP_DONE: still claiming"))

    events = await _run(Agent(client, registry, cfg))

    preds = [e for e in events if e.kind == "predicate"]
    assert preds and all(not e.data["ok"] for e in preds)
    assert any(e.kind == "step_failure" for e in events)
    # Bounded: 1 initial check + predicate_retry_count retries per attempt.
    assert seen["lists"] == 2 * (1 + 2)
    assert seen["clicks"] == 1
    assert sum(1 for name, _ in registry.calls if name == "desktop_click") == 1
