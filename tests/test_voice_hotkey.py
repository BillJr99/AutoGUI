"""The hotkey adapter, driven through a fake pynput so no key is ever really read.

Every case in ``docs/voice-design.md``'s hotkey section has a test here: toggle and hold, the second
press, key auto-repeat, unregister while held, unrelated keys, the default and a user chord, and the
three ways registration must fail clearly with nothing registered (Wayland, missing package, missing
permission).
"""

import enum
import sys
import types

import pytest

from voice.hotkey import DEFAULT_CHORD, HotkeyUnavailable, register_hotkey


class Key(enum.Enum):
    """The pynput Key members this file needs; values are the names chords use."""

    ctrl = "ctrl"
    shift = "shift"
    alt = "alt"
    cmd = "cmd"
    space = "space"
    enter = "enter"
    tab = "tab"
    esc = "esc"
    f1 = "f1"
    up = "up"
    down = "down"
    left = "left"
    right = "right"
    # Left and right variants exist so canonical() has something to normalise.
    ctrl_l = "ctrl_l"
    shift_l = "shift_l"


class KeyCode:
    """A pynput KeyCode: a character, or a virtual key with no character."""

    def __init__(self, char=None, vk=None):
        self.char = char
        self.vk = vk

    @classmethod
    def from_char(cls, char):
        return cls(char=char)

    def __repr__(self):
        return f"KeyCode(char={self.char!r}, vk={self.vk!r})"


class FakeListener:
    """Records callbacks and plays back press/release events, like a real pynput Listener thread."""

    instances: list["FakeListener"] = []

    def __init__(self, on_press=None, on_release=None, trusted=True, start_error=None, **_kwargs):
        self.on_press = on_press
        self.on_release = on_release
        self.IS_TRUSTED = trusted
        self.start_error = start_error
        self.started = False
        self.stopped = False
        FakeListener.instances.append(self)

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def wait(self):
        pass

    def stop(self):
        self.stopped = True

    def canonical(self, key):
        if key is Key.ctrl_l:
            return Key.ctrl
        if key is Key.shift_l:
            return Key.shift
        return key

    # Test-side playback, the way the listener thread would call the callbacks.
    def press(self, key):
        self.on_press(key)

    def release(self, key):
        self.on_release(key)


@pytest.fixture
def keyboard(monkeypatch):
    """Install a fake pynput.keyboard and clear session variables that would refuse Wayland."""
    module = types.ModuleType("pynput.keyboard")
    module.Key = Key
    module.KeyCode = KeyCode
    module.Listener = FakeListener
    package = types.ModuleType("pynput")
    package.keyboard = module
    monkeypatch.setitem(sys.modules, "pynput", package)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", module)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    FakeListener.instances.clear()
    return module


class Recorder:
    """Counts callback runs, so a test can assert exactly once."""

    def __init__(self):
        self.starts = 0
        self.stops = 0

    def on_start(self):
        self.starts += 1

    def on_stop(self):
        self.stops += 1


def chord_keys(chord):
    """The pynput events for each piece of a chord, in press order."""
    table = {
        "ctrl": Key.ctrl,
        "shift": Key.shift,
        "alt": Key.alt,
        "cmd": Key.cmd,
        "space": Key.space,
        "enter": Key.enter,
        "tab": Key.tab,
        "esc": Key.esc,
        "f1": Key.f1,
        "up": Key.up,
        "down": Key.down,
        "left": Key.left,
        "right": Key.right,
    }
    events = []
    for part in chord.split("+"):
        events.append(table.get(part) or KeyCode.from_char(part))
    return events


def press_chord(listener, chord):
    for event in chord_keys(chord):
        listener.press(event)


def release_chord(listener, chord):
    for event in reversed(chord_keys(chord)):
        listener.release(event)


def test_default_chord_is_ctrl_shift_a(keyboard):
    rec = Recorder()
    unregister = register_hotkey(None, "toggle", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, DEFAULT_CHORD)
    assert rec.starts == 1
    unregister()


def test_user_chord_wins_over_the_default(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+b", "toggle", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, DEFAULT_CHORD)          # the default chord does nothing
    assert rec.starts == 0
    press_chord(listener, "ctrl+shift+b")
    assert rec.starts == 1
    unregister()


def test_toggle_second_press_stops(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "toggle", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, "ctrl+shift+a")
    assert (rec.starts, rec.stops) == (1, 0)
    release_chord(listener, "ctrl+shift+a")
    press_chord(listener, "ctrl+shift+a")
    assert (rec.starts, rec.stops) == (1, 1)
    release_chord(listener, "ctrl+shift+a")
    unregister()


def test_each_press_reaches_the_app_after_an_automatic_stop(keyboard):
    """The next press still reaches the app after silence ends a recording."""
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "press", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, "ctrl+shift+a")
    release_chord(listener, "ctrl+shift+a")
    press_chord(listener, "ctrl+shift+a")
    assert (rec.starts, rec.stops) == (2, 0)
    unregister()


