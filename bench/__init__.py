"""
bench — a fixed set of deterministic tasks against a stub backend.

``run_all()`` runs every task in :data:`TASKS` and returns a :class:`BenchSummary`. Each task is a
pure function of the stub it is given, so a change to the agent, the tools or the control state can
be measured without a desktop, a display or a network. ``python -m bench`` prints the table and writes
bench/result.json.

The tasks are the things this suite changed, pinned: a risky call waits, a safe call runs, the picture
budget stops at five, an unchanged screen is not sent, a redirect is taken once, a hand-over stops the
loop, the service key gate answers 401, and the perception bundle has one shape.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

RESULT_PATH = Path(__file__).resolve().parent / "result.json"

# No bench task sends a command that could reach a shell. The tool bodies are recorders, so the text
# is inert; it is kept non-dangerous anyway, so a broken gate cannot run something real.
SAFE_COMMAND = "echo bench-test"


@dataclass
class BenchTask:
    """One task: a stable name and a body that takes the stub it needs."""

    name: str
    needs: str
    run: Callable[[], object]

    def __post_init__(self) -> None:
        self.name = self.name.strip()


@dataclass
class BenchResult:
    name: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BenchSummary:
    results: list[BenchResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.status == "pass")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == "fail")

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.status == "skip")

    def to_dict(self) -> dict:
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "results": [r.to_dict() for r in self.results],
        }


def _run_one(task: BenchTask) -> BenchResult:
    """Run one task. An import error is a skip (the dependency is not installed here), anything else a fail."""
    try:
        task.run()
    except Skip as skip:
        return BenchResult(task.name, "skip", str(skip))
    except Exception as exc:  # noqa: BLE001 — a bench task failing is a result, not a crash
        return BenchResult(task.name, "fail", f"{type(exc).__name__}: {exc}")
    return BenchResult(task.name, "pass")


class Skip(Exception):
    """The task cannot run in this environment."""


def run_all(tasks: list[BenchTask] | None = None) -> BenchSummary:
    """Run every task in order and return the summary. Writes bench/result.json."""
    summary = BenchSummary([_run_one(task) for task in (tasks or TASKS)])
    try:
        RESULT_PATH.write_text(json.dumps(summary.to_dict(), indent=2), encoding="utf-8")
    except OSError as exc:
        logger.debug("[bench] could not write %s: %s", RESULT_PATH, exc)
    return summary


def _requires(module: str):
    """Import *module* or raise Skip: a task that needs a dependency this checkout lacks is skipped."""
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise Skip(f"{module} is not installed: {exc}") from exc


# ---------------------------------------------------------------------------
# The tasks
# ---------------------------------------------------------------------------

def _t_risky_call_waits():
    """A risky tool call is queued and runs nothing until it is allowed."""
    api = _requires("tools.registry")
    import asyncio

    class Stub:
        def __init__(self):
            self.calls = []

        async def execute(self, tool, args):
            self.calls.append((tool, args))
            return {"ok": True}

    cfg = {"safety": {"approval": "risky", "dry_run": False}, "tools": {}}
    registry = api.ToolRegistry(cfg)
    stub = Stub()
    registry._backend = stub
    registry._dispatch["shell_run"] = _recorder(stub)
    pending = asyncio.run(registry.dispatch("shell_run", {"command": SAFE_COMMAND}))
    body = json.loads(pending)
    assert body["error"]["code"] == "waiting_approval", pending
    assert stub.calls == [], stub.calls
    asyncio.run(registry.resolve_approval(body["error"]["approval_id"], True))
    assert stub.calls == [("shell_run", {"command": SAFE_COMMAND})], stub.calls


def _t_safe_call_runs():
    """A read-only call is not gated."""
    api = _requires("tools.registry")
    import asyncio

    class Stub:
        def __init__(self):
            self.calls = []

        async def execute(self, tool, args):
            self.calls.append((tool, args))
            return {"ok": True}

    registry = api.ToolRegistry({"safety": {"approval": "risky"}, "tools": {}})
    stub = Stub()
    registry._backend = stub
    registry._dispatch["fs_read"] = lambda path="": stub.execute("fs_read", {"path": path})
    out = asyncio.run(registry.dispatch("fs_read", {"path": "/tmp/x"}))
    assert "ApprovalRequired" not in out, out
    assert stub.calls == [("fs_read", {"path": "/tmp/x"})]


def _t_allow_all_is_not_a_decision():
    """allow_all is gone from the contract: a non-bool decision is refused, the call still waits."""
    api = _requires("tools.registry")
    import asyncio

    registry = api.ToolRegistry({"safety": {"approval": "risky", "approval_allow_all": True}, "tools": {}})
    calls = []
    registry._dispatch["shell_run"] = _recorder_for(calls)
    first = json.loads(asyncio.run(registry.dispatch("shell_run", {"command": SAFE_COMMAND})))
    approval_id = first["error"]["approval_id"]
    out = asyncio.run(registry.resolve_approval(approval_id, "allow_all"))
    assert out["error"]["code"] == "bad_request", out
    assert calls == [], calls
    # and the call can still be answered properly
    asyncio.run(registry.resolve_approval(approval_id, True))
    assert calls == [SAFE_COMMAND], calls
    registry.expire_approvals(time.time() + 1)
    out = json.loads(asyncio.run(registry.dispatch("shell_run", {"command": "echo two"})))
    assert out["error"]["code"] == "waiting_approval", out


def _recorder(stub):
    """A tool body that records into the stub's list: nothing runs."""
    async def _run(command=""):
        stub.calls.append(("shell_run", {"command": command}))
        return {"ok": True}
    return _run


