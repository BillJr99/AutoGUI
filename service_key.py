"""
service_key.py — the GUI service key: one file, one header, one gate.

Every route of every GUI service (AutoGUI, BetterWebUI, OS Screen Observer) takes the same key: a
single line of 43+ characters from ``secrets.token_urlsafe(32)`` in ``local-keys/service.key`` at the
repository root, mode 0600, gitignored. ``scripts/generate_service_key.py`` makes or checks it.

Lookup order, highest first: ``GUI_SERVICE_KEY`` (the key itself), ``GUI_SERVICE_KEY_FILE`` (a path to a
key file), then this repository's own ``local-keys/service.key``. AutoGUI and BetterWebUI then also try
the OS Screen Observer checkout beside them, so one key serves the whole suite. A server with no key
makes its own at start; nothing starts without one.

The header is ``X-Service-Key``, compared as bytes with ``hmac.compare_digest``. The key is never
logged, printed, put in a URL, an error message, a trace or a fixture.

Limit: the key lives in a file any program running as the same user can read. It stops a browser on
another origin and a caller who cannot read that file; it does not stop the user's own processes.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

HEADER = "X-Service-Key"
COOKIE_NAME = "gui_session"
KEY_RELATIVE = Path("local-keys") / "service.key"
# Named sibling checkouts tried after this repository's own key. Named here, not configured: the
# suite is installed together, and a private repository name never appears in this file.
SIBLING_KEY_DIRS = ("OSScreenObserver",)
SIBLING_KEY_DIRS_BWU = ("OSScreenObserver", "AutoGUI")
COOKIE_TTL_S = 12 * 60 * 60


def repo_root() -> Path:
    """The repository root: the nearest ``.git`` above this file."""
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    return here


def own_key_path(root: Path | None = None) -> Path:
    return (root or repo_root()) / KEY_RELATIVE


def _read(path: Path) -> bytes | None:
    try:
        payload = path.read_bytes()
    except OSError:
        return None
    key = payload.strip()
    return key or None


def load_key(root: Path | None = None, *, siblings: tuple[str, ...] = SIBLING_KEY_DIRS) -> bytes | None:
    """The key to serve with: the environment, then a named file, then this repo, then its siblings."""
    # A whitespace-only value is not a key: it is an unset variable someone padded.
    from_env = (os.environ.get("GUI_SERVICE_KEY") or "").strip()
    if from_env:
        return from_env.encode()
    named = os.environ.get("GUI_SERVICE_KEY_FILE")
    if named:
        found = _read(Path(named).expanduser())
        if found:
            return found
    base = root or repo_root()
    found = _read(own_key_path(base))
    if found:
        return found
    for name in siblings:
        found = _read(base.parent / name / KEY_RELATIVE)
        if found:
            return found
    return None


def make_key() -> bytes:
    return secrets.token_urlsafe(32).encode()


def write_key(path: Path, key: bytes) -> None:
    """Write *key* as one line, mode 0600 from the first byte (the mode is set on the descriptor)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key + b"\n")
    try:
        os.chmod(path, 0o600)
    except OSError as exc:  # Windows and odd filesystems: best effort, and said so
        logger.warning("could not set mode 0600 on %s: %s", path, exc)


def ensure_key(root: Path | None = None, *, siblings: tuple[str, ...] = SIBLING_KEY_DIRS) -> bytes | None:
    """The key to serve with, making this repository's file when nothing else has one."""
    key = load_key(root, siblings=siblings)
    if key is not None:
        return key
    path = own_key_path(root)
    key = make_key()
    write_key(path, key)
    logger.info("no GUI service key found; wrote one to %s", path)
    return key


def key_matches(provided: bytes | None, expected: bytes) -> bool:
    """Constant-time compare of two keys as bytes.

    Surrounding whitespace is trimmed on both sides: the key lives in a file that ends with a newline,
    and a caller that reads that file verbatim (the documented way) must still be admitted.

    Trim before testing emptiness, so an all-whitespace value is refused rather than becoming ``b""``
    and matching a blank key.
    """
    left = provided.strip() if provided else b""
    right = expected.strip() if expected else b""
    if not left or not right:
        return False
    return hmac.compare_digest(left, right)


def key_permissions(path: Path) -> str:
    """``owner`` when only the owner can read, else ``loose``: the key is never shown."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return "missing"
    return "owner" if mode & 0o077 == 0 else "loose"
