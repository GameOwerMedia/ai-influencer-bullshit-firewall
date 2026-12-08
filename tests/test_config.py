import json
import os


def write(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data), encoding="utf-8")


def test_home_env_wins(aibf, tmp_path):
    write(aibf.SKILL_DIR / "local.json", {"home": str(tmp_path / "from-local")})
    assert aibf.home_source() == (tmp_path / "state", "AIBF_HOME")
    assert aibf.home().is_dir()


def test_home_local_json_second(aibf, tmp_path, monkeypatch):
    monkeypatch.delenv("AIBF_HOME")
    write(aibf.SKILL_DIR / "local.json", {"home": str(tmp_path / "from-local")})
    assert aibf.home_source() == (tmp_path / "from-local", "local.json")


def test_home_default_last(aibf, tmp_path, monkeypatch):
    monkeypatch.delenv("AIBF_HOME")
    assert aibf.home_source() == (tmp_path / "default-home" / ".aibf", "default")


def test_home_default_is_dot_aibf_in_user_home(aibf, monkeypatch):
    monkeypatch.undo()  # back to the real default_home
    from pathlib import Path
    assert aibf.default_home() == Path.home() / ".aibf"


def test_damaged_local_json_is_ignored(aibf, tmp_path, monkeypatch):
    monkeypatch.delenv("AIBF_HOME")
    (aibf.SKILL_DIR / "local.json").write_text("{oops", encoding="utf-8")
    assert aibf.home_source()[1] == "default"


def test_project_roots_order(aibf, tmp_path, monkeypatch):
    write(aibf.SKILL_DIR / "local.json", {"project_roots": [str(tmp_path / "L")]})
    assert aibf.project_roots() == ([tmp_path / "L"], "local.json")
    write(tmp_path / "state" / "config.json", {"project_roots": [str(tmp_path / "C")]})
    assert aibf.project_roots() == ([tmp_path / "C"], "config.json")
    monkeypatch.setenv("AIBF_PROJECT_ROOTS", os.pathsep.join([str(tmp_path / "E1"), str(tmp_path / "E2")]))
    assert aibf.project_roots() == ([tmp_path / "E1", tmp_path / "E2"], "AIBF_PROJECT_ROOTS")


def test_no_project_roots(aibf):
    assert aibf.project_roots() == ([], "none")


def test_settings_config_overrides_local(aibf, tmp_path):
    write(aibf.SKILL_DIR / "local.json", {"home": "ignored", "index_globs": ["a"], "bait_patterns": ["x"]})
    write(tmp_path / "state" / "config.json", {"index_globs": ["b"]})
    assert aibf.settings() == {"index_globs": ["b"], "bait_patterns": ["x"]}


def test_claude_dir(aibf, tmp_path, monkeypatch):
    assert aibf.claude_dir() == tmp_path / "claude"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    from pathlib import Path
    assert aibf.claude_dir() == Path.home() / ".claude"


def test_reading_config_does_not_create_state(aibf, tmp_path):
    aibf.settings()
    aibf.project_roots()
    aibf.signals("text")
    assert not (tmp_path / "state").exists()


def test_invalid_config_json_warns_and_is_ignored(aibf, tmp_path, monkeypatch, capsys):
    home = tmp_path / "state"
    home.mkdir()
    (home / "config.json").write_text('{"bait_patterns": ["a\q"]}', encoding="utf-8")
    monkeypatch.setenv("AIBF_HOME", str(home))
    assert aibf.settings() == {}
    assert "not valid JSON" in capsys.readouterr().err
