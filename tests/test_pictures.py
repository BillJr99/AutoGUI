"""
test_pictures.py — the picture budget and the change-only screen.

A step can send at most ``MAX_PICTURES_PER_STEP`` pictures to the model, so a step cannot grow its
context without bound. A picture is sent only when the screen actually changed: the same screenshot
bytes (same sha256) are never sent twice in a step, and the loop says "unchanged" instead of sending a
copy. The tests drive the batch planner and the change gate directly.

RED first: neither existed.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pictures import MAX_PICTURES_PER_STEP, PictureBatch, picture_changed  # noqa: E402


def _screen(tag: str) -> bytes:
    """Deterministic fake screenshot bytes for a tag."""
    return ("screenshot:" + tag).encode()


# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------

def test_the_budget_is_five():
    assert MAX_PICTURES_PER_STEP == 5


def test_a_batch_of_five_is_allowed_and_six_is_not():
    batch = PictureBatch()
    for i in range(MAX_PICTURES_PER_STEP):
        assert batch.take(f"shot-{i}") is True
    assert batch.taken() == MAX_PICTURES_PER_STEP
    assert batch.take("one-too-many") is False


def test_a_batch_is_per_step_and_a_new_batch_starts_empty():
    first = PictureBatch()
    first.take("a")
    assert first.taken() == 1
    second = PictureBatch()
    assert second.taken() == 0
    assert second.take("b") is True


def test_a_batch_counts_only_what_was_taken():
    batch = PictureBatch()
    assert batch.take("a") is True
    assert batch.take("a") is True  # the same tag twice is two pictures
    assert batch.taken() == 2


# ---------------------------------------------------------------------------
# The change gate
# ---------------------------------------------------------------------------

def test_the_first_screen_of_a_step_is_a_change():
    assert picture_changed(None, _screen("a")) is True


def test_the_same_screen_twice_is_not_a_change():
    first = _screen("a")
    assert picture_changed(hashlib.sha256(first).hexdigest(), _screen("a")) is False


def test_a_different_screen_is_a_change():
    assert picture_changed(hashlib.sha256(_screen("a")).hexdigest(), _screen("b")) is True


def test_a_blank_screen_is_not_sent():
    assert picture_changed(None, b"") is False
    assert picture_changed("abc", b"") is False


