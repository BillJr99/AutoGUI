"""The microphone adapter, driven through a fake sounddevice so no mic is ever opened.

sounddevice calls used here, read from its docs (not memory):
``https://python-sounddevice.readthedocs.io/en/0.5.2/api/raw-streams.html``
(``RawInputStream`` with plain buffer objects, so no NumPy; ``dtype='int16'``;
``callback(indata, frames, time, status)``) and
``https://python-sounddevice.readthedocs.io/en/0.5.2/api/streams.html``
(the created stream is inactive until ``start()``; ``stop()``/``close()`` end it).
"""

from __future__ import annotations

import sys
import types

import pytest

from voice.microphone import MicrophoneError, open_microphone
from voice.recorder import CHANNELS, RATE


class FakeStream:
    instances: list["FakeStream"] = []
    fail_start = False
    fail_stop = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.callback = kwargs.get("callback")
        self.started = False
        self.stopped = 0
        self.closed = 0
        FakeStream.instances.append(self)

    def start(self):
        self.started = True
        if self.fail_start:
            raise FakeError("no input device")

    def stop(self):
        self.stopped += 1
        if self.fail_stop:
            raise FakeError("device unplugged")

    def close(self):
        self.closed += 1


class FakeError(Exception):
    """Stands in for sounddevice.PortAudioError."""


def install_sounddevice(monkeypatch, **kwargs):
    module = types.ModuleType("sounddevice")
    FakeStream.instances.clear()
    FakeStream.fail_start = kwargs.get("fail_start", False)
    FakeStream.fail_stop = kwargs.get("fail_stop", False)
    module.RawInputStream = FakeStream
    module.PortAudioError = FakeError
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    return module


class Pushed:
    def __init__(self):
        self.pushed = []

    def push(self, frames):
        self.pushed.append(bytes(frames))


def test_opens_at_recorder_format_and_feeds_recorder(monkeypatch):
    install_sounddevice(monkeypatch)
    rec = Pushed()
    close = open_microphone(rec)
    stream = FakeStream.instances[-1]
    assert stream.kwargs["samplerate"] == RATE == 16000
    assert stream.kwargs["channels"] == CHANNELS == 1
    assert stream.kwargs["dtype"] == "int16"
    assert stream.started
    chunk = b"\x01\x00" * 800
    stream.callback(chunk, 800, None, None)
    assert rec.pushed == [chunk]
    close()


def test_close_is_safe_twice_and_callback_after_close_is_ignored(monkeypatch):
    install_sounddevice(monkeypatch)
    rec = Pushed()
    close = open_microphone(rec)
    stream = FakeStream.instances[-1]
    close()
    close()
    assert (stream.stopped, stream.closed) == (1, 1)
    stream.callback(b"\x02\x00" * 800, 800, None, None)
    assert rec.pushed == []


def test_close_survives_a_stop_error(monkeypatch):
    install_sounddevice(monkeypatch, fail_stop=True)
    rec = Pushed()
    close = open_microphone(rec)
    stream = FakeStream.instances[-1]
    close()  # must not raise; the stream still gets closed
    assert stream.closed == 1


def test_missing_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    with pytest.raises(MicrophoneError, match="sounddevice"):
        open_microphone(Pushed())


def test_no_device_leaves_nothing_started(monkeypatch):
    install_sounddevice(monkeypatch)
    FakeStream.fail_start = True
    with pytest.raises(MicrophoneError, match="could not start"):
        open_microphone(Pushed())
    stream = FakeStream.instances[-1]
    assert stream.closed == 1
    assert stream.started


def test_open_failure_is_one_clear_error(monkeypatch):
    install_sounddevice(monkeypatch)

    def refuse(**kwargs):
        raise FakeError("no default input device")

    monkeypatch.setattr(sys.modules["sounddevice"], "RawInputStream", refuse)
    with pytest.raises(MicrophoneError, match="could not open"):
        open_microphone(Pushed())
