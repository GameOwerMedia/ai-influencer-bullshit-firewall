"""Blocklist gate: blocked sources never reach the network, mentions still pass.

Every case is decided before any network call, so the tests run offline.
"""
import hashlib
import json
import subprocess
import sys
import types

import pytest

from conftest import SCRIPT

FIXTURE = {
    "reason": "test entry",
    "owners": ["acme-banned"],
    "repoNames": ["badtool"],
    "repos": ["acme-shady/clone-*"],
    "domains": ["badtool.test"],
}

MUST_BLOCK = [
    "https://github.com/acme-banned/anything", "https://github.com/acme-banned", "Acme-Banned/Other", "github.com/acme-banned/x.git",
    "https://github.com/acme-someone/badtool", "acme-someone/BadTool", "git" + "@github.com:acme-someone/badtool.git",
    "git+https://github.com/acme-someone/badtool", "https://github.com/acme-shady/clone-one", "acme-shady/clone-two",
    "https://raw.githubusercontent.com/acme-banned/x/main/install.sh",
    "https://codeload.github.com/acme-banned/x/zip/refs/heads/main", "https://api.github.com/repos/acme-banned/x",
    "repos/acme-banned/x/releases/latest", "https://hub.docker.com/r/acme-banned/x",
    "https://badtool.test", "https://update.badtool.test/api", "docs.badtool.test",
]
MUST_PASS = [
    "https://github.com/anthropics/skills", "anthropics/skills", "https://github.com/acme-banned-fan/tool",
    "https://github.com/acme-someone/badtool-notes", "https://github.com/acme-shady/real-project",
    "https://www.instagram.com/reel/abc/", "https://example.com/blog/badtool-review", "https://badtool.test.example.org/",
    "a caption that names acme-banned/x in a sentence", "",
]


@pytest.fixture
def blocked(aibf, tmp_path, monkeypatch):
    f = tmp_path / "blocklist.json"
    f.write_text(json.dumps(FIXTURE), encoding="utf-8")
    monkeypatch.setenv("AIBF_BLOCKLIST", str(f))
    monkeypatch.setattr(aibf, "_BANS", None)
    return aibf


def test_blocked_targets(blocked):
    for t in MUST_BLOCK:
        assert blocked.blocked(t), t
    for t in MUST_PASS:
        assert blocked.blocked(t) is None, t


def test_nothing_is_blocked_without_a_blocklist(aibf, monkeypatch):
    monkeypatch.delenv("AIBF_BLOCKLIST", raising=False)
    monkeypatch.setattr(aibf, "_BANS", None)
    assert aibf.blocked("https://github.com/acme-banned/x") is None
    assert aibf.bans()["source"] == "none"


def test_fetch_one_blocks_without_network(blocked, tmp_path):
    s = blocked.fetch_one("https://github.com/acme-banned/x", types.SimpleNamespace(refresh=False))
    assert s["verdict"] == "BLOCK" and s["reachable"] is False
    assert not (tmp_path / "state" / "items").exists(), "a blocked link must not get an item folder"


def test_quarantine_refuses_before_clone(blocked, tmp_path):
    with pytest.raises(SystemExit) as e:
        blocked.cmd_quarantine(types.SimpleNamespace(repo="https://github.com/acme-someone/badtool", refresh=False))
    assert "BLOCK" in str(e.value)
    assert not (tmp_path / "state" / "quarantine" / "someone__badtool").exists()


def test_gh_api_does_not_look_up_blocked(blocked):
    assert blocked.gh_api("repos/acme-banned/x") is None


def test_signals_reports_blocked_but_keeps_the_text(blocked):
    sig = blocked.signals("Comment RED and I'll DM you https://github.com/acme-banned/x plus https://github.com/anthropics/skills")
    assert any("acme-banned/x" in b for b in sig["banned"])
    assert "acme-banned/x" in sig["github"]  # the mention stays visible to triage
    assert not any("anthropics" in b for b in sig["banned"])


def test_cli_quarantine_exit_message(blocked, tmp_path, clean_env):
    env = {**clean_env, "AIBF_BLOCKLIST": str(tmp_path / "blocklist.json")}
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "quarantine", "acme-banned/x"], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0 and "BLOCK" in (r.stderr + r.stdout)


def test_bans_command_reports_file_hash(blocked, tmp_path, clean_env):
    f = tmp_path / "blocklist.json"
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "bans"], capture_output=True, text=True, timeout=60,
                       env={**clean_env, "AIBF_BLOCKLIST": str(f)})
    out = json.loads(r.stdout)
    assert out["source"] == "file" and out["hash"] == hashlib.sha256(f.read_bytes()).hexdigest(), out
    assert out["repos"] == 3 and out["domains"] == 1


def test_file_and_config_are_merged(aibf, tmp_path, monkeypatch):
    f = tmp_path / "blocklist.json"
    f.write_text(json.dumps({"owners": ["acme-banned"]}), encoding="utf-8")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.json").write_text(json.dumps({"blocklist": {"domains": ["badtool.test"], "reason": "mine"}}), encoding="utf-8")
    monkeypatch.setenv("AIBF_BLOCKLIST", str(f))
    monkeypatch.setattr(aibf, "_BANS", None)
    s = aibf.bans()
    assert s["source"] == "file+config" and s["blocklist"]["reason"] == "mine", s
    assert aibf.blocked("acme-banned/x") and aibf.blocked("https://badtool.test/a")


def test_unreadable_file_warns_and_falls_back_to_config(tmp_path, clean_env):
    home = tmp_path / "state"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"blocklist": {"repos": ["acme-banned/*"]}}), encoding="utf-8")
    bad = tmp_path / "broken.json"
    bad.write_text("{ not json", encoding="utf-8")
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "bans"], capture_output=True, text=True, timeout=60,
                       env={**clean_env, "AIBF_BLOCKLIST": str(bad)})
    out = json.loads(r.stdout)
    assert out["source"] == "config" and out["error"] and "WARNING" in r.stderr, (r.stdout, r.stderr)


def test_wrong_shape_is_refused(aibf):
    with pytest.raises(ValueError):
        aibf.normalise_blocklist({"owners": "acme-banned"})
    with pytest.raises(ValueError):
        aibf.normalise_blocklist(["acme-banned"])
