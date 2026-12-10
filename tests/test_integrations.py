"""The per-agent files the README promises exist and work: Cursor rule, Gemini CLI context, Copilot instructions, the
plugin's MCP config (the server really starts and answers), and the one-line installers."""
import json
import os
import shutil
import subprocess
import sys

import pytest

from conftest import ROOT, SCRIPT

SKILL = ROOT / "skills" / "ai-influencer-bullshit-firewall"


def test_cursor_rule_has_front_matter_and_points_at_the_skill():
    t = (ROOT / ".cursor" / "rules" / "aibf.mdc").read_text(encoding="utf-8")
    head, _, body = t.partition("\n---\n")
    assert head.startswith("---\ndescription:") and "alwaysApply: false" in head
    assert "skills/ai-influencer-bullshit-firewall/SKILL.md" in body and "Read-only" in body


def test_gemini_context_imports_agents_md():
    assert (ROOT / "GEMINI.md").read_text(encoding="utf-8").strip() == "@./AGENTS.md"
    assert (ROOT / "AGENTS.md").is_file()


def test_copilot_instructions_point_at_the_skill():
    t = (ROOT / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
    assert "skills/ai-influencer-bullshit-firewall/SKILL.md" in t and "aibf.py" in t


def test_plugin_mcp_config_names_a_script_that_exists():
    cfg = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
    srv = cfg["mcpServers"]["aibf"]
    script = srv["args"][0].replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
    assert srv["args"][1:] == ["mcp"] and os.path.samefile(script, SCRIPT)
    assert srv["command"].startswith("${AIBF_PYTHON:-python")


def test_the_mcp_server_from_the_plugin_config_starts_and_lists_its_tool(tmp_path):
    pytest.importorskip("mcp")
    srv = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["aibf"]
    script = srv["args"][0].replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
    env = {**os.environ, "AIBF_HOME": str(tmp_path / "home"), "PYTHONUTF8": "1", "AIBF_NO_GH": "1"}
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    r = subprocess.run([sys.executable, "-P", script, "mcp"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                       capture_output=True, text=True, timeout=60, env=env, cwd=tmp_path)
    replies = [json.loads(line) for line in r.stdout.splitlines() if line.strip().startswith("{")]
    by_id = {m.get("id"): m for m in replies}
    assert by_id[1]["result"]["serverInfo"]["name"] == "aibf", (r.stdout, r.stderr)
    names = [t["name"] for t in by_id[2]["result"]["tools"]]
    assert "check_post" in names and "gate_check" in names and "read_public" in names
    assert not any("handle" in n or "username" in n for n in names)


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell")
def test_install_sh_runs_from_a_clone_in_dry_run(tmp_path):
    sh = shutil.which("sh")
    assert subprocess.run([sh, "-n", str(ROOT / "install.sh")]).returncode == 0
    r = subprocess.run([sh, str(ROOT / "install.sh"), "--dry-run", "--home", str(tmp_path), "--cli", "skip", "--agents", "all"],
                       capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "[dry-run]" in r.stdout and list(tmp_path.iterdir()) == []


@pytest.mark.skipif(shutil.which("powershell") is None and shutil.which("pwsh") is None, reason="no PowerShell")
def test_install_ps1_parses_and_runs_from_a_clone_in_dry_run(tmp_path):
    ps = shutil.which("pwsh") or shutil.which("powershell")
    parse = ("$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile("
             f"'{ROOT / 'install.ps1'}',[ref]$t,[ref]$e); if ($e.Count) {{ $e; exit 1 }}")
    assert subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", parse], capture_output=True, text=True, timeout=120).returncode == 0
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "install.ps1"), "--dry-run", "--home", str(tmp_path),
                        "--cli", "skip", "--agents", "all"], capture_output=True, text=True, timeout=180, cwd=tmp_path)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "[dry-run]" in r.stdout and list(tmp_path.iterdir()) == []


def test_every_agent_the_readme_lists_as_wired_has_a_file():
    """The README's per-agent rows name files; if one is renamed or dropped this fails."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for needed in (".cursor/rules/aibf.mdc", "GEMINI.md", ".github/copilot-instructions.md", ".mcp.json", "install.sh", "install.ps1"):
        assert needed in readme, f"README does not mention {needed}"
        assert (ROOT / needed).is_file(), needed
