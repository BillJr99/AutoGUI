"""Voice input configuration: the schema, its validation and its defaults.

Nothing here records audio or registers a key.  ``load_voice_config`` reads the ``voice`` block,
fills defaults and refuses anything that is not exactly the documented shape, so a typo fails at start
with a line naming the key rather than later as an unexplained failure.
"""

from __future__ import annotations

import re
from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "hotkey": "ctrl+shift+a",
    "engine": "sherpa-onnx",
    "model_dir": None,
    "language": "en",
    "max_seconds": 60,
    "mode": "press",
    "submit": "show",
    "sound": True,
}

ENGINES = ("sherpa-onnx", "vosk")
MODES = ("press", "hold")
SUBMITS = ("send", "show")

_ALIASES = {
    "control": "ctrl",
    "option": "alt",
    "command": "cmd",
    "meta": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "super": "cmd",
}
_MODIFIERS = ("ctrl", "shift", "alt", "cmd")
# A hotkey is one to three modifiers and exactly one key: ctrl+shift+a, alt+f12, ctrl+space.
_HOTKEY = re.compile(
    r"^(?P<mods>(?:(?:" + "|".join(sorted(_MODIFIERS)) + r")\+)+)"
    r"(?P<key>[a-z0-9]|f(?:[1-9]|1[0-2])|space|tab|enter|esc|escape|up|down|left|right)"
    r"$",
    re.I,
)


def normalize_hotkey(raw: str) -> str:
    """Lowercase a chord, fold modifier aliases and drop empty pieces.

    Aliases are folded first so ``ctrl+control+a`` is one repeated modifier and is refused rather than
    counted as two distinct ones.
    """
    parts = []
    for part in raw.split("+"):
        part = part.strip().lower()
        if part:
            parts.append(_ALIASES.get(part, part))
    return "+".join(parts)


def validate_hotkey(raw: Any) -> str | None:
    """A normalized chord, or None when the config says "no hotkey".

    Raises ValueError when the string looks like a chord but is not one: no modifier, a bare modifier, or
    more than one non-modifier key.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("voice.hotkey must be a string or null")
    text = raw.strip()
    if not text:
        raise ValueError("voice.hotkey is empty; use null to disable it")
    if len(text.split("+")) > 4:
        raise ValueError(f"voice.hotkey has too many parts: {raw!r}")
    normalized = normalize_hotkey(text)
    match = _HOTKEY.match(normalized)
    if not match:
        raise ValueError(
            f"voice.hotkey {raw!r} is not one key with at least one modifier "
            "(for example ctrl+shift+a, alt+f12, ctrl+space); a bare key or a lone modifier will not do"
        )
    mods = [part for part in match.group("mods").split("+") if part]
    if len(mods) > 3:
        raise ValueError(f"voice.hotkey {raw!r} stacks more than three modifiers")
    if len(set(mods)) != len(mods):
        raise ValueError(f"voice.hotkey {raw!r} repeats a modifier")
    return normalized


def load_voice_config(config: dict) -> dict:
    """The ``voice`` block with defaults filled in, validated.

    Unknown keys are refused, matching the rest of the config, so a renamed option cannot sit ignored.
    """
    raw = (config or {}).get("voice", {})
    if not isinstance(raw, dict):
        raise ValueError("voice must be an object in config.json")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ValueError(
            "unknown voice setting(s): " + ", ".join(unknown)
            + "; known settings are " + ", ".join(sorted(DEFAULTS))
        )

    loaded = dict(DEFAULTS)
    loaded.update({key: value for key, value in raw.items()})

    if not isinstance(loaded["enabled"], bool):
        raise ValueError("voice.enabled must be true or false")
    loaded["hotkey"] = validate_hotkey(loaded["hotkey"])
    loaded["engine"] = str(loaded["engine"]).strip().lower()
    if loaded["engine"] not in ENGINES:
        raise ValueError(
            f"voice.engine must be one of {', '.join(ENGINES)}; got {loaded['engine']!r}"
        )
    loaded["mode"] = str(loaded["mode"]).strip().lower()
    if loaded["mode"] not in MODES:
        raise ValueError(f"voice.mode must be one of {', '.join(MODES)}; got {loaded['mode']!r}")
    loaded["submit"] = str(loaded["submit"]).strip().lower()
    if loaded["submit"] not in SUBMITS:
        raise ValueError(f"voice.submit must be one of {', '.join(SUBMITS)}; got {loaded['submit']!r}")
    seconds = loaded["max_seconds"]
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError("voice.max_seconds must be a number")
    if not 5 <= seconds <= 300:
        raise ValueError(f"voice.max_seconds must be between 5 and 300; got {seconds:g}")
    loaded["max_seconds"] = seconds
    if loaded["model_dir"] is not None and not isinstance(loaded["model_dir"], str):
        raise ValueError("voice.model_dir must be a path string or null")
    if not isinstance(loaded["language"], str) or not loaded["language"].strip():
        raise ValueError("voice.language must be a non-empty string (for example en)")
    loaded["language"] = loaded["language"].strip()
    if not isinstance(loaded["sound"], bool):
        raise ValueError("voice.sound must be true or false")
    return loaded
