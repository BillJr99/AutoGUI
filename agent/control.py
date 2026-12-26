"""
agent.control — pause, resume, stop, redirect, and the Esc-twice hand-over.

One small state machine the loop reads at a checkpoint (between steps, and before a risky call). It
holds requests, not actions: ``PAUSE`` does not kill the running tool call, it makes the loop stop
after the step it is in. ``REDIRECT`` holds the next user message's instruction, which the loop takes
once and clears. Two Esc presses inside the window hand the session over: a ``hand_over`` event, then
the agent stops.

The TUI is the surface; this module has no UI, no agent reference and no I/O, so the tests drive it
directly.
"""

from __future__ import annotations

import time
from enum import Enum


class ControlRequest(str, Enum):
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    REDIRECT = "redirect"


class ControlState:
    """The lane's control state. ``checkpoint()`` is what the loop calls at a safe point."""

    def __init__(self, esc_window_s: float = 1.5):
        self._running = True
        self._paused = False
        self._stopped = False
        self._redirect: str | None = None
        self._hand_over = False
        self._esc_window = esc_window_s
        self._last_esc: float | None = None
        self._now: float | None = None  # test hook: override the clock
        # Set on STOP: the loop denies every waiting approval, so nothing a person had not answered
        # runs after a stop.
        self.on_stop = False

    # -- clock -------------------------------------------------------------
    def _clock(self) -> float:
        return self._now if self._now is not None else time.monotonic()

    # -- state -------------------------------------------------------------
    def is_running(self) -> bool:
        return self._running and not self._paused and not self._stopped and not self._hand_over

    def is_paused(self) -> bool:
        return self._paused

    def is_stopped(self) -> bool:
        return self._stopped

    def is_hand_over(self) -> bool:
        return self._hand_over

    def redirect_pending(self) -> str | None:
        """The instruction a redirect left, still untaken."""
        return self._redirect

    def take_redirect(self) -> str | None:
        """The instruction, once. A redirect is one message, not a mode."""
        instruction, self._redirect = self._redirect, None
        return instruction

    # -- requests ----------------------------------------------------------
    def request(self, request: ControlRequest, instruction: str | None = None) -> None:
        """Record a request. ``stop`` is terminal; ``resume`` cannot undo it."""
        if request == ControlRequest.STOP:
            self._stopped = True
            self._paused = False
            self._hand_over = False
            self.on_stop = True
            return
        if request == ControlRequest.PAUSE:
            self._paused = True
            return
        if request == ControlRequest.RESUME:
            self._paused = False
            return
        if request == ControlRequest.REDIRECT:
            if instruction and instruction.strip():
                self._redirect = instruction.strip()

    def checkpoint(self) -> bool:
        """True when the loop should stop after the step it just finished."""
        return not self.is_running()

    # -- Esc ---------------------------------------------------------------
    def esc(self) -> str:
        """One Esc press: ``none`` (ignore), ``pause`` (the first press) or ``hand_over`` (the second)."""
        now = self._clock()
        first = self._last_esc is None or (now - self._last_esc) > self._esc_window
        self._last_esc = now
        if self._hand_over:
            return "hand_over"
        if first:
            return "pause" if self._paused else "none"
        self._hand_over = True
        return "hand_over"
