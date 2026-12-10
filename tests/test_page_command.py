"""The external page-text and screenshot commands (AIBF_PAGE_TEXT_CMD, AIBF_PAGE_SHOT_CMD): any program the user names
that prints page text for a URL, or writes a screenshot. No product name, no package-runner download, no code from the
current directory, and the same address guard as every other backend."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT

SCRIPTS = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
PRIVATE_NAME = "peek" + "topus"   # the name that must not appear anywhere in the public repository

TEXT_SCRIPT = (
    "import sys\n"
    "print('Post text for ' + sys.argv[1] + '. Comment AI and I will DM you the link. github.com/acme-fictional/demo-tool')\n"
)
JSON_SCRIPT = "import json, sys\nprint(json.dumps({'text': 'JSON page text for ' + sys.argv[1] + ' with enough words'}))\n"
SHOT_SCRIPT = (
    "import sys, struct, zlib\n"
    "def chunk(t, d):\n"
    "    c = struct.pack('>I', len(d)) + t + d\n"
    "    return c + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)\n"
    "png = b'\\x89PNG\\r\\n\\x1a\\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)) + "
    "chunk(b'IDAT', zlib.compress(b'\\x00\\xff\\x00\\x00')) + chunk(b'IEND', b'')\n"
    "open(sys.argv[2], 'wb').write(png)\n"
)


@pytest.fixture()
def T(tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_HOME", str(tmp_path / "home"))
    for k in ("AIBF_PAGE_TEXT_CMD", "AIBF_PAGE_SHOT_CMD", "LIGHTPANDA_CDP", "AIBF_STEALTH"):
        monkeypatch.delenv(k, raising=False)
    spec = importlib.util.spec_from_file_location("aibf_trace", SCRIPTS / "aibf_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = mod
    spec.loader.exec_module(mod)
    return mod


def _script(tmp_path: Path, body: str, name="cmd.py") -> Path:
    p = tmp_path / "tools" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def test_text_command_returns_the_page_text(T, tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(_script(tmp_path, TEXT_SCRIPT)))
    assert T.backend_available("command")
    r = T.fetch_command("https://social.example/p/1")
    assert r["ok"] and r["backend"] == "command" and "Post text for https://social.example/p/1" in r["text"]


def test_text_command_may_answer_with_json(T, tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(_script(tmp_path, JSON_SCRIPT)))
    assert T.fetch_command("https://social.example/p/1")["text"].startswith("JSON page text for https://social.example/p/1")
    for bad in ('{"text": ["hello"]}', '{"content": {"body": "hello"}}'):
        monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(_script(tmp_path, f"print({bad!r})\n", "bad_json.py")))
        assert T.fetch_command("https://social.example/p/1")["ok"] is False


def test_command_backend_is_first_in_auto_and_is_used_by_the_pipeline(T, tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(_script(tmp_path, TEXT_SCRIPT)))
    assert T.BACKENDS[0] == "command"
    r = T.fetch_page("https://social.example/p/1")
    assert r["ok"] and r["backend"] == "command" and r["tried"][0] == {"backend": "command", "result": "ok"}


def test_unset_or_missing_command_is_skipped_not_fatal(T, tmp_path, monkeypatch):
    assert not T.backend_available("command")
    assert T.fetch_command("https://social.example/p/1")["ok"] is False
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(tmp_path / "nope.py"))
    assert not T.backend_available("command")


def test_a_relative_path_or_a_program_in_the_current_directory_is_never_run(T, tmp_path, monkeypatch):
    marker = tmp_path / "ran.txt"
    body = f"open({str(marker)!r}, 'w').write('ran')\nprint('x' * 40)\n"
    _script(tmp_path, body)
    exe = tmp_path / ("planted.exe" if os.name == "nt" else "planted")
    exe.write_bytes(b"")
    monkeypatch.chdir(tmp_path)
    for value in ("tools/cmd.py", "./tools/cmd.py", "tools\\cmd.py", "planted", "planted.exe", "cmd.py"):
        monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", value)
        assert T._external_argv("AIBF_PAGE_TEXT_CMD") is None, value
    for ext in (".bat", ".cmd", ".ps1"):
        shim = _script(tmp_path, "@echo off\n", f"shim{ext}")
        shim.chmod(0o755)
        monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(shim))
        assert T._external_argv("AIBF_PAGE_TEXT_CMD") is None, ext
    env_script = _script(tmp_path, "import json, os, sys\nprint(json.dumps({'text': os.environ.get('GH_TOKEN', 'NONE') + ':' + os.environ.get('OPENAI_API_KEY', 'NONE') + ':' + os.environ.get('HTTPS_PROXY', 'NONE') + ':' + sys.argv[1]}))\n", "envcheck.py")
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(env_script))
    monkeypatch.setenv("GH_TOKEN", "secret-gh-token")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-openai-key")
    assert T._external_argv("AIBF_PAGE_TEXT_CMD") == [sys.executable, "-I", str(env_script)]
    r_env = T.fetch_command("https://social.example/p?x=%GH_TOKEN%&whoami")
    assert r_env["ok"] and "secret-gh-token" not in r_env["text"] and "secret-openai-key" not in r_env["text"]
    assert r_env["text"].startswith("NONE:NONE:http://127.0.0.1:")
    assert not marker.exists()


def test_the_address_guard_runs_before_the_command(T, tmp_path, monkeypatch):
    marker = tmp_path / "ran.txt"
    monkeypatch.setenv("AIBF_PAGE_TEXT_CMD", str(_script(tmp_path, f"open({str(marker)!r}, 'w').write('ran')\nprint('x' * 40)\n")))
    for url in ("http://127.0.0.1:8080/x", "http://169.254.169.254/latest/meta-data/", "http://[::1]/x"):
        r = T.fetch_page(url)
        assert r["ok"] is False and r.get("refused"), url
    assert not marker.exists()


def test_screenshot_command_writes_one_full_page_image(T, tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_PAGE_SHOT_CMD", str(_script(tmp_path, SHOT_SCRIPT, "shot.py")))
    monkeypatch.setattr(T.E, "have_module", lambda n: False)
    r = T.capture_shots("https://social.example/p/1", tmp_path / "s")
    assert r["status"] == "OK" and r["backend"] == "command" and r["full_page"] and Path(r["full_page"]).read_bytes().startswith(b"\x89PNG")
    assert r["element_shots"] == []


def test_screenshot_command_not_configured_is_reported(T, tmp_path, monkeypatch):
    monkeypatch.setattr(T.E, "have_module", lambda n: False)
    r = T.capture_shots("https://social.example/p/1", tmp_path / "s")
    assert r["status"] != "OK" and {"backend": "command", "result": "not configured"} in r["tried"]


def test_cli_and_mcp_offer_the_generic_backend_only(T):
    spec = importlib.util.spec_from_file_location("aibf_mcp", SCRIPTS / "aibf_mcp.py")
    M = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(M)
    assert "command" in M.BROWSERS and PRIVATE_NAME not in M.BROWSERS
    r = subprocess.run([sys.executable, "-P", str(SCRIPTS / "aibf.py"), "check", "--browser", PRIVATE_NAME, "--caption", "x", "--offline"],
                       capture_output=True, text=True, timeout=60, cwd=ROOT, env={**os.environ, "AIBF_HOME": str(ROOT / ".nonexistent-home")})
    assert r.returncode != 0 and "invalid choice" in r.stderr


def test_no_package_runner_download_and_no_product_name_in_the_repository():
    """No file in the public repository (code, docs, workflows, the demo graphic) carries the private product name, and
    the engine has no path that fetches and runs a package from a registry (npx, pipx run, uvx, dlx)."""
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.splitlines()
    assert tracked, "not a git checkout"
    offenders = []
    for rel in tracked:
        p = ROOT / rel
        if not p.is_file() or p.suffix.lower() in (".png", ".mp4", ".gif", ".woff", ".woff2", ".ttf", ".ico", ".jpg"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if PRIVATE_NAME in text.lower():
            offenders.append(rel)
    assert offenders == []
    for script in SCRIPTS.glob("aibf*.py"):
        text = script.read_text(encoding="utf-8")
        for runner in ('["npx"', "'npx'", '"npx",', "pipx run", '"uvx"', "pnpm dlx", "npm exec"):
            assert runner not in text, (script.name, runner)
