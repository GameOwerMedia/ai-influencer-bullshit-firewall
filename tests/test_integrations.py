"""The per-agent files the README promises exist and work: Cursor rule, Gemini CLI context, Copilot instructions, the
plugin's MCP config (the server really starts and answers), and the one-line installers."""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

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


def _talk_to_stdio_server(argv, messages, *, env, cwd, timeout=60):
    """Act as a protocol client: send one message at a time and wait for the reply to every request before the next
    message, close stdin only when all replies are in, and return (replies by id, stderr). A server reads a closed
    stdin as the end of the session, so writing everything at once and closing the pipe races its answers: whether
    the last reply is written before the session ends depends on the speed of the runner."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", env=env, cwd=cwd)
    lines, errors = queue.Queue(), []

    def read_stdout():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)                                  # the server closed its output

    readers = [threading.Thread(target=read_stdout, daemon=True),
               threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)]
    for reader in readers:
        reader.start()
    replies, deadline = {}, time.monotonic() + timeout
    try:
        for msg in messages:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            while "id" in msg and msg["id"] not in replies:
                try:
                    line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
                except queue.Empty:
                    line = None
                if line is None:
                    raise AssertionError(f"no reply to {msg.get('method')} (id {msg['id']}); got {sorted(replies)}; stderr: {''.join(errors)}")
                if line.strip().startswith("{"):
                    got = json.loads(line)
                    if "id" in got and "method" not in got:
                        replies[got["id"]] = got
        proc.stdin.close()
        proc.wait(timeout=max(1, deadline - time.monotonic()))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        for reader in readers:
            reader.join(timeout=10)
        proc.stdout.close()
        proc.stderr.close()
    return replies, "".join(errors)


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
    by_id, stderr = _talk_to_stdio_server([sys.executable, "-P", script, "mcp"], msgs, env=env, cwd=tmp_path)
    assert by_id[1]["result"]["serverInfo"]["name"] == "aibf", (by_id, stderr)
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
