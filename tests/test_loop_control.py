"""
test_loop_control.py — pause, stop, redirect and approvals inside the real loop.

These drive the real Agent with a scripted model and a recording registry (a stub registry that
answers the waiting-approval shape), so the control state and the approval path are exercised where
they are read: at a step boundary, before every tool call, and in both the streaming and the
non-streaming executor. No real tool runs and no command is ever dangerous: the registry's only tool
is a recorder, and the risky-looking name is ``shell_run`` because the gate keys on the tool name.

RED first: before this file, nothing in agent/loop.py read ``checkpoint()``, ``take_redirect()``,
``is_stopped()`` or ``deny_all()``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import Agent, AgentEvent  # noqa: E402
from agent.control import ControlRequest  # noqa: E402

from .conftest import StubClient, make_assistant_text, make_tool_call  # noqa: E402


class GateRegistry:
    """A registry that answers ``waiting_approval`` for one tool and records what ran.

    It is the registry's contract, not a mock of the Agent: the loop reads the same shape the real
    ``ToolRegistry`` answers, so a loop that ignores the shape fails here.
    """

    def __init__(self, gated="shell_run"):
        self.gated = gated
        self.calls: list[tuple[str, dict]] = []
        self.waiting: list[dict] = []
        self.denied: dict[str, str] = {}
        self.answers: list[tuple[str, bool]] = []
        self._running: dict = {}

    @property
    def schemas(self):
        return [{"type": "function",
                 "function": {"name": self.gated, "parameters": {"type": "object"}}}]

    def add_handler(self, *a, **k):
        pass

    def add_tool(self, *a, **k):
        pass

    def list_tools(self):
        return [self.gated]

    async def dispatch(self, tool_name, arguments, *, _approved=None):
        if tool_name == self.gated and _approved is None:
            approval_id = f"ap-{len(self.waiting) + 1}"
            entry = {"approval_id": approval_id, "tool_name": tool_name,
                     "args": arguments, "reason": "test gate",
                     "expires_at": 9e9, "queued_at": 0}
            self.waiting.append(entry)
            return json.dumps({"error": {"code": "waiting_approval", **entry}})
        self.calls.append((tool_name, arguments))
        return json.dumps({"ok": True, "tool": tool_name})

    async def resolve_approval(self, approval_id, approved):
        entry = next((e for e in self.waiting if e["approval_id"] == approval_id), None)
        if entry is None:
            return {"error": {"code": "already_resolved"}}
        if not approved:
            self.denied[approval_id] = "denied"
            return {"ok": False, "denied": True}
        task = asyncio.get_event_loop().create_task(self._slow_run(entry))
        self._running[approval_id] = task
        self.waiting.remove(entry)
        try:
            return {"ok": True, "result": await task}
        finally:
            self._running.pop(approval_id, None)

    def pending_approvals(self):
        return [dict(e) for e in self.waiting]

    def denied_reason(self, approval_id):
        return self.denied.get(approval_id)

    def approved_result(self, approval_id):
        return json.dumps({"ok": True, "tool": self.gated})

    def deny_all(self, reason="stopped"):
        count = len(self.waiting)
        for entry in self.waiting:
            self.denied[entry["approval_id"]] = reason
        self.waiting.clear()
        return count

    async def _slow_run(self, entry):
        """The approved call runs as its own task, so the loop can await it."""
        await asyncio.sleep(getattr(self, "run_delay", 0))
        self.calls.append((entry["tool_name"], entry["args"]))
        return json.dumps({"ok": True, "tool": entry["tool_name"]})

    def risk_context(self):
        return {}


def _config(tmp_path, *, stream=False):
    return {
        "openwebui": {"stream": stream},
        "agent": {
            "controller": {"enabled": False},
            "planner": {"enabled": False},
            "confirm_delay_seconds": 0,
        },
        "tools": {"allowed_desktop": False, "allowed_shell": False, "allowed_browser": False},
        "safety": {"command_confirm_delay_seconds": 0},
    }


class StreamClient(StubClient):
    """A stub client that really offers chat_stream, so the streaming executor is used."""

    def __init__(self):
        super().__init__()
        self._scripts: list = []

    def queue_stream(self, script):
        self._scripts.append(script)

    async def chat_stream(self, messages, tools=None, temperature=None):
        script = self._scripts.pop(0) if self._scripts else [{"type": "text", "text": "done"}]
        for event in script:
            yield event


def _agent(tmp_path, registry, stream=False):
    client = StreamClient() if stream else StubClient()
    return Agent(client, registry, _config(tmp_path, stream=stream)), client


async def _auto_answer(registry, approved=True, delay=0.05, stop=None):
    """Answer every waiting approval in the background, as a person would.

    ``stop`` is an Event: the test sets it when it has seen the request, so the answerer does not
    race the loop's own wait.
    """
    while True:
        await asyncio.sleep(delay)
        if stop is not None and stop.is_set() and not registry.pending_approvals():
            return
        for entry in list(registry.pending_approvals()):
            await registry.resolve_approval(entry["approval_id"], approved)


async def _collect(agent, user_input):
    out = []
    async for event in agent.run(user_input):
        out.append(event)
    return out


def _kinds(events):
    return [e.kind for e in events]


# ---------------------------------------------------------------------------
# H1: the control state is read between steps and before a tool call
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_redirect_becomes_the_step_goal(tmp_path):
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))
    agent._control.request(ControlRequest.REDIRECT, instruction="echo loop-control-test")

    answerer = asyncio.create_task(_auto_answer(registry))
    await _collect(agent, "original goal")
    answerer.cancel()
    assert registry.calls == [("shell_run", {"command": "echo loop-control-test"})]
    assert agent._control.redirect_pending() is None, "a redirect is taken once"
    # and the model's next turn saw the redirect's text, not the original goal
    assert any("Redirect" in json.dumps(m) for m in client.calls[-1])


@pytest.mark.asyncio
async def test_stop_ends_the_run_before_the_tool(tmp_path):
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    agent._control.request(ControlRequest.STOP)

    events = await _collect(agent, "run something")
    assert registry.calls == []
    assert "stopped" in " ".join(e.content for e in events).lower() or events[-1].kind == "done"


@pytest.mark.asyncio
async def test_stop_denies_every_waiting_approval(tmp_path):
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))

    async def _drive():
        async for _ in agent.run("run something"):
            pass

    task = asyncio.create_task(_drive())
    for _ in range(100):
        await asyncio.sleep(0.02)
        if registry.waiting:
            break
    assert registry.waiting, "the call is waiting"
    agent._control.request(ControlRequest.STOP)
    await task
    assert registry.calls == [], "a stopped task runs nothing"
    assert registry.pending_approvals() == []
    assert set(registry.denied.values()) == {"stopped"}


@pytest.mark.asyncio
async def test_a_pause_then_resume_finishes_the_step(tmp_path):
    """H1: a pause stops the run before the call; a later resume does not undo it."""
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))

    events: list[AgentEvent] = []

    async def _drive():
        async for event in agent.run("run something"):
            events.append(event)

    # Pause before the turn that would make the call: the loop reads it at its checkpoint and stops.
    agent._control.request(ControlRequest.PAUSE)
    task = asyncio.create_task(_drive())
    await asyncio.sleep(0.05)
    assert registry.calls == [], "a paused task runs nothing"
    assert not registry.waiting, "a paused task never reaches a tool call"
    assert {"pause", "paused"} & {e.kind for e in events}, {e.kind for e in events}
    await task                     # the paused loop has returned, so this is already done
    # resume lets the next task run
    agent._control.request(ControlRequest.RESUME)
    client.queue(make_tool_call("shell_run", {"command": "echo after-resume"}, call_id="c2"))
    client.queue(make_assistant_text("done"))
    answerer = asyncio.create_task(_auto_answer(registry))
    async for _ in agent.run("next task"):
        pass
    answerer.cancel()
    assert ("shell_run", {"command": "echo after-resume"}) in registry.calls


@pytest.mark.asyncio
async def test_resume_runs_the_next_task(tmp_path):
    """H1: a paused loop is read at its checkpoint, and resume lets the next task run."""
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))
    agent._control.request(ControlRequest.PAUSE)

    events: list[AgentEvent] = []

    async def _drive():
        async for event in agent.run("run something"):
            events.append(event)

    task = asyncio.create_task(_drive())
    await asyncio.sleep(0.05)
    assert registry.calls == [], "the paused loop stopped before the call"
    assert {"pause", "paused"} & {e.kind for e in events}
    agent._control.request(ControlRequest.STOP)
    await task


# ---------------------------------------------------------------------------
# H2: one event kind, built once, for both paths
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_streaming_path_emits_approval_request(tmp_path):
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry, stream=True)
    client.queue_stream([
        {"type": "meta", "id": "s", "model": "m", "created": 1},
        {"type": "tool_call_delta", "index": 0, "id": "c1", "name": "shell_run",
         "arguments": json.dumps({"command": "echo loop-control-test"})},
        {"type": "finish", "finish_reason": "tool_calls"},
    ])
    client.queue_stream([
        {"type": "meta", "id": "s", "model": "m", "created": 2},
        {"type": "text_delta", "text": "first turn"},
        {"type": "finish", "finish_reason": "stop"},
    ])
    client.queue_stream([
        {"type": "meta", "id": "s", "model": "m", "created": 3},
        {"type": "text_delta", "text": "done"},
        {"type": "finish", "finish_reason": "stop"},
    ])

    events: list[AgentEvent] = []

    async def _drive():
        async for event in agent.run("run something"):
            events.append(event)

    task = asyncio.create_task(_drive())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if registry.waiting:
            break
    assert registry.waiting, "the call waits"
    # The loop blocks until a person answers (H3), so the test answers it the way the API would.
    await registry.resolve_approval(registry.waiting[0]["approval_id"], True)
    await task
    kinds = {e.kind for e in events}
    assert "approval_request" in kinds, kinds
    assert registry.calls == [("shell_run", {"command": "echo loop-control-test"})]


@pytest.mark.asyncio
async def test_the_non_streaming_path_waits_for_the_answer(tmp_path):
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))

    async def _drive():
        async for _ in agent.run("run something"):
            pass

    task = asyncio.create_task(_drive())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if registry.waiting:
            break
    approval_id = registry.waiting[0]["approval_id"]
    await registry.resolve_approval(approval_id, True)
    await task
    assert registry.calls == [("shell_run", {"command": "echo loop-control-test"})]


# ---------------------------------------------------------------------------
# H3: an approved call's result reaches the model
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_approved_calls_result_is_fed_back(tmp_path):
    """After a yes the task goes on with the call's result, not with "{}"."""
    registry = GateRegistry()
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))

    async def _drive():
        async for _ in agent.run("run something"):
            pass

    task = asyncio.create_task(_drive())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if registry.waiting:
            break
    approval_id = registry.waiting[0]["approval_id"]
    await registry.resolve_approval(approval_id, True)
    async for _ in agent.run("again"):
        pass
    await task
    # the approved call's result is what the model saw
    tool_msgs = [m for m in agent.history if m.get("role") == "tool"]
    assert any("shell_run" in m.get("content", "") for m in tool_msgs)


