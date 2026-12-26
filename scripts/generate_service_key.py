#!/usr/bin/env python3
"""Create or check the GUI service key.

One file per repository root, `local-keys/service.key`: a single line of 43+ characters from
`secrets.token_urlsafe(32)`, mode 0600. The file is gitignored; this script refuses to write one when git
would track it, so a key cannot be committed by accident. The key is never printed.

    python3 scripts/generate_service_key.py            # create if missing
    python3 scripts/generate_service_key.py --rotate   # replace an existing key
    python3 scripts/generate_service_key.py --check    # print present/missing and permissions only
    python3 scripts/generate_service_key.py --copy-from PATH

Standard library only.
"""

from __future__ import annotations

import argparse
import os
import secrets
import stat
import subprocess
import sys
from pathlib import Path

RELATIVE = Path("local-keys/service.key")
IGNORE_LINE = "/local-keys/"


def repo_root() -> Path:
    """The repository root: the directory containing .git nearest this script's parent."""
    here = Path(__file__).resolve().parent
    for candidate in [here.parent, *here.parents]:
        if (candidate / ".git").exists():
            return candidate
    return here.parent


def key_path(root: Path) -> Path:
    return root / RELATIVE


def make_key() -> str:
    """A new key: 43 characters of url-safe randomness, one line."""
    return secrets.token_urlsafe(32)


def is_ignored(path: Path, root: Path) -> bool:
    """True only when git says this path is ignored.

    ``check-ignore`` rc 0 is ignored, rc 1 is *not* ignored: that is a real answer and it must refuse.
    The text of .gitignore is never a substitute — a negated rule or a tracked key file would pass it.
    Only when git cannot answer at all (no git, not a repository) does the .gitignore text decide.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--quiet", str(path)],
            capture_output=True,
        )
    except OSError:
        try:
            text = (root / ".gitignore").read_text(encoding="utf-8")
        except OSError:
            return False
        return IGNORE_LINE in text
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    # git could not answer (not a repository, no .git): fall back to the text.
    try:
        text = (root / ".gitignore").read_text(encoding="utf-8")
    except OSError:
        return False
    return IGNORE_LINE in text


def gitignore_has_local_keys(root: Path) -> bool:
    """True when .gitignore already names /local-keys/."""
    ignore = root / ".gitignore"
    try:
        text = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    except OSError as exc:
        sys.exit(f"could not read {ignore}: {exc}")
    return any(line.strip() == IGNORE_LINE for line in text.splitlines())


def ensure_gitignore(root: Path) -> None:
    """Make sure .gitignore carries /local-keys/. A caller that must not change .gitignore checks first."""
    if gitignore_has_local_keys(root):
        return
    ignore = root / ".gitignore"
    try:
        current = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    except OSError as exc:
        sys.exit(f"could not read {ignore}: {exc}")
    with ignore.open("a", encoding="utf-8") as handle:
        if current and not current.endswith("\n"):
            handle.write("\n")
        handle.write(f"\n# Local GUI service keys: created by scripts/{Path(__file__).name}\n")
        handle.write(f"{IGNORE_LINE}\n")





def write_key(path: Path, key: str) -> None:
    """Write *key* as one line, mode 0600, through a temporary file.

    The key lands by ``os.replace`` on a file created 0600, so a pre-existing
    0644 file, a symlink, or a reader in between never holds or intercepts it.
    A symlink at *path* is refused: ``os.replace`` would replace the link itself,
    and the target would be untouched, so the caller would believe a key was
    written where it was not.
    """
    if path.is_symlink():
        sys.exit(f"refusing to write: {path} is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(key + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError as exc:                                   # Windows and odd filesystems
        print(f"warning: could not set mode 0600 on {path}: {exc}", file=sys.stderr)


def describe(path: Path) -> str:
    """Present or missing, with the mode; the key itself is never shown."""
    if not path.exists():
        return f"{RELATIVE.as_posix()}: missing"
    mode = stat.S_IMODE(path.stat().st_mode)
    who = "owner only" if mode & 0o077 == 0 else f"mode {mode:04o} (group or others may read)"
    return f"{RELATIVE.as_posix()}: present, {who}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rotate", action="store_true",
                    help="replace an existing key (clients must restart)")
    ap.add_argument("--check", action="store_true",
                    help="print present/missing and permissions, change nothing")
    ap.add_argument("--copy-from", metavar="PATH", default=None,
                    help="take over another repository's key file instead of making one")
    ap.add_argument("--root", type=Path, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    root = args.root.resolve() if args.root else repo_root()
    path = key_path(root)

    if args.check:
        print(describe(path))
        return 0

    # A key git would track is refused before anything else, including the "an
    # existing key stays" path: a tracked key file must not be looked at as
    # though it were safe.  --copy-from is exempt: it takes a key over, and it
    # checks the same thing itself before it writes.
    if args.copy_from is None and is_ignored(path, root) is False:
        sys.exit(f"refusing to write: git does not ignore {RELATIVE.as_posix()}")

    if args.copy_from:
        source = Path(args.copy_from).expanduser().resolve()
        if not source.is_file():
            sys.exit(f"no key file at {source}")
        payload = source.read_bytes().strip()
        if len(payload.splitlines()) != 1 or len(payload) < 43:
            sys.exit(f"{source} does not hold one service key")
        ensure_gitignore(root)
        if not is_ignored(path, root):
            sys.exit(f"refusing to write: git does not ignore {RELATIVE.as_posix()}")
        write_key(path, payload.decode("ascii"))
        print(describe(path))
        return 0

    if path.exists() and not args.rotate:
        print(describe(path))
        return 0

    if not gitignore_has_local_keys(root):
        # .gitignore must already carry the rule; appending it here would make the refusal unreachable
        sys.exit(f"refusing to write: {root / '.gitignore'} does not name {IGNORE_LINE}")
    ensure_gitignore(root)
    write_key(path, make_key())
    print(describe(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
