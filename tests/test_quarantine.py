"""Quarantine hardening: safe extraction of synthetic malicious archives, network-free analysis,
optional docker sandbox command. Everything here is offline and nothing from an archive is executed."""
import io
import json
import os
import socket
import stat
import sys
import tarfile
import types
from pathlib import Path

import pytest

from conftest import SCRIPT

SCRIPTS = SCRIPT.parent


def _load(name):
    import importlib.util
    key = "aibf_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, SCRIPTS / ("aibf_" + name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


Q = _load("quarantine")
S = _load("sandbox")


def make_tar(path: Path, entries, compress=True):
    """entries: list of (name, kind, payload). kind: file | symlink | hardlink | dir."""
    mode = "w:gz" if compress else "w"
    with tarfile.open(path, mode) as tf:
        for name, kind, payload in entries:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode()
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = payload
                tf.addfile(ti)
            elif kind == "hardlink":
                ti.type = tarfile.LNKTYPE
                ti.linkname = payload
                tf.addfile(ti)
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
    return path


# ------------------------------------------------------------------ sources

@pytest.mark.parametrize("text,host,kind,rid", [
    ("owner/repo", "github", None, "owner/repo"),
    ("https://github.com/owner/repo", "github", None, "owner/repo"),
    ("https://github.com/owner/repo.git", "github", None, "owner/repo"),
    ("https://huggingface.co/owner/model", "huggingface", "models", "owner/model"),
    ("https://huggingface.co/datasets/owner/ds", "huggingface", "datasets", "owner/ds"),
    ("https://huggingface.co/spaces/owner/sp", "huggingface", "spaces", "owner/sp"),
    ("hf:owner/model", "huggingface", "models", "owner/model"),
])
def test_parse_source_ok(text, host, kind, rid):
    s = Q.parse_source(text)
    assert (s["host"], s["kind"], s["id"]) == (host, kind, rid)


@pytest.mark.parametrize("text", [
    "http://github.com/owner/repo", "https://evil.example/owner/repo", "https://" + "user:pw" + chr(64) + "github.com/o/r",
    "https://github.com:8443/o/r", "https://github.com/../x", "owner/..", "../x", "a/b/c", "",
    "file:///etc/passwd", "git" + chr(64) + "github.com:o/r.git",
])
def test_parse_source_refuses(text):
    with pytest.raises(Q.QuarantineError):
        Q.parse_source(text)


# ------------------------------------------------------------------ path checks

@pytest.mark.parametrize("name", [
    "/etc/passwd", "../evil", "a/../../evil", "..\\evil", "C:" + "/Windows/evil", "C:" + chr(92) + "evil",
    chr(92) * 2 + "server" + chr(92) + "share" + chr(92) + "x", "a/\x00b", "dir/NUL", "dir/con.txt", "trail. ", "a:b",
])
def test_unsafe_paths_refused(name):
    assert Q.safe_relative_path(name) is None, name


@pytest.mark.parametrize("name,expect", [
    ("a/b.py", "a/b.py"), ("./a/b.py", "a/b.py"), ("repo-abc/src/x.js", "repo-abc/src/x.js"),
])
def test_safe_paths_kept(name, expect):
    assert Q.safe_relative_path(name) == expect


# ------------------------------------------------------------------ malicious archives

def test_path_traversal_entries_are_rejected(tmp_path):
    arc = make_tar(tmp_path / "trav.tar.gz", [
        ("repo-1/ok.py", "file", "print('ok')\n"),
        ("../../escape.txt", "file", "pwned"),
        ("repo-1/../../escape2.txt", "file", "pwned"),
        ("/abs/escape3.txt", "file", "pwned"),
    ])
    dest = tmp_path / "q"
    rep = Q.safe_extract_tar(arc, dest)
    assert rep.files == 1
    assert len(rep.rejected) == 3
    assert (dest / "ok.py").read_text() == "print('ok')\n"
    for bad in ("escape.txt", "escape2.txt", "escape3.txt"):
        assert not (tmp_path / bad).exists()
        assert not (tmp_path.parent / bad).exists()
    assert not Path("/abs/escape3.txt").exists()