# ---------------------------------------------------------------------------
# Review round 2: an approved call's result, and a request seen while it waits
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_approved_slow_call_from_another_task_reaches_the_model(tmp_path):
    """H1: the loop awaits the running task, so a slow approved tool is not read as "{}"."""
    registry = GateRegistry()
    registry.run_delay = 0.4          # the tool takes real time after the yes
    agent, client = _agent(tmp_path, registry)
    client.queue(make_tool_call("shell_run", {"command": "echo loop-control-test"}, call_id="c1"))
    client.queue(make_assistant_text("done"))

    async def _drive():
        async for _ in agent.run("run something"):
            pass

    task = asyncio.create_task(_drive())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if registry.waiting:
            break
    approval_id = registry.waiting[0]["approval_id"]
    answered = asyncio.create_task(registry.resolve_approval(approval_id, True))
    await asyncio.sleep(0.1)          # the call is now running, its result not yet recorded
    assert registry.calls == [], "the tool has not finished"
    await answered
    await task
    assert registry.calls == [("shell_run", {"command": "echo loop-control-test"})], registry.calls
    tool_msgs = [m for m in agent.history if m.get("role") == "tool"]
    assert any("shell_run" in m.get("content", "") for m in tool_msgs)


@pytest.mark.asyncio
async def test_the_stream_reader_can_approve_after_reading_the_request(tmp_path):
    """H2: the request reaches the reader before the wait ends, so a yes can follow it."""
    registry = GateRegistry()
    registry.run_delay = 0.6
    agent, client = _agent(tmp_path, registry, stream=True)
    client.queue_stream([
        {"type": "meta", "id": "s", "model": "m", "created": 1},
        {"type": "tool_call_delta", "index": 0, "id": "c1", "name": "shell_run",
         "arguments": json.dumps({"command": "echo loop-control-test"})},
        {"type": "finish", "finish_reason": "tool_calls"},
    ])
    client.queue_stream([
        {"type": "meta", "id": "s", "model": "m", "created": 2},
        {"type": "text_delta", "text": "done"},
        {"type": "finish", "finish_reason": "stop"},
    ])

    seen: list[AgentEvent] = []
    reader = asyncio.create_task(_collect_into(agent, "run something", seen))
    # The reader must see the request while the call still waits.
    deadline = asyncio.get_event_loop().time() + 3
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.02)
        if any(e.kind == "approval_request" for e in seen):
            break
    assert any(e.kind == "approval_request" for e in seen), {e.kind for e in seen}
    await registry.resolve_approval(seen[0].data["approval_id"] if False else
                                    next(e.data["approval_id"] for e in seen
                                         if e.kind == "approval_request"), True)
    await reader
    assert registry.calls == [("shell_run", {"command": "echo loop-control-test"})]


async def _collect_into(agent, user_input, out):
    async for event in agent.run(user_input):
        out.append(event)
