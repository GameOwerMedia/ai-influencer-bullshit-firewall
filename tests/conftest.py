import importlib.util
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
