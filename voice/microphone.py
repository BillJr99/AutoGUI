"""Microphone capture behind the recorder's push interface.

`open_microphone` opens the default input at the recorder's format (16 kHz mono int16) and
returns a callback that closes it. `sounddevice` imports only inside that call, so machines
without it still run everything else. Every failure raises MicrophoneError and leaves no
stream open: a missing package, an unopenable device, or a start failure. Frames go only to
the recorder's ring buffer; nothing is written, logged, or kept here.
"""

from __future__ import annotations

import threading
from typing import Callable

from voice.recorder import CHANNELS, RATE


class MicrophoneError(RuntimeError):
    """The microphone could not be opened, started, or read; nothing is recording."""


def open_microphone(recorder) -> Callable[[], None]:
    """Capture into *recorder* until the returned callback runs.

    The callback is idempotent: calling it twice, or after a stream error, stops and
    closes at most once and never raises. A callback that fires after closing is ignored.
    """
    try:
        import sounddevice as sd
    except ImportError:
        raise MicrophoneError(
            "the 'sounddevice' package is not installed; "
            "install the voice extras to use the microphone"
        ) from None

    state = {"closed": False}
    lock = threading.Lock()

    def on_audio(indata: bytes, frames: int, time, status) -> None:
        with lock:
            if state["closed"]:
                return
        recorder.push(bytes(indata))

    try:
        stream = sd.RawInputStream(
            samplerate=RATE,
            channels=CHANNELS,
            dtype="int16",
            callback=on_audio,
        )
    except Exception as error:
        raise MicrophoneError(
            f"microphone unavailable: could not open an input stream ({error})"
        ) from None
    try:
        stream.start()
    except Exception as error:
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - the open already failed; just don't leak
            pass
        raise MicrophoneError(
            f"microphone unavailable: could not start the stream ({error})"
        ) from None

    def close() -> None:
        with lock:
            if state["closed"]:
                return
            state["closed"] = True
        for step in (stream.stop, stream.close):
            try:
                step()
            except Exception:  # noqa: BLE001 - closing never raises
                pass

    return close
