"""Listen for the configured voice chord. Retain only keys that belong to it."""

from __future__ import annotations

import os
import threading
from typing import Callable

from voice.config import DEFAULTS, validate_hotkey

DEFAULT_CHORD = DEFAULTS["hotkey"]
DEFAULT_MODE = DEFAULTS["mode"]
MODE_HOLD = "hold"


class HotkeyUnavailable(RuntimeError):
    """The desktop cannot register this shortcut."""


def _check_session():
    session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    if session == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        raise HotkeyUnavailable("Global shortcuts are unavailable in this Wayland session.")


def _load_keyboard():
    """Import ``pynput.keyboard`` or explain, once, that the optional package is missing."""
    try:
        from pynput import keyboard
    except ImportError as error:
        if "X connection" in str(error) or "DISPLAY" in str(error):
            raise HotkeyUnavailable("Cannot connect to the X server. Check $DISPLAY.") from error
        raise HotkeyUnavailable(
            "the optional 'pynput' package is not installed; "
            "install pynput to use the voice hotkey"
        ) from error
    return keyboard


def _key_name(key, key_enum) -> str | None:
    """The name a chord entry uses, or None when *key* is not one we can name.

    ``pynput`` hands the listener a ``Key`` member, a ``KeyCode`` or None.  Only the shape matters here;
    the name is compared against the chord, never stored beyond the keys already in it.
    """
    if key is None:
        return None
    if isinstance(key, key_enum):
        return key.name
    char = getattr(key, "char", None)
    if char:
        return str(char).lower()
    vk = getattr(key, "vk", None)
    return f"vk:{vk}" if vk is not None else None


def _call(callback: Callable[[], None]) -> None:
    """Run a user callback without letting a failure kill the listener thread."""
    try:
        callback()
    except Exception:  # noqa: BLE001 - a broken turn must not stop future presses
        pass


def _await_ready(listener, timeout: float = 5.0) -> None:
    """Wait for pynput to mark the listener ready, with a ceiling so a dead backend cannot hang us.

    ``wait()`` blocks on a condition the listener sets once it is live.  If the platform backend dies
    first, that condition is never set, so the wait runs on a daemon thread and is abandoned.
    """
    waiter = threading.Thread(target=listener.wait, daemon=True)
    waiter.start()
    waiter.join(timeout)
    if waiter.is_alive():
        try:
            listener.stop()
        except Exception:  # noqa: BLE001 - already dead
            pass
        raise HotkeyUnavailable(
            f"the keyboard listener did not become ready within {timeout:g}s"
        )


def register_hotkey(
    chord: str | None = None,
    mode: str = DEFAULT_MODE,
    on_start: Callable[[], None] | None = None,
    on_stop: Callable[[], None] | None = None,
):
    """Return an unregister callback. In press mode the app owns the toggle state."""
    normalized = validate_hotkey(DEFAULT_CHORD if chord is None else chord)
    if normalized is None:
        raise ValueError("A shortcut is required")
    wanted = set(normalized.replace("escape", "esc").split("+"))
    if mode not in ("press", "hold", "toggle"):
        raise ValueError("Shortcut mode must be press, hold or toggle")
    if on_start is None or on_stop is None:
        raise TypeError("register_hotkey needs on_start and on_stop callbacks")

    _check_session()
    keyboard = _load_keyboard()

    key_enum = keyboard.Key
    lock = threading.Lock()
    down: set[str] = set()       # only names from `wanted`; nothing else is ever stored
    state = {"active": False, "closed": False}
    listener_box: dict = {}

    def on_press(key) -> None:
        name = _key_name(listener_box["listener"].canonical(key), key_enum)
        if name is None or name not in wanted:
            return
        with lock:
            if state["closed"] or name in down:
                return               # a repeated key event while it is already down
            down.add(name)
            if down != wanted:
                return
            if mode == "press":
                # The recorder can also stop on silence, Escape or a device failure.
                _call(on_start)
            elif mode == MODE_HOLD:
                if not state["active"]:
                    state["active"] = True
                    _call(on_start)
            elif not state["active"]:
                state["active"] = True
                _call(on_start)
            else:
                state["active"] = False
                _call(on_stop)

    def on_release(key) -> None:
        name = _key_name(listener_box["listener"].canonical(key), key_enum)
        if name is None or name not in wanted:
            return
        with lock:
            if state["closed"]:
                return
            down.discard(name)
            if mode != MODE_HOLD:
                return               # a toggle turn ends on the next press, not on release
            if down == wanted or not state["active"]:
                return
            state["active"] = False
            _call(on_stop)

    def unregister() -> None:
        with lock:
            if state["closed"]:
                return
            state["closed"] = True
            was_active = state["active"]
            state["active"] = False
            down.clear()
        try:
            listener.stop()
        except Exception:  # noqa: BLE001 - an already dead listener is fine
            pass
        if was_active:
            _call(on_stop)

    listener = keyboard.Listener(on_press=on_press, on_release=on_release)
    listener_box["listener"] = listener
    try:
        listener.start()
        _await_ready(listener)
        if getattr(listener, "IS_TRUSTED", True) is False:
            raise PermissionError("access for assistive devices is not granted")
    except Exception as error:
        try:
            listener.stop()
        except Exception:  # noqa: BLE001 - nothing was registered successfully
            pass
        raise HotkeyUnavailable(
            f"could not register the shortcut: {error}"
        ) from error
    return unregister
