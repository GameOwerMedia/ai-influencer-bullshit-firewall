import importlib.util
import ipaddress
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts" / "aibf.py"
EXAMPLES = ROOT / "examples"

sys.path.insert(0, str(EXAMPLES))


def _load():
    spec = importlib.util.spec_from_file_location("aibf", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf"] = mod
    spec.loader.exec_module(mod)
    return mod


aibf_module = _load()


_REAL_GETADDRINFO = socket.getaddrinfo
PUBLIC_TEST_ADDRESS = "93.184.216.34"  # a public address; no test connects to it


@pytest.fixture(autouse=True)
def _hermetic_dns(monkeypatch):
    """Every host NAME resolves to one public address, so the address guard runs in every test without DNS and
    without a network. IP literals and "localhost" resolve as usual; tests that need a loopback server switch the
    guard off with the allow_loopback fixture, tests of the guard patch socket.getaddrinfo themselves."""
    def fake(host, port, family=0, type=0, proto=0, flags=0):
        h = str(host).strip("[]")
        try:
            ipaddress.ip_address(h)
            return _REAL_GETADDRINFO(host, port, family, type, proto, flags)
        except ValueError:
            pass
        if h == "localhost":
            return _REAL_GETADDRINFO(host, port, family, type, proto, flags)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_ADDRESS, int(port or 0)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)

    real_connect = socket.socket.connect

    def connect(self, address):
        # Nothing but loopback is reachable from a test: a stray real request fails at once instead of waiting.
        if str(address[0]) not in ("127.0.0.1", "::1"):
            raise ConnectionRefusedError(f"tests do not use the network ({address[0]})")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def _github_off(monkeypatch):
    """No test asks GitHub (neither the gh CLI nor the API); tests that need an answer replace repo_facts or the opener."""
    monkeypatch.setenv("AIBF_NO_GH", "1")


@pytest.fixture
def allow_loopback(monkeypatch):
    """Let the guarded opener reach a server on 127.0.0.1 (tests only; the product has no such switch)."""
    safety = sys.modules["aibf_safety"]
    monkeypatch.setattr(safety, "ALLOW_NON_PUBLIC", True)


@pytest.fixture
def aibf(tmp_path, monkeypatch):
    """The engine with every piece of state redirected into a temp dir.

    No test reads the real home directory, a real local.json or a real Claude config.
    """
    skill = tmp_path / "skill"
    skill.mkdir()
    monkeypatch.setattr(aibf_module, "SKILL_DIR", skill)
    monkeypatch.setenv("AIBF_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("AIBF_PROJECT_ROOTS", raising=False)
    monkeypatch.setattr(aibf_module, "default_home", lambda: tmp_path / "default-home" / ".aibf")
    return aibf_module


@pytest.fixture
def clean_env(tmp_path):
    """Environment for running the script as a subprocess, isolated the same way."""
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIBF_", "CLAUDE_"))}
    env.update({"AIBF_HOME": str(tmp_path / "state"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
                "PYTHONUTF8": "1", "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home")})
    (tmp_path / "home").mkdir(exist_ok=True)
    return env
