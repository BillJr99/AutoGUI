"""
test_service_key.py — the GUI service key: the file, its lookup, and the HTTP gate.

The key is never logged, printed, put in a URL, an error, a trace or a fixture: every test here uses a
made-up key in a tmp directory, and the assertions check the header value only through a server that
never echoes it. The gate runs before the key (Host, Origin, Sec-Fetch), so a cross-site request is
refused even with the right key, and a missing or wrong key is 401 on every route but the two public
ones.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AUTOGUI_DRY_RUN", "true")
os.environ.setdefault("AUTOGUI_CONFIG", "__no_config__.json")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import api as api_module  # noqa: E402
import service_key as sk  # noqa: E402

MADE_UP = "made-up-key-not-a-real-one-0123456789abcdef"


@pytest.fixture()
def key_dir(tmp_path, monkeypatch):
    """A repository root holding a made-up key file, and no ambient key env.

    It is a git repository, so the generator's ``git check-ignore`` sees the rule in .gitignore (a
    plain directory has no .git and the script would fall back to reading the file, which is a weaker
    test of the refusal it exists for).
    """
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("/local-keys/\n", encoding="utf-8")
    (root / "local-keys").mkdir(parents=True)
    path = root / "local-keys" / "service.key"
    path.write_text(MADE_UP + "\n", encoding="ascii")
    path.chmod(0o600)
    for var in ("GUI_SERVICE_KEY", "GUI_SERVICE_KEY_FILE"):
        monkeypatch.delenv(var, raising=False)
    return root


# ---------------------------------------------------------------------------
# The generator script
# ---------------------------------------------------------------------------

def test_script_creates_one_line_of_43_plus_chars_owner_only(key_dir):
    import subprocess

    path = key_dir / "local-keys" / "service.key"
    path.unlink()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_service_key.py"), "--root", str(key_dir)],
        cwd=key_dir, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    payload = path.read_bytes()
    assert payload.count(b"\n") == 1
    assert len(payload.strip()) >= 43
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    # the key itself is never printed
    assert payload.decode().strip() not in result.stdout
    assert payload.decode().strip() not in result.stderr


def test_script_refuses_when_git_does_not_ignore_the_target(tmp_path):
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_service_key.py"), "--root", str(root)],
        cwd=root, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert not (root / "local-keys" / "service.key").exists()


def test_script_check_creates_nothing_and_never_prints_the_key(key_dir):
    import subprocess

    path = key_dir / "local-keys" / "service.key"
    before = path.read_bytes()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_service_key.py"), "--check", "--root", str(key_dir)],
        cwd=key_dir, capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert "present" in result.stdout
    assert before == path.read_bytes()
    assert before.decode().strip() not in result.stdout


def test_script_keeps_an_existing_key_until_rotate(key_dir):
    import subprocess

    path = key_dir / "local-keys" / "service.key"
    before = path.read_bytes()
    base = [sys.executable, str(ROOT / "scripts" / "generate_service_key.py"), "--root", str(key_dir)]
    assert subprocess.run(base, cwd=key_dir, capture_output=True).returncode == 0
    assert path.read_bytes() == before
    assert subprocess.run(base + ["--rotate"], cwd=key_dir, capture_output=True).returncode == 0
    assert path.read_bytes() != before


def test_script_is_standard_library_only():
    source = (ROOT / "scripts" / "generate_service_key.py").read_text(encoding="utf-8")
    imports = [line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from "))]
    allowed = {"__future__", "argparse", "os", "secrets", "stat", "subprocess", "sys", "pathlib"}
    assert set(imports) <= allowed, imports


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------

def test_lookup_prefers_env_key(monkeypatch):
    monkeypatch.setenv("GUI_SERVICE_KEY", "env-key")
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", "/nonexistent/nope.key")
    assert sk.load_key(Path("/nonexistent")) == b"env-key"


def test_lookup_then_env_file_then_own_file(key_dir, monkeypatch):
    assert sk.load_key(key_dir) == MADE_UP.encode()
    other = key_dir / "elsewhere.key"
    other.write_text("file-key\n", encoding="ascii")
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", str(other))
    assert sk.load_key(key_dir) == b"file-key"


def test_lookup_finds_the_oso_repo_next_door(key_dir, monkeypatch):
    oso = key_dir.parent / "OSScreenObserver"
    (oso / "local-keys").mkdir(parents=True)
    (oso / "local-keys" / "service.key").write_text("oso-key\n", encoding="ascii")
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", str(key_dir / "missing.key"))
    (key_dir / "local-keys" / "service.key").unlink()
    assert sk.load_key(key_dir) == b"oso-key"


def test_server_with_no_key_creates_one(key_dir):
    (key_dir / "local-keys" / "service.key").unlink()
    assert sk.ensure_key(key_dir) is not None
    path = key_dir / "local-keys" / "service.key"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


# ---------------------------------------------------------------------------
# The HTTP gate
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(key_dir, monkeypatch):
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", str(key_dir / "local-keys" / "service.key"))
    api_module._SERVER_KEY = None
    api_module.TASKS.clear()
    api_module._TASK_HANDLES.clear()
    # The TestClient sends Host: testserver; the gate's loopback list is the production one, so the
    # test sets the host it wants rather than widening the list.
    return TestClient(api_module.app, raise_server_exceptions=True, headers={"Host": "localhost"})


def test_healthz_without_key_says_only_that_a_key_is_required(client):
    r = client.get("/api/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "auth": "required"}


def test_healthz_with_key_gives_the_full_details(client):
    r = client.get("/api/healthz", headers={sk.HEADER: MADE_UP})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "version" in body and "uptime_s" in body


def test_every_route_needs_the_key_but_the_documented_public_ones(client):
    """Walk every registered route: 401 without a key, except the written list."""
    public = {("GET", "/api/healthz")}
    missing = []
    for route in api_module.app.routes:
        methods = sorted(route.methods - {"HEAD", "OPTIONS"})
        for method in methods:
            path = route.path
            if not path.startswith("/api"):
                continue
            if (method, path) in public:
                continue
            r = client.request(method, path, headers={"Content-Type": "application/json"}, json={})
            if r.status_code != 401:
                missing.append((method, path, r.status_code))
    assert missing == [], missing


def test_a_made_up_cookie_is_not_a_session(client):
    r = client.get("/api/capabilities", cookies={sk.COOKIE_NAME: "made-up-session"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "Unauthorized"


def test_a_whitespace_only_env_key_is_ignored(key_dir, monkeypatch):
    """GUI_SERVICE_KEY='   ' is an unset variable someone padded, not a key."""
    monkeypatch.setenv("GUI_SERVICE_KEY", "   ")
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", str(key_dir / "local-keys" / "service.key"))
    assert sk.load_key() == (key_dir / "local-keys" / "service.key").read_bytes().strip()


def test_key_matches_refuses_an_all_whitespace_pair():
    """A blank value must not match a blank key: trim before testing emptiness."""
    assert sk.key_matches(b" ", b" ") is False
    assert sk.key_matches(b"\n", b"\t") is False
    assert sk.key_matches(None, b" ") is False


def test_wrong_key_is_401(client):
    r = client.get("/api/tools", headers={sk.HEADER: "wrong"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "Unauthorized"


def test_a_key_made_by_the_script_is_accepted_and_a_wrong_one_refused(tmp_path, monkeypatch):
    """The round trip: the script's key opens the gate, a changed byte does not.

    The script is run for real in a throwaway repository (the fixture's made-up file is deleted), and
    the resulting key is fed to the same HTTP gate as every other key, so a future change to either
    side cannot drift apart unnoticed.
    """
    root = tmp_path / "roundtrip"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("/local-keys/\n", encoding="utf-8")
    # The generator resolves the repository from its own location (--root overrides that), so run
    # the real script by absolute path even though the command's working directory is the new repo.
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_service_key.py"),
         "--root", str(root)],
        cwd=root, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    path = root / "local-keys" / "service.key"
    key = path.read_bytes()

    # The server must read that very file. GUI_SERVICE_KEY (the key itself) outranks the path, and an
    # earlier test in the same session may have left it set, so both are controlled here.
    monkeypatch.delenv("GUI_SERVICE_KEY", raising=False)
    monkeypatch.setenv("GUI_SERVICE_KEY_FILE", str(path))
    api_module._SERVER_KEY = None
    client = TestClient(api_module.app, raise_server_exceptions=True, headers={"Host": "localhost"})

    r = client.get("/api/tools", headers={sk.HEADER: key})
    assert r.status_code != 401, (r.status_code, r.json())
    assert r.status_code == 200, (r.status_code, r.json())

    wrong = bytes(b ^ 0x20 for b in key)
    r = client.get("/api/tools", headers={sk.HEADER: wrong})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "Unauthorized"

    # A newline after the key is admitted (the file ends with one, and reading it verbatim is the
    # documented way to send it); only a different key is refused.
    padded = key + b"\n"
    r = client.get("/api/tools", headers={sk.HEADER: padded})
    assert r.status_code == 200, (r.status_code, r.json())


def test_the_browser_checks_run_before_the_key(client):
    """A cross-site request is refused without the key, so the checks run first."""
    r = client.get("/api/tools", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.get("/api/tools", headers={"Sec-Fetch-Site": "cross-site", sk.HEADER: MADE_UP})
    assert r.status_code == 403
    r = client.get("/api/tools", headers={"Origin": "https://evil.example", sk.HEADER: MADE_UP})
    assert r.status_code == 403


def test_a_non_loopback_host_is_refused(client):
    r = client.get("/api/tools", headers={"Host": "evil.example", sk.HEADER: MADE_UP})
    assert r.status_code == 403


def test_ipv6_loopback_parses(client):
    r = client.get("/api/tools", headers={"Host": "[::1]:8002", sk.HEADER: MADE_UP})
    assert r.status_code == 200


def test_an_allowed_host_in_config_is_accepted(client, key_dir, monkeypatch):
    monkeypatch.setattr(api_module, "BASE_CONFIG", {**api_module.BASE_CONFIG,
                                                    "server": {"allowed_hosts": ["lan.example"]}})
    r = client.get("/api/tools", headers={"Host": "lan.example", sk.HEADER: MADE_UP})
    assert r.status_code == 200
