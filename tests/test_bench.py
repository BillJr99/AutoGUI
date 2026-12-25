"""
test_bench.py — the bench harness and its task set.

``bench/`` runs a fixed set of deterministic tasks against a stub backend and reports pass/fail per
task, so a change to the agent, the tools or the control state can be measured without a desktop. The
tests here pin the harness's contract: at least 12 tasks, each with a stable name, every task's run
is isolated, and the summary counts a skip as neither pass nor fail.

RED first: ``bench/`` did not exist.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench import TASKS, run_all  # noqa: E402


def test_there_are_at_least_twelve_tasks():
    assert len(TASKS) >= 12


def test_every_task_has_a_stable_unique_name_and_a_runnable_body():
    names = [task.name for task in TASKS]
    assert len(names) == len(set(names)), names
    assert all(name and name == name.strip() and " " not in name for name in names)
    for task in TASKS:
        assert callable(task.run), task.name


def test_every_task_runs_and_the_summary_counts_it():
    summary = run_all()
    assert summary.total == len(TASKS)
    assert summary.passed + summary.failed + summary.skipped == summary.total


def test_a_failing_task_is_reported_not_raised():
    summary = run_all()
    for result in summary.results:
        assert result.name
        assert result.status in ("pass", "fail", "skip")
        assert result.detail is not None


def test_a_skip_is_neither_a_pass_nor_a_fail():
    """A task that cannot run in this environment is skipped, and the summary says so."""
    summary = run_all()
    assert summary.skipped == sum(1 for r in summary.results if r.status == "skip")
    assert summary.passed == sum(1 for r in summary.results if r.status == "pass")


def test_the_summary_is_json_serialisable(tmp_path):
    summary = run_all()
    path = tmp_path / "bench.json"
    path.write_text(json.dumps(summary.to_dict()), encoding="utf-8")
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["total"] == len(TASKS)
    assert len(body["results"]) == len(TASKS)


def test_each_task_runs_in_isolation():
    """One task's state must not reach the next: run the same task twice and compare."""
    first = run_all()
    second = run_all()
    assert [r.to_dict() for r in first.results] == [r.to_dict() for r in second.results]