def test_symlink_and_hardlink_escape_are_skipped_and_recorded(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    arc = make_tar(tmp_path / "links.tar.gz", [
        ("repo-1/real.py", "file", "x = 1\n"),
        ("repo-1/link_abs", "symlink", str(outside / "secret.txt")),
        ("repo-1/link_rel", "symlink", "../../../../outside/secret.txt"),
        ("repo-1/dirlink", "symlink", str(outside)),
        ("repo-1/hard", "hardlink", "repo-1/real.py"),
    ])
    dest = tmp_path / "q"
    rep = Q.safe_extract_tar(arc, dest)
    assert rep.files == 1
    reasons = sorted(s["reason"].split(" ")[0] for s in rep.skipped)
    assert reasons == ["hardlink", "symlink", "symlink", "symlink"]
    names = {p.name for p in dest.iterdir()}
    assert names == {"real.py"}
    assert not any(p.is_symlink() for p in dest.rglob("*"))


def test_parent_symlink_cannot_redirect_writes(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    # a symlink entry that comes first, then a file "under" it: the symlink is skipped so the
    # directory is created as a real directory and the file stays inside the quarantine
    arc = make_tar(tmp_path / "p.tar.gz", [
        ("repo-1/d", "symlink", str(outside)),
        ("repo-1/d/inside.txt", "file", "data"),
    ])
    dest = tmp_path / "q"
    Q.safe_extract_tar(arc, dest)
    assert (dest / "d" / "inside.txt").read_text() == "data"
    assert not (outside / "inside.txt").exists()


def test_zip_bomb_ratio_is_stopped(tmp_path):
    bomb = b"\0" * (15 * 1024 * 1024)  # 15 MB of zeros compresses to a few KB
    arc = make_tar(tmp_path / "bomb.tar.gz", [("repo-1/bomb.bin", "file", bomb)])
    assert arc.stat().st_size < 200_000
    dest = tmp_path / "q"
    with pytest.raises(Q.QuarantineError, match="zip bomb"):
        Q.safe_extract_tar(arc, dest)


def test_many_small_members_ratio_is_stopped(tmp_path):
    chunk = b"\0" * (512 * 1024)
    arc = make_tar(tmp_path / "bomb2.tar.gz", [(f"repo-1/f{i}.bin", "file", chunk) for i in range(12)])
    with pytest.raises(Q.QuarantineError, match="zip bomb"):
        Q.safe_extract_tar(arc, tmp_path / "q")


def test_oversize_file_is_skipped_and_recorded(tmp_path):
    lim = Q.Limits(max_file_bytes=1000)
    arc = make_tar(tmp_path / "big.tar.gz", [
        ("repo-1/small.py", "file", "ok"),
        ("repo-1/huge.bin", "file", os.urandom(5000)),
    ])
    rep = Q.safe_extract_tar(arc, tmp_path / "q", lim)
    assert rep.files == 1
    assert any("per-file cap" in s["reason"] and s["path"] == "huge.bin" for s in rep.skipped)
    assert not (tmp_path / "q" / "huge.bin").exists()


def test_total_size_cap(tmp_path):
    lim = Q.Limits(max_total_bytes=3000, max_ratio=10**9)
    arc = make_tar(tmp_path / "t.tar.gz", [(f"repo-1/f{i}.bin", "file", os.urandom(1500)) for i in range(4)])
    with pytest.raises(Q.QuarantineError, match="extracted size"):
        Q.safe_extract_tar(arc, tmp_path / "q", lim)


def test_file_count_cap(tmp_path):
    lim = Q.Limits(max_files=3)
    arc = make_tar(tmp_path / "n.tar.gz", [(f"repo-1/f{i}.txt", "file", "x") for i in range(5)])
    with pytest.raises(Q.QuarantineError, match="more than 3 files"):
        Q.safe_extract_tar(arc, tmp_path / "q", lim)


def test_archive_size_cap(tmp_path):
    arc = make_tar(tmp_path / "a.tar.gz", [("repo-1/f.txt", "file", os.urandom(5000))])
    with pytest.raises(Q.QuarantineError, match="over the cap"):
        Q.safe_extract_tar(arc, tmp_path / "q", Q.Limits(max_archive_bytes=100))


def test_not_a_tar(tmp_path):
    p = tmp_path / "x.tar.gz"
    p.write_bytes(b"not an archive")
    with pytest.raises(Q.QuarantineError, match="not a readable tar"):
        Q.safe_extract_tar(p, tmp_path / "q")


def test_root_level_files_are_not_stripped(tmp_path):
    arc = make_tar(tmp_path / "r.tar.gz", [("README.md", "file", "hi")])
    rep = Q.safe_extract_tar(arc, tmp_path / "q")
    assert rep.files == 1 and (tmp_path / "q" / "README.md").exists()


def test_github_top_folder_is_stripped(tmp_path):
    arc = make_tar(tmp_path / "g.tar.gz", [("repo-abc123/", "dir", None), ("repo-abc123/a.py", "file", "1")])
    rep = Q.safe_extract_tar(arc, tmp_path / "q")
    assert rep.stripped_prefix == "repo-abc123"
    assert (tmp_path / "q" / "a.py").exists()


# ------------------------------------------------------------------ read-only + orchestration

def _fake_download(arc: Path):
    def dl(url, dest, cap, hosts, suffixes=()):
        assert url.startswith("https://codeload.github.com/") and url.endswith("/tar.gz/HEAD")
        data = arc.read_bytes()
        dest.write_bytes(data)
        return len(data)
    return dl


def test_fetch_into_quarantine_is_read_only_and_cached(tmp_path, monkeypatch):
    arc = make_tar(tmp_path / "src.tar.gz", [("repo-1/a.py", "file", "x = 1\n"), ("repo-1/sub/b.md", "file", "b")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc))
    src = Q.parse_source("owner/repo")
    meta = Q.fetch_into_quarantine(src, tmp_path / "home")
    q = Q.quarantine_dir(tmp_path / "home", src)
    assert q.name == "owner__repo" and (q / "a.py").exists()
    assert meta["git_used"] is False and meta["method"] == "github-archive-tarball" and meta["read_only"] is True
    mode = (q / "a.py").stat().st_mode
    if os.name != "nt":
        assert not (mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH | stat.S_IXUSR))
    again = Q.fetch_into_quarantine(src, tmp_path / "home")
    assert again.get("cached") is True
    Q.remove_tree(q)


def test_failed_extraction_leaves_no_partial_quarantine(tmp_path, monkeypatch):
    bomb = b"\0" * (20 * 1024 * 1024)
    arc = make_tar(tmp_path / "bomb.tar.gz", [("repo-1/bomb.bin", "file", bomb)])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc))
    src = Q.parse_source("owner/repo")
    with pytest.raises(Q.QuarantineError):
        Q.fetch_into_quarantine(src, tmp_path / "home")
    assert not Q.quarantine_dir(tmp_path / "home", src).exists()
    staging = tmp_path / "home" / "quarantine" / ".staging"
    assert not staging.exists() or not any(staging.iterdir())


