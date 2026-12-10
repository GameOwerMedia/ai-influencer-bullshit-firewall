"""Installer: temp home, no network, no CLI install. Covers every agent target, idempotence, merge safety and uninstall."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import importlib.util
import sys

from conftest import SCRIPT

_spec = importlib.util.spec_from_file_location("aibf_install", SCRIPT.parent / "aibf_install.py")
INS = importlib.util.module_from_spec(_spec)
sys.modules["aibf_install"] = INS
_spec.loader.exec_module(INS)


def run(*argv, env=None):
    out = io.StringIO()
    old = dict(os.environ)
    os.environ["AIBF_INSTALL_NO_PATH"] = "1"
    os.environ.update(env or {})
    try:
        with contextlib.redirect_stdout(out):
            code = INS.main(list(argv))
    finally:
        os.environ.clear(); os.environ.update(old)
    return code, out.getvalue()


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, *extra):
        return run("--home", str(self.h), "--cli", "skip", *extra)

    def test_detects_only_installed_agents(self):
        (self.h / ".codex").mkdir(); (self.h / ".cursor").mkdir()
        code, out = self.go()
        self.assertEqual(code, 0)
        self.assertIn("agents: codex, cursor", out)
        self.assertTrue((self.h / ".codex" / "AGENTS.md").is_file())
        self.assertTrue((self.h / ".cursor" / "mcp.json").is_file())
        self.assertFalse((self.h / ".claude").exists())
        self.assertFalse((self.h / ".gemini").exists())

    def test_every_target(self):
        code, out = self.go("--agents", "all", "--mcp-command", "aibf mcp")
        self.assertEqual(code, 0)
        skill = self.h / ".claude" / "skills" / "ai-influencer-bullshit-firewall"
        self.assertTrue((skill / "SKILL.md").is_file() and (skill / "scripts" / "aibf.py").is_file() and (skill / "scripts" / "aibf_rules" / "aibf.yar").is_file())
        self.assertFalse(list(skill.rglob("__pycache__")))
        self.assertTrue((self.h / ".aibf" / "skill" / "SKILL.md").is_file())
        for f in (".codex/AGENTS.md", ".gemini/GEMINI.md"):
            t = (self.h / f).read_text(encoding="utf-8")
            self.assertIn("aibf:begin", t); self.assertIn("UNVERIFIED or UNREACHABLE", t)
        self.assertIn('[mcp_servers.aibf]\ncommand = "aibf"\nargs = ["mcp"]', (self.h / ".codex" / "config.toml").read_text(encoding="utf-8"))
        for f in (".gemini/settings.json", ".cursor/mcp.json"):
            self.assertEqual(json.loads((self.h / f).read_text(encoding="utf-8"))["mcpServers"]["aibf"], {"command": "aibf", "args": ["mcp"]})
        self.assertTrue(any(self.h.rglob("claude_desktop_config.json")))

    def test_python_fallback_entry_points_at_the_copied_script(self):
        self.go("--agents", "cursor")
        e = json.loads((self.h / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["aibf"]
        self.assertTrue(e["args"][0].endswith(".aibf/skill/scripts/aibf.py") and e["args"][1] == "mcp")
        self.assertTrue(Path(e["args"][0]).is_file())

    def test_idempotent_and_keeps_existing_content(self):
        (self.h / ".gemini").mkdir()
        (self.h / ".gemini" / "GEMINI.md").write_text("# mine\nkeep me\n", encoding="utf-8")
        (self.h / ".gemini" / "settings.json").write_text(json.dumps({"theme": "x", "mcpServers": {"other": {"command": "o"}}}), encoding="utf-8")
        for _ in range(2):
            self.go("--agents", "gemini", "--mcp-command", "aibf mcp")
        md = (self.h / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
        self.assertEqual(md.count("aibf:begin"), 1)
        self.assertIn("keep me", md)
        js = json.loads((self.h / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual((js["theme"], js["mcpServers"]["other"]["command"], js["mcpServers"]["aibf"]["command"]), ("x", "o", "aibf"))
        self.assertTrue((self.h / ".gemini" / "settings.json.aibf-bak").is_file())

    def test_invalid_json_is_never_overwritten(self):
        (self.h / ".cursor").mkdir()
        (self.h / ".cursor" / "mcp.json").write_text("{ not json", encoding="utf-8")
        code, out = self.go("--agents", "cursor")
        self.assertEqual(code, 0)
        self.assertEqual((self.h / ".cursor" / "mcp.json").read_text(encoding="utf-8"), "{ not json")
        self.assertIn("left untouched", out)

    def test_project_gets_cursor_rule_and_agents_md(self):
        proj = self.h / "proj"; proj.mkdir()
        self.go("--agents", "cursor", "--project", str(proj))
        rule = (proj / ".cursor" / "rules" / "aibf.mdc").read_text(encoding="utf-8")
        self.assertTrue(rule.startswith("---\ndescription:"))
        self.assertIn("SKILL.md", rule)
        self.assertIn("aibf:begin", (proj / "AGENTS.md").read_text(encoding="utf-8"))

    def test_dry_run_changes_nothing(self):
        code, out = self.go("--agents", "all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(list(self.h.iterdir()), [])
        self.assertIn("[dry-run]", out)

    def test_uninstall_removes_what_was_added(self):
        (self.h / ".gemini").mkdir()
        (self.h / ".gemini" / "GEMINI.md").write_text("# mine\n", encoding="utf-8")
        self.go("--agents", "all", "--mcp-command", "aibf mcp")
        code, out = self.go("--uninstall")
        self.assertEqual(code, 0)
        self.assertEqual((self.h / ".gemini" / "GEMINI.md").read_text(encoding="utf-8").strip(), "# mine")
        self.assertFalse((self.h / ".claude" / "skills" / "ai-influencer-bullshit-firewall").exists())
        self.assertFalse((self.h / ".aibf" / "skill").exists())
        self.assertNotIn("aibf", json.loads((self.h / ".cursor" / "mcp.json").read_text(encoding="utf-8")).get("mcpServers", {}))
        self.assertFalse((self.h / ".codex" / "AGENTS.md").exists())

    def test_unknown_agent_is_an_error(self):
        code, _ = self.go("--agents", "nope")
        self.assertEqual(code, 2)

    def test_installed_skill_runs(self):
        import subprocess, sys
        self.go("--agents", "claude")
        s = self.h / ".claude" / "skills" / "ai-influencer-bullshit-firewall" / "scripts" / "aibf.py"
        env = {**os.environ, "AIBF_HOME": str(self.h / "state"), "PYTHONUTF8": "1"}
        r = subprocess.run([sys.executable, "-P", str(s), "--version"], capture_output=True, text=True, timeout=60, env=env, cwd=self.h)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("aibf "))
        r = subprocess.run([sys.executable, "-P", str(s), "doctor"], capture_output=True, text=True, timeout=60, env=env, cwd=self.h)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"aibf.yar": true', r.stdout)

    def test_failed_copy_skill_keeps_existing_skill(self):
        from unittest import mock
        self.go("--agents", "claude")
        dest = self.h / ".aibf" / "skill"
        marker = dest / "KEEP_ME.txt"
        marker.write_text("existing", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.object(INS.shutil, "copytree", side_effect=OSError("disk full")), contextlib.redirect_stderr(err):
            code, _ = self.go("--agents", "claude")
        self.assertEqual(code, 2)
        self.assertIn("disk full", err.getvalue())
        self.assertTrue(marker.is_file() and marker.read_text(encoding="utf-8") == "existing")

    def test_refuses_dir_link_on_install_and_uninstall(self):
        import subprocess
        outside = self.h / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("name: ai-influencer-bullshit-firewall\n", encoding="utf-8")
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (self.h / ".claude" / "skills").mkdir(parents=True)
        link = self.h / ".claude" / "skills" / "ai-influencer-bullshit-firewall"
        if os.name == "nt":
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, text=True)
            if r.returncode != 0:
                self.skipTest("cannot create junction")
        else:
            link.symlink_to(outside, target_is_directory=True)
        for extra in (("--agents", "claude"), ("--uninstall",)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code, _ = self.go(*extra)
            self.assertEqual(code, 2)
            self.assertIn("symlink or junction", err.getvalue())
            self.assertTrue((outside / "keep.txt").is_file())
        # Also refuse a linked config directory (.codex -> outside).
        codex_link = self.h / ".codex"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(codex_link), str(outside)], capture_output=True, text=True)
        else:
            codex_link.symlink_to(outside, target_is_directory=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.go("--agents", "codex")
        self.assertEqual(code, 2)
        self.assertFalse((outside / "AGENTS.md").exists())

    def test_non_dict_mcp_servers_left_untouched(self):
        (self.h / ".cursor").mkdir()
        for raw in ('{"mcpServers": null}', '{"mcpServers": []}'):
            p = self.h / ".cursor" / "mcp.json"
            p.write_text(raw, encoding="utf-8")
            code, out = self.go("--agents", "cursor")
            self.assertEqual(code, 0)
            self.assertEqual(p.read_text(encoding="utf-8"), raw)
            self.assertIn("left untouched", out)
            code, out = self.go("--uninstall")
            self.assertEqual(code, 0)
            self.assertEqual(p.read_text(encoding="utf-8"), raw)

    def test_non_utf8_agents_md_exits_2_cleanly(self):
        (self.h / ".codex").mkdir()
        (self.h / ".codex" / "AGENTS.md").write_bytes(b"\xff\xfe\x00bad")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.go("--agents", "codex")
        self.assertEqual(code, 2)
        self.assertIn("error:", err.getvalue())

    def test_install_cli_ignores_planted_cwd_binary_and_uses_neutral_cwd(self):
        import subprocess
        from unittest import mock
        plant = self.h / "hostile"
        plant.mkdir()
        for n in ("pipx", "pipx.exe", "pipx.cmd"):
            f = plant / n
            f.write_text("echo planted\n", encoding="utf-8")
            f.chmod(0o755)
        old_cwd = os.getcwd()
        try:
            os.chdir(plant)
            code, out = run("--home", str(self.h), "--cli", "pipx", "--agents", "cursor",
                            env={"PATH": os.pathsep.join([".", "", str(self.h / "empty")])})
            self.assertEqual(code, 2)
            self.assertIn("not found", out)
            # When pipx is on an absolute PATH dir, subprocess.run receives the absolute path and a neutral cwd.
            fake_bin = self.h / "bin"
            fake_bin.mkdir()
            exe = fake_bin / ("pipx.exe" if os.name == "nt" else "pipx")
            exe.write_text("x", encoding="utf-8")
            exe.chmod(0o755)
            seen = {}
            def fake_run(cmd, **kw):
                seen["cmd"] = cmd
                seen["cwd"] = kw.get("cwd")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            with mock.patch.object(INS.subprocess, "run", side_effect=fake_run):
                code, _ = run("--home", str(self.h), "--cli", "pipx", "--agents", "cursor", env={"PATH": str(fake_bin)})
            self.assertEqual(code, 0)
            self.assertEqual(Path(seen["cmd"][0]).resolve(), exe.resolve())
            self.assertTrue(seen["cwd"] and Path(seen["cwd"]).resolve() != plant.resolve())
            # TimeoutExpired produces a clean non-zero exit (2), no traceback.
            with mock.patch.object(INS.subprocess, "run", side_effect=subprocess.TimeoutExpired(["pipx"], 900)):
                code, out = run("--home", str(self.h), "--cli", "pipx", "--agents", "cursor", env={"PATH": str(fake_bin)})
            self.assertEqual(code, 2)
            self.assertIn("timed out", out)
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
