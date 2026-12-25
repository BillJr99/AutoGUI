"""
perception — the one reader of OS Screen Observer's screen description.

``describe(oso, ...)`` fetches the description, the sketch and the accessibility structure in parallel,
depth-trims the tree to its budget, caps the whole bundle, and returns the shape the model sees:
``description``, ``sketch``, ``tree_text``, ``depth_used``, ``truncated``, ``scope``. It returns None
when OSO is disabled or unreachable, so a caller skips the injection silently.

It replaces the assembly that used to live in ``backends/base.py`` (which returned a differently
shaped dict built from the same endpoints) and the trimming in ``oso_text.py``: one reader, one shape.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from oso_text import trim_tree

logger = logging.getLogger(__name__)


async def describe(
    oso: Any,
    *,
    window_index: int | None = None,
    include_sketch: bool = True,
    include_tree: bool = True,
    tree_start_depth: int = 6,
    tree_min_depth: int = 1,
    tree_max_chars: int = 4000,
    max_chars: int = 6000,
) -> dict | None:
    """The screen as the model sees it, or None when there is nothing to describe."""
    if oso is None or not getattr(oso, "enabled", False):
        return None

    sketch_task = oso.get_sketch(window_index=window_index) if include_sketch else _none()
    tree_task = oso.get_structure(window_index=window_index) if include_tree else _none()
    description, sketch, structure = await asyncio.gather(
        oso.get_description(window_index=window_index), sketch_task, tree_task
    )

    # All three empty is OSO being down, not a blank screen: the caller skips the injection.
    if description is None and sketch is None and structure is None:
        return None

    desc_text = _text_of(description, "description", "text", "summary")
    sketch_text = _text_of(sketch, "sketch", "text")

    tree_text = ""
    depth_used = 0
    tree_truncated = False
    if structure:
        tree = structure.get("tree") or structure
        trimmed = trim_tree(
            tree,
            start_depth=tree_start_depth,
            min_depth=tree_min_depth,
            max_chars=tree_max_chars,
        )
        tree_text = trimmed["text"]
        depth_used = trimmed["depth_used"]
        tree_truncated = trimmed["truncated"]

    # Combined cap: the tree goes first, then the sketch, then the description's tail, so the
    # description always keeps its beginning.
    over = len(desc_text) + len(sketch_text) + len(tree_text) - max_chars
    if over > 0:
        cut = min(len(tree_text), over)
        if cut:
            tree_text = tree_text[: len(tree_text) - cut]
            tree_text += "\n… (truncated)"
            tree_truncated = True
            over -= cut
        cut = min(len(sketch_text), over)
        if cut:
            sketch_text = sketch_text[: len(sketch_text) - cut]
            over -= cut
        if over > 0:
            desc_text = desc_text[: max(0, len(desc_text) - over)]

    return {
        "description": desc_text,
        "sketch": sketch_text,
        "tree_text": tree_text,
        "depth_used": depth_used,
        "truncated": tree_truncated,
        "scope": "active_window" if window_index is not None else "screen",
    }


def _text_of(payload: Any, *keys: str) -> str:
    """The first prose field of an OSO payload, as text."""
    if not payload:
        return ""
    if isinstance(payload, str):
        return payload
    for key in keys:
        value = payload.get(key)
        if value:
            return str(value)
    return ""


async def _none():
    return None
