import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import SCRIPT
from fixture_repo import build_fixture


@pytest.fixture
def report(aibf, tmp_path):
    return aibf.audit_tree(build_fixture(tmp_path / "repo"))


def files_in(bucket):
    return sorted({h.split(":", 1)[0] for h in bucket})


def test_nothing_is_executed(report):
    assert report["executed"] is False


def test_docs_and_code_are_bucketed_apart(report):
    hits = report["hits"]
    assert files_in(hits["pipe_to_shell:code"]) == ["scripts/setup.sh"]
    assert files_in(hits["pipe_to_shell:docs"]) == ["README.md"]


def test_code_patterns(report):
    hits = report["hits"]
    assert files_in(hits["process_spawn:code"]) == ["src/render.py"]
    assert files_in(hits["exfiltration:code"]) == ["src/report.js"]
    assert files_in(hits["env_harvest:code"]) == ["src/report.js"]
    # A .txt file is prose, so the secret-shaped string lands in the docs bucket.
    assert files_in(hits["secrets_in_repo:docs"]) == ["config/example.env.txt"]


def test_secrets_are_redacted_in_the_report(report):
    hit = report["hits"]["secrets_in_repo:docs"][0]
    assert hit == "config/example.env.txt:1: 'AKIA...[redacted]'"
    assert "EXAMPLEFIXTURE" not in json.dumps(report)


def test_hit_points_at_line(report):
    hit = report["hits"]["pipe_to_shell:code"][0]
    assert hit.startswith("scripts/setup.sh:3: ")


def test_vendored_and_minified_are_skipped(report):
    assert report["vendored_unscanned"] == ["dist/app.min.js", "vendor/lib.js"]
    assert "eval_exec:code" not in report["hits"]


def test_git_dir_is_ignored(report):
    assert report["files"] == 12
    assert all(".git/" not in h for bucket in report["hits"].values() for h in bucket)


def test_inventory_of_risky_files(report):
    assert report["install_scripts"] == {"package.json": {"postinstall": "node scripts/setup.js"}}
    assert report["binaries"] == ["bin/helper.exe"]
    assert report["license_file"] == "LICENSE"
    assert report["skills"] == ["SKILL.md"]
    assert report["hook_or_plugin_files"] == ["hooks/hooks.json"]


def test_large_files_are_listed_not_scanned(aibf, tmp_path, monkeypatch):
    root = build_fixture(tmp_path / "repo")
    monkeypatch.setattr(aibf, "MAX_SCAN_BYTES", 100)
    rep = aibf.audit_tree(root)
    assert "README.md" in rep["large_files_not_scanned"]
    assert "pipe_to_shell:docs" not in rep["hits"]


def test_files_the_os_refuses_are_listed(aibf, tmp_path, monkeypatch):
    root = build_fixture(tmp_path / "repo")
    real = Path.read_text

    def refuse(self, *a, **k):
        if self.name == "render.py":
            raise PermissionError(22, "Invalid argument (blocked by antivirus)")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", refuse)
    rep = aibf.audit_tree(root)
    assert rep["blocked_by_os_or_antivirus"] == ["src/render.py"]
    assert "process_spawn:code" not in rep["hits"]


def test_symlinks_are_not_followed(aibf, tmp_path):
    root = build_fixture(tmp_path / "repo")
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("-----BEGIN " + "PRIVATE KEY-----\ninert\n", encoding="utf-8")
    try:
        os.symlink(outside, root / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    rep = aibf.audit_tree(root)
    assert rep["symlinks_not_followed"] == ["link.txt"]
    assert all("link.txt" not in h for bucket in rep["hits"].values() for h in bucket)


def test_hits_per_bucket_are_capped(aibf, tmp_path):
    root = tmp_path / "many"
    root.mkdir()
    (root / "a.py").write_text("import subprocess\n" + "subprocess.run(['x'])\n" * 60, encoding="utf-8")
    rep = aibf.audit_tree(root)
    assert len(rep["hits"]["process_spawn:code"]) == aibf.HITS_PER_BUCKET


def test_audit_cli_writes_json(tmp_path, clean_env):
    root = build_fixture(tmp_path / "repo")
    out = tmp_path / "audit.json"
    r = subprocess.run([sys.executable, str(SCRIPT), "audit", str(root), "--out", str(out)],
                       capture_output=True, text=True, encoding="utf-8", env=clean_env, timeout=120)
    assert r.returncode == 0, r.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["executed"] is False
    assert "pipe_to_shell:code" in data["hits"]
    assert json.loads(r.stdout)["files"] == data["files"]


def test_audit_cli_rejects_missing_dir(tmp_path, clean_env):
    r = subprocess.run([sys.executable, str(SCRIPT), "audit", str(tmp_path / "nope")],
                       capture_output=True, text=True, encoding="utf-8", env=clean_env, timeout=120)
    assert r.returncode != 0 and "not a directory" in r.stderr
