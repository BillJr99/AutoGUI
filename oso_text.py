"""
oso_text.py — Shared helpers for building text observation bundles from
OS Screen Observer responses.

The depth-trimming and serialisation live here (``trim_tree``, ``flatten_tree``); the reader that
fetches the endpoints and assembles the bundle lives in ``perception.py``.  ``build_text_bundle``
remains as an alias for the old callers.
"""

from __future__ import annotations

from typing import Any


def flatten_tree(node: dict | None, depth_limit: int) -> str:
    """Serialise an OSO structure tree as an indented role-name listing.

    One element per line, truncated at depth_limit.  Compact format chosen
    over JSON to keep text-LLM context cheap and human-scannable.
    """
    if not node:
        return ""
    lines: list[str] = []

    def walk(n: dict, depth: int) -> None:
        if depth > depth_limit:
            return
        indent = "  " * depth
        role = (n.get("role") or "").strip() or "?"
        name = (n.get("name") or "").strip()
        bounds = n.get("bounds") or {}
        name_part = f'  "{name}"' if name else ""
        if bounds and bounds.get("width") is not None:
            bounds_part = (
                f"  [{int(bounds.get('x', 0))},{int(bounds.get('y', 0))} "
                f"{int(bounds.get('width', 0))}x{int(bounds.get('height', 0))}]"
            )
        else:
            bounds_part = ""
        lines.append(f"{indent}{role}{name_part}{bounds_part}")
        for child in n.get("children") or []:
            walk(child, depth + 1)

    walk(node, 0)
    return "\n".join(lines)


def trim_tree(
    tree: dict | None,
    *,
    start_depth: int,
    min_depth: int,
    max_chars: int,
) -> dict:
    """Serialise tree, lowering depth until output fits under max_chars.

    Returns {text, depth_used, truncated}.  Hard-truncates at min_depth
    when even that exceeds the budget.
    """
    if not tree:
        return {"text": "", "depth_used": 0, "truncated": False}
    depth = max(min_depth, start_depth)
    text = ""
    while depth >= min_depth:
        text = flatten_tree(tree, depth)
        if len(text) <= max_chars:
            return {"text": text, "depth_used": depth, "truncated": False}
        depth -= 1
    # min_depth still too big — hard-truncate.
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n… (truncated at {max_chars} chars)"
        return {"text": text, "depth_used": min_depth, "truncated": True}
    return {"text": text, "depth_used": min_depth, "truncated": False}


async def build_text_bundle(
    oso: Any,
    *,
    window_index: int | None,
    include_sketch: bool,
    include_tree: bool,
    tree_start_depth: int,
    tree_min_depth: int,
    tree_max_chars: int,
    max_chars: int,
) -> dict | None:
    """Deprecated alias for ``perception.describe``.

    The reader moved to ``perception.py``: one reader for the tool and the
    injected bundle.  This stays so an old caller keeps working, and it
    delegates rather than assembling a second shape.
    """
    from perception import describe
    return await describe(
        oso,
        window_index=window_index,
        include_sketch=include_sketch,
        include_tree=include_tree,
        tree_start_depth=tree_start_depth,
        tree_min_depth=tree_min_depth,
        tree_max_chars=tree_max_chars,
        max_chars=max_chars,
    )


async def _none():
    return None
