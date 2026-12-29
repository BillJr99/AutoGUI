"""Emulate the Windows focus boundary without touching the desktop."""

import json
from unittest.mock import AsyncMock

import pytest

from backends.windows import WindowsBackend
from backends.wsl import WSLBackend


@pytest.fixture(params=[WindowsBackend, WSLBackend])
def desktop(request):
    backend = request.param()
    backend.click = AsyncMock(side_effect=AssertionError("unexpected click"))
    backend._ps = AsyncMock()
    backend.set_screen_observer(AsyncMock(enabled=True))
    return backend


@pytest.mark.parametrize("selector", [{"pid": 5}, {"window_id": "7"}])
@pytest.mark.parametrize("active", [False, True])
async def test_native_focus_requires_confirmation(desktop, selector, active):
    state = {"found": True, "id": "7", "pid": 5, "active": active}
    desktop._ps.return_value = (0, json.dumps(state), "")
    result = await desktop.activate_window(title="Editor", **selector)
    assert result["success"] is active
    assert ("error" in result) is not active
    desktop._ps.assert_awaited_once()
    desktop._screen_observer.bring_to_foreground.assert_not_awaited()


@pytest.mark.parametrize("actual", ["Editor A", "Editor B", None])
async def test_observer_checks_resolved_window(desktop, actual):
    activate = desktop._screen_observer.bring_to_foreground
    activate.return_value = {"success": True, "window": "Editor A"}
    desktop.get_active_window = AsyncMock(return_value={
        "found": bool(actual), "window": {"title": actual},
    })
    result = await desktop.activate_window(title="editor")
    assert result["success"] is (actual == "Editor A")
    activate.assert_awaited_once()
    desktop._ps.assert_not_awaited()


async def test_missing_reply_does_not_repeat_activation(desktop):
    activate = desktop._screen_observer.bring_to_foreground
    activate.return_value = None
    result = await desktop.activate_window(title="Editor")
    assert not result["success"]
    activate.assert_awaited_once()
    desktop._ps.assert_not_awaited()


async def test_legacy_observer_without_enabled(desktop):
    class LegacyObserver:
        async def bring_to_foreground(self, window_title):
            return {"success": True, "window": "Editor A"}

    desktop.set_screen_observer(LegacyObserver())
    desktop.get_active_window = AsyncMock(return_value={
        "found": True, "window": {"title": " EDITOR   A "},
    })
    desktop._ps.return_value = (1, "", "")
    result = await desktop.activate_window(title="editor")
    desktop._ps.assert_not_awaited()
    assert result["success"]


@pytest.mark.parametrize("uid", ["a", "b"])
async def test_same_title_needs_correct_focused_uid(desktop, uid):
    observer = desktop._screen_observer
    observer.bring_to_foreground.return_value = {
        "success": True, "window": "Editor A", "window_uid": "a",
    }
    observer.get_windows.return_value = {"windows": [
        {"window_uid": uid, "title": "Editor A", "focused": True},
    ]}
    desktop.get_active_window = AsyncMock(return_value={
        "found": True, "window": {"title": "Editor A"},
    })
    result = await desktop.activate_window(title="editor")
    assert result["success"] is (uid == "a")
    desktop._ps.assert_not_awaited()


@pytest.mark.parametrize("snapshot", [
    None, {}, {"windows": []}, {"windows": [None]},
    {"windows": [{"window_uid": "a", "focused": "false"}]},
    {"ok": False, "windows": [{"window_uid": "a", "focused": True}]},
])
async def test_unconfirmed_uid_never_falls_back_to_matching_title(desktop, snapshot):
    observer = desktop._screen_observer
    observer.bring_to_foreground.return_value = {
        "success": True, "window": "Editor A", "window_uid": "a",
    }
    observer.get_windows.return_value = snapshot
    desktop.get_active_window = AsyncMock(return_value={
        "found": True, "window": {"title": "Editor A"},
    })
    result = await desktop.activate_window(title="Editor")
    assert result["success"] is False
    desktop.get_active_window.assert_not_awaited()
    observer.bring_to_foreground.assert_awaited_once()
    desktop._ps.assert_not_awaited()
