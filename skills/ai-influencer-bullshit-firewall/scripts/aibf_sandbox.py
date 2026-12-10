"""Optional container sandbox for the analysis phase (--sandbox docker).

The container runs a copy of the AIBF scripts that ships with this skill (never anything from the
quarantine) against the quarantine directory, which is mounted read-only. Flags:
  --network none --read-only --cap-drop ALL --security-opt no-new-privileges
plus a non-root user, a pid limit, a memory limit, a CPU limit and a small noexec tmpfs.
The image is never pulled: if it is not present locally, the sandbox is skipped with a warning and
the analysis runs in normal (still static, still network-free) mode.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent


def _which(name: str) -> str | None:
    """PATH lookup that never finds a program in the current directory (aibf_safety.which)."""
    if "aibf_safety" not in sys.modules:
        spec = importlib.util.spec_from_file_location("aibf_safety", SCRIPTS_DIR / "aibf_safety.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["aibf_safety"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["aibf_safety"].which(name)

DEFAULT_IMAGE = "python:3.12-slim"


class SandboxUnavailable(Exception):
    pass


def docker_status() -> tuple[bool, str]:
    exe = _which("docker")
    if not exe:
        return False, "docker is not installed or not on PATH"
    try:
        r = subprocess.run([exe, "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True, timeout=20,
                           cwd=tempfile.gettempdir())
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"docker did not respond: {e}"
    if r.returncode != 0:
        return False, "docker is installed but the daemon is not reachable"
    return True, exe


def _image_present(exe: str, image: str) -> bool:
    try:
        r = subprocess.run([exe, "image", "inspect", image], capture_output=True, text=True, timeout=30, cwd=tempfile.gettempdir())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def build_command(exe: str, image: str, quarantine: Path, scripts_copy: Path, mode: str) -> list[str]:
    uid = getattr(os, "getuid", lambda: 65534)()
    gid = getattr(os, "getgid", lambda: 65534)()
    if uid == 0:
        uid, gid = 65534, 65534
    return [
        exe, "run", "--rm", "--pull", "never",
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "128",
        "--memory", "1g", "--memory-swap", "1g",
        "--cpus", "1",
        "--user", f"{uid}:{gid}",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--mount", f"type=bind,src={quarantine.resolve()},dst=/quarantine,readonly",
        "--mount", f"type=bind,src={scripts_copy.resolve()},dst=/aibf,readonly",
        "--workdir", "/tmp",
        "--env", "PYTHONDONTWRITEBYTECODE=1",
        "--env", "HOME=/tmp",
        image,
        "python", "-I", "/aibf/aibf_sandbox_entry.py", mode, "/quarantine",
    ]


def _copy_scripts(dst: Path) -> None:
    for name in ("aibf.py", "aibf_trace.py", "aibf_verify.py", "aibf_quarantine.py", "aibf_score.py", "aibf_safety.py"):
        shutil.copy2(SCRIPTS_DIR / name, dst / name)
    if (SCRIPTS_DIR / "aibf_rules").is_dir():
        shutil.copytree(SCRIPTS_DIR / "aibf_rules", dst / "aibf_rules")
    (dst / "aibf_sandbox_entry.py").write_text(ENTRY, encoding="utf-8")


ENTRY = '''"""Runs inside the sandbox container. Imports only the AIBF scripts mounted next to it."""
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mode, root = sys.argv[1], Path(sys.argv[2])
Q = _load("aibf_quarantine")
with Q.offline_analysis():
    if mode == "deep":
        T = _load("aibf_trace")
        out = T.deep_audit(root, {})
    else:
        E = _load("aibf")
        out = E.audit_tree(root)
out["sandbox"] = {"mode": "docker", "network": "none"}
print(json.dumps(out, ensure_ascii=False))
'''


def run_sandboxed(quarantine: Path, mode: str = "audit", timeout: int = 900) -> dict:
    """Run the static analysis in a locked-down container. Raises SandboxUnavailable with a reason
    when docker or the image is missing, so the caller can fall back to normal mode."""
    ok, info = docker_status()
    if not ok:
        raise SandboxUnavailable(info)
    exe = info
    image = os.environ.get("AIBF_SANDBOX_IMAGE", DEFAULT_IMAGE)
    if not _image_present(exe, image):
        raise SandboxUnavailable(f"sandbox image {image!r} is not present locally (AIBF never pulls images)")
    with tempfile.TemporaryDirectory(prefix="aibf-sandbox-") as tmp:
        scripts_copy = Path(tmp) / "aibf"
        scripts_copy.mkdir()
        _copy_scripts(scripts_copy)
        cmd = build_command(exe, image, quarantine, scripts_copy, mode)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                               cwd=tmp)
        except subprocess.TimeoutExpired:
            raise SandboxUnavailable("sandbox timed out") from None
        except OSError as e:
            raise SandboxUnavailable(f"sandbox failed to start: {e}") from None
    if r.returncode != 0:
        raise SandboxUnavailable(f"sandbox exited with {r.returncode}: {r.stderr.strip()[-300:]}")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise SandboxUnavailable("sandbox returned invalid JSON") from None