def test_download_refuses_hosts_outside_allowlist(tmp_path):
    with pytest.raises(Q.QuarantineError, match="allowlist"):
        Q._download_capped("https://evil.example/x.tar.gz", tmp_path / "x", 1000, Q.GITHUB_ARCHIVE_HOSTS)
    with pytest.raises(Q.QuarantineError, match="allowlist"):
        Q._download_capped("http://codeload.github.com/x.tar.gz", tmp_path / "x", 1000, Q.GITHUB_ARCHIVE_HOSTS)


# ------------------------------------------------------------------ Hugging Face snapshot (mocked API)

def test_hf_snapshot_from_listing(tmp_path, monkeypatch):
    listing = [
        {"type": "directory", "path": "src", "size": 0},
        {"type": "file", "path": "README.md", "size": 5},
        {"type": "file", "path": "src/app.py", "size": 7},
        {"type": "file", "path": "weights.bin", "size": 9_000_000_000, "lfs": {"size": 9_000_000_000}},
        {"type": "file", "path": "../evil", "size": 1},
    ]

    def fake_json(url, cap=0):
        if "/tree/" in url:
            return listing, None
        return {"sha": "a" * 40}, None

    def fake_dl(url, dest, cap, hosts, suffixes=()):
        assert url.startswith("https://huggingface.co/") and "/resolve/" + "a" * 40 + "/" in url
        dest.write_bytes(b"hello!!")
        return 7

    monkeypatch.setattr(Q, "_read_json", fake_json)
    monkeypatch.setattr(Q, "_download_capped", fake_dl)
    rep, extra = Q.fetch_hf_snapshot(Q.parse_source("https://huggingface.co/owner/model"), tmp_path / "q", Q.Limits())
    assert extra["revision"] == "a" * 40
    assert rep.files == 2
    assert any("per-file cap" in s["reason"] for s in rep.skipped)
    assert len(rep.rejected) == 1


