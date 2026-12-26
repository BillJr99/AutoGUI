"""
test_perception.py — one reader for the OSO screen description.

``perception.describe(oso, ...)`` is the single reader of OS Screen Observer's description / sketch /
structure endpoints. It returns the bundle the model sees (description, sketch, tree_text, depth_used,
truncated, scope) or None when OSO is unreachable or disabled, so a caller never assembles the fields
itself and the backend's ``describe_screen`` stops being a second, differently-shaped reader.

RED first: ``perception`` did not exist, and ``backends/base.py`` still built its own dict.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import perception  # noqa: E402


class FakeOso:
    """A stand-in for ScreenObserverClient, recording which endpoints were called."""

    def __init__(self, description=None, sketch=None, structure=None, enabled=True):
        self._description = description
        self._sketch = sketch
        self._structure = structure
        self.enabled = enabled
        self.calls: list[tuple[str, dict]] = []

    async def get_description(self, window_index=None):
        self.calls.append(("description", {"window_index": window_index}))
        return self._description

    async def get_sketch(self, window_index=None):
        self.calls.append(("sketch", {"window_index": window_index}))
        return self._sketch

    async def get_structure(self, window_index=None):
        self.calls.append(("structure", {"window_index": window_index}))
        return self._structure


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# One reader
# ---------------------------------------------------------------------------

def test_a_full_bundle_has_every_field():
    oso = FakeOso(
        description={"description": "a window"},
        sketch={"sketch": "+-+"},
        structure={"tree": {"role": "window", "children": [{"role": "button", "name": "OK"}]}},
    )
    bundle = _run(perception.describe(oso, window_index=0))
    assert bundle is not None
    assert bundle["description"] == "a window"
    assert bundle["sketch"] == "+-+"
    assert "window" in bundle["tree_text"] and "button" in bundle["tree_text"]
    assert bundle["scope"] == "active_window"


def test_a_screen_scope_is_labelled():
    oso = FakeOso(description={"description": "whole screen"})
    assert _run(perception.describe(oso, window_index=None))["scope"] == "screen"


def test_a_disabled_observer_returns_none():
    assert _run(perception.describe(FakeOso(enabled=False), window_index=None)) is None


def test_an_unreachable_observer_returns_none():
    """All three endpoints returning None is OSO being down, not an empty screen."""
    assert _run(perception.describe(FakeOso(), window_index=None)) is None


def test_the_tree_is_depth_trimmed_to_its_budget():
    """The depth is lowered until the tree fits; the reader says which depth it settled on."""
    tree = {"role": "root", "children": [
        {"role": "a", "children": [{"role": "b", "children": [{"role": "c"}]}]}
    ]}
    wide = _run(perception.describe(FakeOso(structure={"tree": tree}), include_sketch=False,
                                    tree_start_depth=8, tree_min_depth=1, tree_max_chars=4000))
    narrow = _run(perception.describe(FakeOso(structure={"tree": tree}), include_sketch=False,
                                      tree_start_depth=8, tree_min_depth=1, tree_max_chars=12))
    assert "c" in wide["tree_text"]
    assert "c" not in narrow["tree_text"]
    assert narrow["depth_used"] < wide["depth_used"]
    assert narrow["truncated"] is False  # it fit at a shallower depth


def test_a_tree_that_cannot_fit_at_the_shallowest_depth_is_marked_truncated():
    tree = {"role": "root", "children": [{"role": "a very long role name " * 5}]}
    bundle = _run(perception.describe(FakeOso(structure={"tree": tree}), include_sketch=False,
                                      tree_start_depth=2, tree_min_depth=1, tree_max_chars=8))
    assert bundle["truncated"] is True
    assert "(truncated" in bundle["tree_text"]


def test_the_sketch_is_left_out_when_not_asked_for():
    oso = FakeOso(description={"description": "x"}, sketch={"sketch": "+-+"})
    bundle = _run(perception.describe(oso, include_sketch=False))
    assert bundle["sketch"] == ""
    assert [name for name, _ in oso.calls] == ["description", "structure"]


def test_the_tree_is_left_out_when_not_asked_for():
    oso = FakeOso(description={"description": "x"}, structure={"tree": {"role": "window"}})
    bundle = _run(perception.describe(oso, include_tree=False))
    assert bundle["tree_text"] == ""
    assert [name for name, _ in oso.calls] == ["description", "sketch"]


def test_the_bundle_is_capped_and_the_tree_goes_first():
    tree = {"role": "root", "children": [{"role": "leaf"}] * 200}
    bundle = _run(perception.describe(
        FakeOso(description={"description": "d" * 400}, sketch={"sketch": "s" * 400},
                structure={"tree": tree}),
        tree_max_chars=4000, max_chars=200))
    total = len(bundle["description"]) + len(bundle["sketch"]) + len(bundle["tree_text"])
    assert total <= 200 + len("\n… (truncated)")
    assert len(bundle["tree_text"]) < len(bundle["description"]) + len(bundle["sketch"])


def test_the_backend_tool_uses_the_same_reader():
    """desktop_describe_screen and the injected bundle cannot drift apart."""
    import asyncio

    class Backend:
        def __init__(self, oso):
            self._screen_observer = oso

    import backends.base as base
    method = base.DesktopBackend.describe_screen
    oso = FakeOso(description={"description": "a window"},
                  structure={"tree": {"role": "window"}})
    out = asyncio.run(method(Backend(oso), window_index=0))
    assert out["description"] == "a window"
    assert "tree_text" in out  # the reader's shape, not the raw endpoints'


def test_the_bundle_never_carries_the_raw_endpoints():
    """The reader's output is the model's shape, not OSO's raw payloads."""
    oso = FakeOso(description={"text": "prose"}, sketch={"text": "ascii"},
                  structure={"tree": {"role": "window"}})
    bundle = _run(perception.describe(oso))
    assert set(bundle) == {"description", "sketch", "tree_text", "depth_used", "truncated", "scope"}
    assert bundle["description"] == "prose"
