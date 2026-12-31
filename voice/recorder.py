"""Push-to-talk recording and local transcription.

``Recorder`` owns a bounded buffer of 16 kHz mono frames and hands them to a ``Recognizer``. The
recognizer is an interface, so the real engines (Sherpa-ONNX, Vosk) and the tests' fake share one code
path. Nothing here touches the network: audio stays in memory and is dropped when the turn ends.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

RATE = 16_000
CHANNELS = 1


class Recognizer(Protocol):
    """What the recorder needs from an engine. Implementations may block; callers use a thread."""

    def feed(self, frames: bytes) -> None:
        """Hand over the next chunk of 16 kHz mono PCM."""

    def result(self, final: bool) -> str:
        """The best text so far, or the final text when *final* is true."""


@dataclass
class Turn:
    """One completed listening turn."""

    text: str
    seconds: float
    reason: str          # "stopped", "silence", "max", "cancelled"


class Recorder:
    """A single push-to-talk turn.

    Audio lands in a buffer capped at ``max_seconds``, so a long talk cannot grow without bound.
    Recognition runs on a worker thread; ``done`` resolves on the event loop when the turn finishes.
    """

    def __init__(self, recognizer: Recognizer, max_seconds: float = 60.0,
                 silence_seconds: float = 1.5, on_partial: Callable[[str], None] | None = None,
                 on_state: Callable[[str], None] | None = None):
        self._recognizer = recognizer
        self.max_seconds = float(max_seconds)
        self.silence_seconds = float(silence_seconds)
        self._on_partial = on_partial
        self._on_state = on_state
        self._frames = bytearray()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._started = threading.Event()
        self._received = 0
        self._cancelled = False
        self._done: asyncio.Future[Turn] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._peak = 0.0
        # Monotonic clock reading of the last frame loud enough to count as speech; None until one.
        self._loud_at: float | None = None
        self._result: Turn | None = None

    @property
    def done(self) -> asyncio.Future[Turn]:
        """A future bound to the event loop of whoever starts the turn.

        Built on first access rather than in __init__, so a Recorder can be constructed before the loop
        exists (a test, or module import time).
        """
        if self._done is None:
            self._done = asyncio.get_running_loop().create_future()
        return self._done

    # -- state signals ----------------------------------------------------
    def _say(self, state: str) -> None:
        if self._on_state is not None:
            try:
                self._on_state(state)
            except Exception:
                pass

    def start(self) -> None:
        """Begin capturing. Safe to call once per Recorder."""
        with self._lock:
            self._frames.clear()
            self._received = 0
            self._peak = 0.0
            self._loud_at = None
            self._cancelled = False
        self._stop.clear()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:      # started from a thread with no loop (defensive)
            self._loop = None
        self._started.set()
        self._say("listening")
        # The turn's future is bound here, on the loop that started it, before the worker can finish:
        # a turn can end between the first check and this line (max_seconds, a broken engine). With no
        # loop, the worker hands its result over instead of failing to report the turn.
        try:
            asyncio.get_running_loop()
            self.done
        except RuntimeError:
            pass
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Finish the turn early (a second press, Escape, or the caller's timeout)."""
        self._stop.set()

    def cancel(self) -> None:
        """Throw the turn away: no text is reported."""
        self._cancelled = True
        self._stop.set()

    # -- audio ------------------------------------------------------------
    def push(self, frames: bytes) -> None:
        """Append captured frames. Called from the capture callback, so it must be quick."""
        with self._lock:
            if self._stop.is_set():
                return
            remaining = int(self.max_seconds * RATE) * 2 * CHANNELS - self._received
            frames = frames[:remaining]
            self._frames += frames
            self._received += len(frames)
            loud = _peak(frames)
            if loud >= 0.02:
                self._peak = max(self._peak, loud)
                # Wall-clock position of the last speech, not a buffer offset: the buffer stops growing
                # once no more frames arrive, so an offset would read as zero quiet time forever.
                self._loud_at = time.monotonic()

    # -- worker -----------------------------------------------------------
    def _run(self) -> None:
        """Poll the buffer on a worker thread so the event loop never waits on audio.

        Silence is measured from how long ago the buffer last held sound, not from the callbacks: a
        device that delivers no frames at all during a pause would otherwise never end the turn.
        """
        deadline = time.monotonic() + self.max_seconds
        last_text = ""
        while True:
            now = time.monotonic()
            if self._cancelled:
                self._finish(Turn("", 0.0, "cancelled"))
                return
            if self._stop.is_set():
                reason = "stopped"
            elif now >= deadline or self._length() >= self.max_seconds:
                reason = "max"
            elif self._loud_at is not None and now - self._loud_at >= self.silence_seconds:
                reason = "silence"
            else:
                reason = None
            # Close input before draining so a stop cannot lose the last callback.
            if reason:
                self._stop.set()
            chunk = self._take_new()
            if chunk:
                try:
                    self._recognizer.feed(chunk)
                except Exception as error:
                    self._finish(Turn("", self._length(), "error"), error=str(error))
                    return
            if reason:
                self._finish(Turn(self._safe_result(True), self._length(), reason))
                return
            text = self._safe_result(final=False)
            if text != last_text:
                last_text = text
                self._emit(text)
            self._stop.wait(0.05)

    def _take_new(self) -> bytes:
        with self._lock:
            chunk = bytes(self._frames)
            self._frames.clear()
        return chunk

    def _safe_result(self, final: bool) -> str:
        try:
            return self._recognizer.result(final).strip()
        except Exception:      # noqa: BLE001 - a broken engine yields an empty turn, not a crash
            return ""

    def _length(self) -> float:
        return self._received / (RATE * 2 * CHANNELS)

    def _emit(self, text: str) -> None:
        if self._on_partial is not None and text:
            try:
                self._on_partial(text)
            except Exception:
                pass



    def _finish(self, turn: Turn, error: str | None = None) -> None:
        self._stop.set()
        if self._cancelled:
            turn = Turn("", 0.0, "cancelled")
        if error is not None:
            turn = Turn("", self._length(), "error")
        close = getattr(self._recognizer, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                turn = Turn("", self._length(), "error")
        with self._lock:
            self._frames.clear()
            if self._cancelled:
                self._received = 0
        future = self._done
        if future is None or future.done():
            # Started outside an event loop (a direct test, or a capture callback): no one is waiting,
            # so keep the result here rather than failing to report the turn at all.
            self._result = turn
            self._say("idle")
            return
        loop = self._loop or future.get_loop()

        def resolve():
            if not future.done():
                future.set_result(turn)

        loop.call_soon_threadsafe(resolve)
        self._say("idle")


def _peak(frames: bytes) -> float:
    """The largest sample magnitude in a little-endian 16-bit mono buffer, 0..1."""
    count = len(frames) // 2
    if not count:
        return 0.0
    peak = 0
    for index in range(0, len(frames), 2):
        value = frames[index] | (frames[index + 1] << 8)
        if value >= 0x8000:
            value -= 0x10000
        magnitude = abs(value)
        if magnitude > peak:
            peak = magnitude
    return peak / 32768.0


def tone_frames(seconds: float = 0.06, frequency: float = 880.0) -> bytes:
    """A short start/stop tone, so a user working in another window hears the sign."""
    total = int(RATE * seconds)
    out = bytearray(total * 2)
    for index in range(total):
        fade = 1.0 - index / total
        sample = int(12000 * fade * math.sin(2 * math.pi * frequency * index / RATE))
        out[index * 2] = sample & 0xFF
        out[index * 2 + 1] = (sample >> 8) & 0xFF
    return bytes(out)