def test_key_repeat_does_not_start_twice(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "hold", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    events = chord_keys("ctrl+shift+a")
    for event in events:
        listener.press(event)
    for _ in range(20):                            # holding the chord repeats the last key
        listener.press(events[-1])
    assert rec.starts == 1
    release_chord(listener, "ctrl+shift+a")
    assert rec.stops == 1
    unregister()


def test_hold_release_calls_stop_once(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "hold", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, "ctrl+shift+a")
    assert (rec.starts, rec.stops) == (1, 0)
    listener.release(Key.shift)                   # the chord breaks before the rest go up
    assert rec.stops == 1
    release_chord(listener, "ctrl+shift+a")
    assert rec.stops == 1
    unregister()


def test_unregister_while_held_calls_stop_once(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "hold", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    press_chord(listener, "ctrl+shift+a")
    assert rec.starts == 1
    unregister()
    assert rec.stops == 1
    assert listener.stopped
    release_chord(listener, "ctrl+shift+a")        # nothing left to report
    assert rec.stops == 1
    unregister()                                   # idempotent
    assert rec.stops == 1


def test_unregister_while_idle_calls_nothing(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "toggle", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    unregister()
    assert (rec.starts, rec.stops) == (0, 0)
    assert listener.stopped
    press_chord(listener, "ctrl+shift+a")
    assert rec.starts == 0


def test_other_keys_are_never_stored_or_counted(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "hold", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    for _ in range(3):
        listener.press(KeyCode.from_char("z"))
        listener.release(KeyCode.from_char("z"))
    press_chord(listener, "ctrl+shift+a")
    assert rec.starts == 1
    listener.press(KeyCode.from_char("q"))         # a stranger's key mid-turn changes nothing
    listener.release(KeyCode.from_char("q"))
    assert rec.stops == 0
    release_chord(listener, "ctrl+shift+a")
    assert rec.stops == 1
    unregister()


def test_left_modifiers_are_normalised_by_canonical(keyboard):
    rec = Recorder()
    unregister = register_hotkey("ctrl+shift+a", "hold", rec.on_start, rec.on_stop)
    listener = FakeListener.instances[-1]
    listener.press(Key.ctrl_l)
    listener.press(Key.shift_l)
    listener.press(KeyCode.from_char("A"))
    assert rec.starts == 1
    release_chord(listener, "ctrl+shift+a")
    assert rec.stops == 1
    unregister()


def test_bare_key_and_lone_modifier_are_refused(keyboard):
    with pytest.raises(ValueError):
        register_hotkey("a", "toggle", lambda: None, lambda: None)
    with pytest.raises(ValueError):
        register_hotkey("ctrl", "toggle", lambda: None, lambda: None)
    assert FakeListener.instances == []


def test_wayland_reports_one_error_and_registers_nothing(keyboard, monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    with pytest.raises(HotkeyUnavailable) as details:
        register_hotkey("ctrl+shift+a", "toggle", lambda: None, lambda: None)
    assert "Wayland" in str(details.value)
    assert FakeListener.instances == []


def test_missing_package_reports_one_error_and_registers_nothing(keyboard, monkeypatch):
    monkeypatch.setitem(sys.modules, "pynput", None)   # an import halted by None raises ImportError
    with pytest.raises(HotkeyUnavailable) as details:
        register_hotkey("ctrl+shift+a", "toggle", lambda: None, lambda: None)
    assert "pynput" in str(details.value)
    assert FakeListener.instances == []


def test_missing_x_connection_names_the_display_not_the_package(monkeypatch):
    """The xorg backend fails at import time when there is no X server."""
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pynput":
            raise ImportError("failed to acquire X connection: DisplayNotFoundError")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(HotkeyUnavailable) as details:
        register_hotkey("ctrl+shift+a", "toggle", lambda: None, lambda: None)
    assert "$DISPLAY" in str(details.value)
    assert "not installed" not in str(details.value)


def test_permission_failure_reports_one_error_and_registers_nothing(keyboard):
    FakeListener.instances.clear()

    class DeniedListener(FakeListener):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, start_error=PermissionError("access for assistive devices"), **kwargs)

    keyboard.Listener = DeniedListener
    with pytest.raises(HotkeyUnavailable) as details:
        register_hotkey("ctrl+shift+a", "toggle", lambda: None, lambda: None)
    assert "could not register" in str(details.value)
    assert all(listener.stopped for listener in FakeListener.instances)


def test_macos_without_assistive_access_reports_one_error(keyboard):
    FakeListener.instances.clear()
    keyboard.Listener = lambda **kwargs: FakeListener(trusted=False, **kwargs)
    with pytest.raises(HotkeyUnavailable) as details:
        register_hotkey("ctrl+shift+a", "toggle", lambda: None, lambda: None)
    assert "assistive" in str(details.value)

def test_unknown_mode_lists_all_adapter_modes(keyboard):
    with pytest.raises(ValueError, match="press, hold or toggle"):
        register_hotkey("ctrl+space", "invalid", lambda: None, lambda: None)
    assert not FakeListener.instances
