"""
pictures — the picture budget and the change-only screen.

A step can send at most ``MAX_PICTURES_PER_STEP`` pictures to the model. ``PictureBatch`` counts what a
step has sent; ``picture_changed`` says whether the screen is worth sending, by comparing the sha256 of
the new screenshot with the last one the model saw. A blank screenshot is never sent.

Both are pure: no agent, no backend, no I/O, so the tests drive them directly.
"""

from __future__ import annotations

import hashlib

# How many pictures one step may send. Five: enough to see a change over a step, few enough that a
# step's context cannot grow without bound.
MAX_PICTURES_PER_STEP = 5


class PictureBatch:
    """What one step has sent. A new step makes a new batch."""

    def __init__(self, limit: int = MAX_PICTURES_PER_STEP):
        self._limit = max(0, int(limit))
        self._taken = 0

    def take(self, tag: str = "") -> bool:
        """Count one picture. False when the step is at its limit, so the caller sends nothing."""
        if self._taken >= self._limit:
            return False
        self._taken += 1
        return True

    def taken(self) -> int:
        return self._taken

    def left(self) -> int:
        return self._limit - self._taken


def picture_changed(last_hash: str | None, payload: bytes) -> bool:
    """True when *payload* is a screenshot the model has not seen.

    A blank payload is never a picture. A payload whose sha256 equals the last one sent is the same
    screen, so it is not sent again.
    """
    if not payload:
        return False
    digest = hashlib.sha256(payload).hexdigest()
    return last_hash is None or digest != last_hash


def picture_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()
