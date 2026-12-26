"""``python -m bench``: run every task and print the table, then write bench/result.json."""

from __future__ import annotations

import sys

from . import TASKS, run_all


def main() -> int:
    summary = run_all()
    width = max(len(task.name) for task in TASKS)
    for result in summary.results:
        mark = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[result.status]
        line = f"  {result.name:<{width}}  {mark}"
        if result.detail:
            line += f"  {result.detail[:80]}"
        print(line)
    print(f"\n  {summary.passed} passed, {summary.failed} failed, "
          f"{summary.skipped} skipped, {summary.total} total")
    return 1 if summary.failed else 0


if __name__ == "__main__":
    sys.exit(main())
