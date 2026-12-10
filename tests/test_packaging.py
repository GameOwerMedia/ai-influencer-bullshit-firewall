"""`pip install .` ships everything the scripts load at run time: every module, and the aibf_rules data files.
Builds a wheel from a copy of the repository (the working tree is never touched), installs it into a temporary
folder and runs it from there."""
import ast
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from conftest import ROOT

SCRIPTS = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def _setuptools_can_build_wheels() -> bool:
    try:
        import setuptools  # noqa: F401
        from setuptools.command import bdist_wheel  # noqa: F401
        return True
    except ImportError:
        return False


@pytest.fixture(scope="module")
def wheel(tmp_path_factory):
    if not _setuptools_can_build_wheels():
        pytest.skip("setuptools with bdist_wheel is not installed")
    work = tmp_path_factory.mktemp("wheel")
    src = work / "src"
    src.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(ROOT / name, src / name)
    shutil.copytree(ROOT / "skills", src / "skills", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    out = work / "out"
    r = subprocess.run([sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "--no-build-isolation", "-q", "-w", str(out)],
                       cwd=src, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        pytest.skip(f"cannot build a wheel here: {r.stderr.strip()[-300:]}")
    wheels = list(out.glob("*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


def test_the_wheel_ships_every_module_and_the_rule_files(wheel):
    names = set(zipfile.ZipFile(wheel).namelist())
    modules = {p.name for p in SCRIPTS.glob("aibf*.py")}
    assert modules <= names, sorted(modules - names)
    for data in ("aibf_rules/aibf.yar", "aibf_rules/popular.txt"):
        assert data in names, f"{data} is missing from the wheel: {sorted(n for n in names if not n.endswith('.dist-info'))}"


def test_every_script_the_engine_loads_is_in_pyproject():
    """A module that is loaded by file name next to aibf.py must be listed in py-modules, or an installed copy breaks."""
    import tomllib
    listed = set(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["py-modules"])
    on_disk = {p.stem for p in SCRIPTS.glob("aibf*.py")}
    assert on_disk == listed, (sorted(on_disk - listed), sorted(listed - on_disk))


def test_an_installed_copy_uses_the_rule_files_and_runs(wheel, tmp_path):
    target = tmp_path / "site"
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-index", "--no-warn-script-location", "-q",
                        "--target", str(target), str(wheel)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIBF_", "PYTHON"))}
    env.update({"AIBF_HOME": str(tmp_path / "home"), "PYTHONUTF8": "1", "AIBF_NO_GH": "1"})
    probe = (f"import sys; sys.path.insert(0, {str(target)!r}); import aibf_trace as T\n"
             "print(T.RULES_FILE.is_file(), T.POPULAR_FILE.is_file(), len(T.popular_names()) > len(T.POPULAR))")
    r = subprocess.run([sys.executable, "-P", "-c", probe], capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[-3:] == ["True", "True", "True"], r.stdout
    v = subprocess.run([sys.executable, "-P", str(target / "aibf.py"), "--version"], capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    assert v.returncode == 0 and v.stdout.startswith("aibf "), v.stderr
    fixture = tmp_path / "repo"
    fixture.mkdir()
    (fixture / "package.json").write_text('{"name": "reqeusts"}', encoding="utf-8")   # one edit from a name in popular.txt
    a = subprocess.run([sys.executable, "-P", str(target / "aibf.py"), "deep-audit", str(fixture), "--offline"],
                       capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    assert a.returncode == 0 and "typosquatting" in a.stdout, a.stderr or a.stdout


def test_doctor_reports_the_rule_files(aibf, capsys):
    aibf.main(["doctor"])
    out = capsys.readouterr().out
    assert '"aibf.yar": true' in out and '"popular.txt": true' in out