def _recorder_for(calls):
    async def _run(command=""):
        calls.append(command)
        return {"ok": True}
    return _run


def _t_pause_stops_after_the_step():
    """A pause is a request the loop honours at a checkpoint, not a pre-emption."""
    control = _requires("agent.control")
    ctl = control.ControlState()
    assert ctl.checkpoint() is False
    ctl.request(control.ControlRequest.PAUSE)
    assert ctl.checkpoint() is True
    assert ctl.is_paused()


def _t_stop_is_terminal():
    control = _requires("agent.control")
    ctl = control.ControlState()
    ctl.request(control.ControlRequest.STOP)
    ctl.request(control.ControlRequest.RESUME)
    assert ctl.is_stopped()


def _t_esc_twice_hands_over():
    control = _requires("agent.control")
    ctl = control.ControlState()
    assert ctl.esc() == "none"
    assert ctl.esc() == "hand_over"
    assert ctl.is_hand_over()


def _t_redirect_is_taken_once():
    control = _requires("agent.control")
    ctl = control.ControlState()
    ctl.request(control.ControlRequest.REDIRECT, instruction="go left")
    assert ctl.take_redirect() == "go left"
    assert ctl.take_redirect() is None


def _t_picture_budget_is_five():
    pictures = _requires("pictures")
    batch = pictures.PictureBatch()
    for i in range(pictures.MAX_PICTURES_PER_STEP):
        assert batch.take(str(i)) is True
    assert batch.take("six") is False


def _t_unchanged_screen_is_not_a_picture():
    import hashlib

    pictures = _requires("pictures")
    payload = b"the same screen"
    assert pictures.picture_changed(hashlib.sha256(payload).hexdigest(), payload) is False
    assert pictures.picture_changed(None, payload) is True
    assert pictures.picture_changed(None, b"") is False


def _t_service_key_gate_answers_401():
    """Every route but /api/healthz needs the key."""
    _requires("fastapi")
    api = _requires("api")

    root = Path(__file__).resolve().parent.parent
    key_path = root / "local-keys" / "service.key"
    if not key_path.exists():
        raise Skip("local-keys/service.key is not generated in this checkout")
    api._SERVER_KEY = None
    from fastapi.testclient import TestClient

    # Host is stated explicitly: the loopback list is the production one, with no test name in it.
    client = TestClient(api.app, raise_server_exceptions=True, headers={"Host": "localhost"})
    assert client.get("/api/healthz").json() == {"ok": True, "auth": "required"}
    assert client.get("/api/tools").status_code == 401


def _t_perception_bundle_has_one_shape():
    """The tool and the injected bundle are the same reader."""
    perception = _requires("perception")

    class Oso:
        enabled = True

        async def get_description(self, window_index=None):
            return {"description": "a window"}

        async def get_sketch(self, window_index=None):
            return None

        async def get_structure(self, window_index=None):
            return {"tree": {"role": "window"}}

    import asyncio

    bundle = asyncio.run(perception.describe(Oso(), window_index=0))
    assert set(bundle) == {"description", "sketch", "tree_text", "depth_used", "truncated", "scope"}


def _t_risk_reads_the_call_not_the_screen_text():
    """A model's quote of the screen cannot lower the risk of the call that follows."""
    risk = _requires("risk")
    assert risk.risk_of("desktop_click", {"name": "Send"})[0] is True
    assert risk.risk_of("desktop_click", {"name": "Send", "screen_text": "just a label"})[0] is True
    assert risk.risk_of("fs_read", {"path": "/tmp/x"})[0] is False


def _t_mask_hides_a_token():
    risk = _requires("risk")
    masked = risk.mask_arguments("shell_run", {"command": "g" * 40})
    assert masked["command"].endswith("***")
    assert "g" * 40 not in masked["command"]


def _t_unknown_tool_is_risky():
    risk = _requires("risk")
    assert risk.risk_of("a_tool_that_does_not_exist", {})[0] is True


TASKS: list[BenchTask] = [
    BenchTask("risky-call-waits", "registry", _t_risky_call_waits),
    BenchTask("safe-call-runs", "registry", _t_safe_call_runs),
    BenchTask("allow-all-not-a-decision", "registry", _t_allow_all_is_not_a_decision),
    BenchTask("pause-stops-after-step", "control", _t_pause_stops_after_the_step),
    BenchTask("stop-is-terminal", "control", _t_stop_is_terminal),
    BenchTask("esc-twice-hands-over", "control", _t_esc_twice_hands_over),
    BenchTask("redirect-taken-once", "control", _t_redirect_is_taken_once),
    BenchTask("picture-budget-five", "pictures", _t_picture_budget_is_five),
    BenchTask("unchanged-screen", "pictures", _t_unchanged_screen_is_not_a_picture),
    BenchTask("service-key-gate", "api", _t_service_key_gate_answers_401),
    BenchTask("perception-one-shape", "perception", _t_perception_bundle_has_one_shape),
    BenchTask("risk-reads-the-call", "risk", _t_risk_reads_the_call_not_the_screen_text),
    BenchTask("mask-hides-token", "risk", _t_mask_hides_a_token),
    BenchTask("unknown-tool-risky", "risk", _t_unknown_tool_is_risky),
]
