"""The script run the way the skill runs it: as a subprocess, offline."""
import json
import subprocess
import sys

from conftest import EXAMPLES, SCRIPT


def run(args, env, cwd=None):
    r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, encoding="utf-8",
                       env=env, cwd=cwd, timeout=180)
    assert r.returncode == 0, f"exit {r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    return r.stdout


def test_version(clean_env):
    assert run(["--version"], clean_env).strip() == "aibf 0.2.0"


def test_doctor_reports_state_location(clean_env, tmp_path):
    data = json.loads(run(["doctor"], clean_env))
    assert data["home_from"] == "AIBF_HOME"
    assert data["project_roots_from"] == "none"
    assert set(data["modules"]) == {"yt_dlp", "faster_whisper", "rapidocr", "onnxruntime"}
    assert set(data["executables"]) == {"ffmpeg", "ffprobe", "git", "gh", "rg"}


def test_signals_on_sample_post(clean_env):
    data = json.loads(run(["signals", "--file", str(EXAMPLES / "sample-post.txt")], clean_env))
    assert data["github"] == ["acme-fictional/acme-motion-demo"]


def test_fetch_without_links(clean_env):
    assert run(["fetch", "nothing to see here"], clean_env).strip() == "no links found"


def make_world(tmp_path):
    """A fake Claude config dir and one project root, all fictional."""
    claude = tmp_path / "claude"
    (claude / "skills" / "frame-maker").mkdir(parents=True)
    (claude / "skills" / "frame-maker" / "SKILL.md").write_text(
        "---\nname: frame-maker\ndescription: >-\n  Makes motion frames\n  from prompts.\n---\nBody\n", encoding="utf-8")
    (claude / "agents").mkdir()
    (claude / "agents" / "reviewer.md").write_text("A reviewer agent.\n", encoding="utf-8")
    # MCP names are listed; their values (which can hold secrets) are never copied anywhere.
    (claude / ".claude.json").write_text(json.dumps(
        {"mcpServers": {"demo-server": {"env": {"TOKEN": "inert-value-never-copied"}}},
         "projects": {"p": {"mcpServers": {"project-server": {}}}}}), encoding="utf-8")
    roots = tmp_path / "projects"
    (roots / "acme-shop" / "docs").mkdir(parents=True)
    (roots / "acme-shop" / "README.md").write_text("# Acme Shop\n\nStorefront.\n", encoding="utf-8")
    (roots / "acme-shop" / "docs" / "video.md").write_text("Uses a motion pipeline.\n", encoding="utf-8")
    (roots / "_ignored").mkdir()
    return roots


def test_inventory_and_have(clean_env, tmp_path):
    roots = make_world(tmp_path)
    env = {**clean_env, "AIBF_PROJECT_ROOTS": str(roots)}

    out = run(["inventory"], env, cwd=tmp_path)
    assert "skills 1" in out and "agents 1" in out and "MCP 2" in out and "projects 1" in out
    state = tmp_path / "state"
    inv = json.loads((state / "inventory.json").read_text(encoding="utf-8"))
    assert inv["skills"][0]["description"] == "Makes motion frames from prompts."
    assert inv["mcp_servers"] == ["demo-server", "project-server"]
    assert [p["name"] for p in inv["projects"]] == ["acme-shop"]
    assert inv["projects"][0]["readme"] == "Acme Shop"
    for f in state.rglob("*"):
        if f.is_file():
            assert "inert-value-never-copied" not in f.read_text(encoding="utf-8", errors="ignore")

    out = run(["have", "motion"], env, cwd=tmp_path)
    assert out.startswith("# motion:")
    assert "skill:frame-maker" in out
    assert "project:acme-shop" in out


def test_have_needs_inventory(clean_env):
    r = subprocess.run([sys.executable, str(SCRIPT), "have", "x"], capture_output=True, text=True,
                       encoding="utf-8", env=clean_env, timeout=60)
    assert r.returncode != 0 and "inventory" in r.stderr


def test_inventory_and_have_without_ripgrep(aibf, tmp_path, monkeypatch, capsys):
    roots = make_world(tmp_path)
    monkeypatch.setenv("AIBF_PROJECT_ROOTS", str(roots))
    monkeypatch.chdir(tmp_path)
    real_which = aibf.shutil.which
    monkeypatch.setattr(aibf.shutil, "which", lambda name: None if name == "rg" else real_which(name))
    aibf.main(["inventory"])
    capsys.readouterr()
    aibf.main(["have", "motion"])
    out = capsys.readouterr().out
    assert "skill:frame-maker" in out and "project:acme-shop" in out
    index = (tmp_path / "state" / "have_index" / "acme-shop.txt").read_text(encoding="utf-8")
    assert index.count("README.md") == 1


def test_have_names_the_file_not_a_markdown_heading(clean_env, tmp_path):
    roots = make_world(tmp_path)
    (roots / "acme-shop" / "docs" / "setup.md").write_text(
        "# Setup\n\n### Automatic setup\n\nInstall the motion addon.\n", encoding="utf-8")
    env = {**clean_env, "AIBF_PROJECT_ROOTS": str(roots)}
    run(["inventory"], env, cwd=tmp_path)
    out = run(["have", "addon"], env, cwd=tmp_path)
    assert "docs/setup.md" in out, out
    assert "Automatic setup" not in out, out