# ------------------------------------------------------------------ network-free analysis phase

def test_offline_analysis_blocks_python_sockets():
    with Q.offline_analysis():
        with pytest.raises(Q.NetworkUsedInAnalysis):
            socket.create_connection(("127.0.0.1", 9), timeout=1)
        s = socket.socket()
        try:
            with pytest.raises(Q.NetworkUsedInAnalysis):
                s.connect(("127.0.0.1", 9))
        finally:
            s.close()
    # restored afterwards
    assert socket.socket.connect is Q._REAL_CONNECT


def test_quarantine_python_modules_are_not_imported(aibf, tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    marker = tmp_path / "IMPORTED"
    for name in ("json.py", "os.py", "re.py", "sitecustomize.py", "tarfile.py"):
        (q / name).write_text(f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    (q / "setup.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    old = list(sys.path)
    try:
        sys.path.insert(0, str(q))
        rep = aibf.analyze_quarantine(q)
    finally:
        sys.path[:] = old
    assert rep["executed"] is False
    assert rep["sandbox"]["mode"] == "normal"
    assert not marker.exists()


# ------------------------------------------------------------------ docker sandbox

def test_sandbox_command_has_all_locks(tmp_path):
    cmd = S.build_command("docker", "python:3.12-slim", tmp_path / "q", tmp_path / "s", "audit")
    joined = " ".join(cmd)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--pull never"):
        assert flag in joined
    mounts = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--mount"]
    assert len(mounts) == 2 and all(m.endswith(",readonly") for m in mounts)
    assert "dst=/quarantine,readonly" in mounts[0]
    assert "--user" in cmd and cmd[cmd.index("--user") + 1].split(":")[0] != "0"


def test_sandbox_falls_back_with_warning(aibf, tmp_path, monkeypatch, capsys):
    q = tmp_path / "q"
    q.mkdir()
    (q / "a.py").write_text("eval(x)\n", encoding="utf-8")

    def unavailable(*a, **k):
        raise S.SandboxUnavailable("docker is not installed or not on PATH")

    monkeypatch.setattr(S, "run_sandboxed", unavailable)
    rep = aibf.analyze_quarantine(q, "docker")
    assert rep["sandbox"]["mode"] == "normal" and rep["sandbox"]["requested"] == "docker"
    assert "unavailable" in rep["sandbox"]["warning"]
    assert "unavailable" in capsys.readouterr().err


def test_docker_status_without_docker(monkeypatch):
    monkeypatch.setattr(S, "_which", lambda n: None)
    ok, why = S.docker_status()
    assert ok is False and "docker" in why


# ------------------------------------------------------------------ CLI

def test_cli_quarantine_blocklist_still_first(aibf, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(aibf, "blocked", lambda t: "BLOCK: test")
    monkeypatch.setattr(aibf, "_sibling", lambda n: called.append(n))
    with pytest.raises(SystemExit, match="BLOCK"):
        aibf.cmd_quarantine(types.SimpleNamespace(repo="owner/repo", refresh=False, sandbox="none"))


# ------------------------------------------------------------------ audit L3

def test_file_then_entry_below_it_is_a_quarantine_error_not_a_crash(tmp_path):
    """A member "a" (file) followed by "a/b" raised an unhandled FileExistsError from the extraction."""
    arc = make_tar(tmp_path / "c.tar.gz", [("repo-1/a", "file", "x"), ("repo-1/a/b", "file", "y")])
    dest = tmp_path / "q"
    with pytest.raises(Q.QuarantineError, match="conflicting entries"):
        Q.safe_extract_tar(arc, dest)
    assert not any(p.is_dir() and p.name == "b" for p in dest.rglob("*"))


def test_directory_over_a_file_is_a_quarantine_error(tmp_path):
    arc = make_tar(tmp_path / "d.tar.gz", [("repo-1/a", "file", "x"), ("repo-1/a", "dir", None)])
    with pytest.raises(Q.QuarantineError):
        Q.safe_extract_tar(arc, tmp_path / "q")


def test_a_gzip_bomb_is_stopped_before_the_member_list_is_read(tmp_path, monkeypatch):
    """Listing the members decompresses the whole stream. The size cap is applied to the stream first."""
    lim = Q.Limits(max_total_bytes=1_000_000, max_files=10)
    arc = make_tar(tmp_path / "b.tar.gz", [("repo-1/zeros.bin", "file", b"\0" * (6 * 1024 * 1024))])
    assert arc.stat().st_size < 50_000

    def listing_started(*a, **k):
        raise AssertionError("the member list was read before the stream size was checked")

    monkeypatch.setattr(Q.tarfile, "open", listing_started)
    with pytest.raises(Q.QuarantineError, match="zip bomb"):
        Q.safe_extract_tar(arc, tmp_path / "q", lim)


# ------------------------------------------------------------------ --refresh never destroys the existing copy

def _refresh_setup(tmp_path, monkeypatch):
    arc = make_tar(tmp_path / "v1.tar.gz", [("repo-1/a.py", "file", "x = 1\n"), ("repo-1/README.md", "file", "version one")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc))
    src = Q.parse_source("owner/repo")
    home = tmp_path / "home"
    Q.fetch_into_quarantine(src, home)
    return src, home, Q.quarantine_dir(home, src)


def test_a_failed_refresh_download_keeps_the_existing_copy(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    meta_file = q.parent / f"{q.name}.quarantine.json"
    before_meta = meta_file.read_text(encoding="utf-8")

    def offline(url, dest, cap, hosts, suffixes=()):
        raise Q.QuarantineError("download failed: network unreachable")

    monkeypatch.setattr(Q, "_download_capped", offline)
    with pytest.raises(Q.QuarantineError):
        Q.fetch_into_quarantine(src, home, refresh=True)
    assert (q / "a.py").read_text(encoding="utf-8") == "x = 1\n" and (q / "README.md").exists()
    assert meta_file.read_text(encoding="utf-8") == before_meta
    assert not (q.parent / ".staging").exists() or not any((q.parent / ".staging").iterdir())
    Q.remove_tree(q)


def test_a_failed_refresh_extraction_keeps_the_existing_copy(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    bomb = make_tar(tmp_path / "bomb.tar.gz", [("repo-1/bomb.bin", "file", b"\0" * (20 * 1024 * 1024))])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(bomb))
    with pytest.raises(Q.QuarantineError):
        Q.fetch_into_quarantine(src, home, refresh=True)
    assert (q / "a.py").exists() and not (q / "bomb.bin").exists()
    Q.remove_tree(q)


def test_a_successful_refresh_swaps_in_the_new_copy_and_drops_the_old(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n"), ("repo-2/README.md", "file", "version two")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    meta = Q.fetch_into_quarantine(src, home, refresh=True)
    assert meta.get("cached") is not True and (q / "b.py").exists() and not (q / "a.py").exists()
    assert (q / "README.md").read_text(encoding="utf-8") == "version two"
    staging = q.parent / ".staging"
    assert not staging.exists() or not any(staging.iterdir())
    assert not (q.parent / ".previous" / q.name).exists()
    Q.remove_tree(q)


def test_duplicate_regular_file_members_keep_first_and_record_conflict(tmp_path):
    arc = make_tar(tmp_path / "dup.tar.gz", [
        ("repo-1/README.md", "file", "first body"),
        ("repo-1/README.md", "file", "second body"),
    ])
    dest = tmp_path / "q"
    rep = Q.safe_extract_tar(arc, dest)
    assert rep.files == 1
    assert (dest / "README.md").read_text(encoding="utf-8") == "first body"
    assert any(s["path"] == "README.md" and "conflict" in s["reason"] for s in rep.skipped)


def test_refresh_preserves_previous_when_swap_and_restore_both_fail(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    prev = q.parent / ".previous" / q.name
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_replace = Path.replace

    def flaky_replace(self, target):
        if Path(target) == q:
            raise OSError("locked")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    with pytest.raises(Q.QuarantineError) as ei:
        Q.fetch_into_quarantine(src, home, refresh=True)
    assert "was kept" not in str(ei.value)
    assert not q.exists() and prev.exists() and (prev / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    # Recovery on the next run restores prev back to q.
    monkeypatch.setattr(Path, "replace", real_replace)
    recovered = Q.fetch_into_quarantine(src, home, refresh=False)
    assert recovered.get("cached") is True and q.exists() and not prev.exists()
    assert (q / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    Q.remove_tree(q)


def test_refresh_restores_previous_on_keyboard_interrupt_during_swap(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_replace = Path.replace

    def interrupt_on_tree(self, target):
        if self.name == "tree" and Path(target) == q:
            raise KeyboardInterrupt()
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", interrupt_on_tree)
    with pytest.raises(KeyboardInterrupt):
        Q.fetch_into_quarantine(src, home, refresh=True)
    assert q.exists() and (q / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (q.parent / ".previous" / q.name).exists()
    Q.remove_tree(q)


def test_refresh_restores_previous_when_meta_replace_fails(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    meta_file = q.parent / f"{q.name}.quarantine.json"
    before_meta = meta_file.read_text(encoding="utf-8")
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_replace = Path.replace

    def fail_meta(self, target):
        if Path(target) == meta_file:
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_meta)
    with pytest.raises(Q.QuarantineError, match="previous copy was kept"):
        Q.fetch_into_quarantine(src, home, refresh=True)
    assert (q / "a.py").read_text(encoding="utf-8") == "x = 1\n" and not (q / "b.py").exists()
    assert meta_file.read_text(encoding="utf-8") == before_meta
    Q.remove_tree(q)


def test_startup_recovers_orphaned_previous_in_staging(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    orphan = q.parent / ".staging" / f"{q.name}.1.1" / "previous"
    orphan.parent.mkdir(parents=True)
    os.chmod(q, 0o755)
    q.replace(orphan)
    assert not q.exists()
    meta = Q.fetch_into_quarantine(src, home, refresh=False)
    assert meta.get("cached") is True and q.exists() and (q / "a.py").exists()
    Q.remove_tree(q)


def test_stale_metadata_or_uncommitted_previous_is_not_a_cache_hit(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    meta_file = q.parent / f"{q.name}.quarantine.json"
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    # Metadata older than the tree: must not return cached: true.
    q_mtime = q.stat().st_mtime
    os.utime(meta_file, (q_mtime - 60, q_mtime - 60))
    meta = Q.fetch_into_quarantine(src, home, refresh=False)
    assert meta.get("cached") is not True and (q / "b.py").exists()
    # Uncommitted previous sibling (kill after tree.replace and before meta replace): also not a cache hit.
    prev = q.parent / ".previous" / q.name
    prev.mkdir(parents=True)
    (prev / "old.py").write_text("old", encoding="utf-8")
    v3 = make_tar(tmp_path / "v3.tar.gz", [("repo-3/c.py", "file", "z = 3\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v3))
    meta3 = Q.fetch_into_quarantine(src, home, refresh=False)
    assert meta3.get("cached") is not True and (q / "c.py").exists() and not prev.exists()
    Q.remove_tree(q)


def test_repo_named_dot_previous_is_not_deleted_or_swapped_by_sibling(tmp_path, monkeypatch):
    home = tmp_path / "home"
    src_x = Q.parse_source("owner/x")
    src_xp = Q.parse_source("owner/x.previous")
    arc_x1 = make_tar(tmp_path / "x1.tar.gz", [("x-1/a.py", "file", "x1\n")])
    arc_xp = make_tar(tmp_path / "xp.tar.gz", [("xp-1/p.py", "file", "other\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc_x1))
    Q.fetch_into_quarantine(src_x, home)
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc_xp))
    Q.fetch_into_quarantine(src_xp, home)
    q_x = Q.quarantine_dir(home, src_x)
    q_xp = Q.quarantine_dir(home, src_xp)
    # Refreshing owner/x must not delete owner/x.previous.
    arc_x2 = make_tar(tmp_path / "x2.tar.gz", [("x-2/a.py", "file", "x2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc_x2))
    Q.fetch_into_quarantine(src_x, home, refresh=True)
    assert (q_x / "a.py").read_text(encoding="utf-8") == "x2\n"
    assert q_xp.exists() and (q_xp / "p.py").read_text(encoding="utf-8") == "other\n"
    # When owner/x is missing, startup recovery must not move owner/x.previous into owner/x.
    Q.remove_tree(q_x)
    arc_x3 = make_tar(tmp_path / "x3.tar.gz", [("x-3/a.py", "file", "x3\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc_x3))
    meta3 = Q.fetch_into_quarantine(src_x, home, refresh=False)
    assert meta3.get("cached") is not True
    assert (q_x / "a.py").read_text(encoding="utf-8") == "x3\n" and not (q_x / "p.py").exists()
    assert q_xp.exists() and (q_xp / "p.py").read_text(encoding="utf-8") == "other\n"
    Q.remove_tree(q_x)
    Q.remove_tree(q_xp)


def test_legacy_staging_recovery_ignores_dotted_sibling_repo(tmp_path, monkeypatch):
    home = tmp_path / "home"
    src_x = Q.parse_source("owner/x")
    q_x = Q.quarantine_dir(home, src_x)
    sibling_orphan = q_x.parent / ".staging" / "owner__x.js.1.1" / "previous"
    sibling_orphan.mkdir(parents=True)
    (sibling_orphan / "js.py").write_text("from js\n", encoding="utf-8")
    arc_x = make_tar(tmp_path / "x.tar.gz", [("x-1/a.py", "file", "from x\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(arc_x))
    meta = Q.fetch_into_quarantine(src_x, home, refresh=False)
    assert meta.get("cached") is not True
    assert (q_x / "a.py").read_text(encoding="utf-8") == "from x\n" and not (q_x / "js.py").exists()
    assert (sibling_orphan / "js.py").exists()
    Q.remove_tree(q_x)
    Q.remove_tree(q_x.parent / ".staging")


def test_a_failed_chmod_does_not_skip_the_rollback_when_the_metadata_cannot_be_written(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    meta_file = q.parent / f"{q.name}.quarantine.json"
    before_meta = meta_file.read_text(encoding="utf-8")
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_replace, real_chmod = Path.replace, os.chmod
    state = {"meta_failed": False}

    def fail_meta(self, target):
        if Path(target) == meta_file:
            state["meta_failed"] = True
            raise OSError("disk full")
        return real_replace(self, target)

    def chmod_refuses_after_the_swap(path, mode, *a, **k):
        if state["meta_failed"] and Path(path) == q:
            raise OSError("not permitted")
        return real_chmod(path, mode, *a, **k)

    monkeypatch.setattr(Path, "replace", fail_meta)
    monkeypatch.setattr(os, "chmod", chmod_refuses_after_the_swap)
    with pytest.raises(Q.QuarantineError, match="previous copy was kept"):
        Q.fetch_into_quarantine(src, home, refresh=True)
    monkeypatch.undo()
    assert (q / "a.py").read_text(encoding="utf-8") == "x = 1\n" and not (q / "b.py").exists()
    assert meta_file.read_text(encoding="utf-8") == before_meta
    Q.remove_tree(q)


def test_the_message_says_so_when_the_new_copy_cannot_be_moved_back(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    meta_file = q.parent / f"{q.name}.quarantine.json"
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_replace = Path.replace

    def fail_meta_and_rollback(self, target):
        if Path(target) == meta_file or Path(target).name == "rollback":
            raise OSError("locked")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_meta_and_rollback)
    with pytest.raises(Q.QuarantineError) as ei:
        Q.fetch_into_quarantine(src, home, refresh=True)
    monkeypatch.undo()
    assert "could not move the new copy back" in str(ei.value) and "was kept" not in str(ei.value)
    # nothing is lost: the old copy is still beside it, and the next run does not call the new copy cached
    assert (q.parent / ".previous" / q.name / "a.py").exists()
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    again = Q.fetch_into_quarantine(src, home)
    assert again.get("cached") is not True and (q / "b.py").exists()
    Q.remove_tree(q)


def test_a_partly_failed_removal_of_the_old_copy_does_not_make_later_runs_download_again(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    prev = q.parent / ".previous" / q.name
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_rmtree = Q.shutil.rmtree

    def leaves_the_old_copy_behind(path, *a, **k):
        # a file stays locked: the old copy is only partly removed, and the scratch folder cannot be removed either
        if Path(path).name == "old" or Path(path) == prev:
            return None
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(Q.shutil, "rmtree", leaves_the_old_copy_behind)
    meta = Q.fetch_into_quarantine(src, home, refresh=True)
    assert (q / "b.py").exists() and meta.get("cached") is not True
    assert not prev.exists(), "the old copy must not stay where the next run reads it as an interrupted swap"

    def must_not_download(*a, **k):
        raise AssertionError("downloaded again although the copy and its metadata are complete")

    monkeypatch.setattr(Q, "_download_capped", must_not_download)
    again = Q.fetch_into_quarantine(src, home)
    assert again.get("cached") is True and (q / "b.py").exists()
    monkeypatch.setattr(Q.shutil, "rmtree", real_rmtree)
    Q.remove_tree(q)


def test_g4_previous_copy_is_chmodded_writable_before_moving_to_stage_old(tmp_path, monkeypatch):
    src, home, q = _refresh_setup(tmp_path, monkeypatch)
    prev = q.parent / ".previous" / q.name
    prev.mkdir(parents=True)
    (prev / "old.py").write_text("old\n", encoding="utf-8")
    Q.make_read_only(prev)
    v2 = make_tar(tmp_path / "v2.tar.gz", [("repo-2/b.py", "file", "y = 2\n")])
    monkeypatch.setattr(Q, "_download_capped", _fake_download(v2))
    real_chmod, real_replace = os.chmod, Path.replace
    chmodded_prev = {"writable": False}

    def track_chmod(path, mode, *a, **k):
        if Path(path) == prev and (mode & 0o200):
            chmodded_prev["writable"] = True
        return real_chmod(path, mode, *a, **k)

    def require_writable_prev(self, target):
        if self == prev and Path(target).name == "old" and not chmodded_prev["writable"]:
            raise PermissionError("read-only directory cannot be moved")
        return real_replace(self, target)

    monkeypatch.setattr(os, "chmod", track_chmod)
    monkeypatch.setattr(Path, "replace", require_writable_prev)
    meta = Q.fetch_into_quarantine(src, home, refresh=True)
    monkeypatch.undo()
    assert chmodded_prev["writable"] is True
    assert not prev.exists() and (q / "b.py").exists() and meta.get("cached") is not True
    Q.remove_tree(q)
