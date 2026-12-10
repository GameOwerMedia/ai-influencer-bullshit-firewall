"""Quarantine: fetch a repository snapshot as data, extract it safely, and hand it to a
network-free static analysis.

Two phases, kept apart on purpose:

1. FETCH (network, this module, host allowlist only). GitHub repositories are downloaded as
   the source archive (tar.gz) from codeload.github.com. Hugging Face has no archive endpoint,
   so a snapshot is assembled from the Hub API file listing plus the plain resolve URLs of the
   files. git is never run: no clone, no checkout, no hooks, no filters, no submodules.
2. ANALYZE (no network). The static audit reads the extracted files as text. Nothing from the
   quarantine is imported, executed or installed. offline_analysis() marks the phase and, as a
   guard in depth, makes Python socket connections fail while it runs.

The extracted tree is written with read-only permissions. Symlinks, hardlinks and special
files are never created; they are recorded in quarantine.json instead.
"""
from __future__ import annotations

import bz2
import contextlib
import gzip
import hashlib
import importlib.util
import json
import lzma
import os
import re
import shutil
import socket
import stat
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SCRIPTS_DIR = Path(__file__).resolve().parent


def _safety():
    """aibf_safety.py next to this script: the guarded opener (public addresses only, connect-time check)."""
    if "aibf_safety" in sys.modules:
        return sys.modules["aibf_safety"]
    spec = importlib.util.spec_from_file_location("aibf_safety", SCRIPTS_DIR / "aibf_safety.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_safety"] = mod
    spec.loader.exec_module(mod)
    return mod


USER_AGENT = "aibf-quarantine (+https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall)"

GITHUB_ARCHIVE_HOSTS = {"codeload.github.com"}
HF_HOSTS = {"huggingface.co"}
# Hosts a Hugging Face resolve URL may redirect to (LFS / Xet storage). Anything else is refused.
HF_REDIRECT_SUFFIXES = (".huggingface.co", ".hf.co")


class QuarantineError(Exception):
    """The snapshot was refused or could not be fetched. The message is safe to show."""


@dataclass
class Limits:
    max_archive_bytes: int = 100_000_000      # compressed download (GitHub tar.gz or HF snapshot)
    max_total_bytes: int = 300_000_000        # extracted bytes in total
    max_files: int = 20_000                   # entries extracted
    max_file_bytes: int = 20_000_000          # one file; larger files are skipped and recorded
    max_ratio: float = 100.0                  # uncompressed / compressed, per member and overall
    ratio_floor_bytes: int = 1_000_000        # ratios are only judged above this uncompressed size

    @classmethod
    def from_env(cls) -> "Limits":
        lim = cls()
        for name in ("max_archive_bytes", "max_total_bytes", "max_files", "max_file_bytes"):
            v = os.environ.get("AIBF_QUARANTINE_" + name.upper())
            if v and v.isdigit():
                setattr(lim, name, int(v))
        return lim


@dataclass
class ExtractionReport:
    files: int = 0
    bytes: int = 0
    skipped: list[dict] = field(default_factory=list)   # {"path", "reason"}
    rejected: list[dict] = field(default_factory=list)  # unsafe entries refused outright
    stripped_prefix: str | None = None

    def as_dict(self) -> dict:
        return {"files": self.files, "bytes": self.bytes, "skipped": self.skipped[:200],
                "skipped_count": len(self.skipped), "rejected": self.rejected[:200],
                "rejected_count": len(self.rejected), "stripped_prefix": self.stripped_prefix}


# ----------------------------------------------------------------- sources

_GH_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def parse_source(s: str) -> dict:
    """Identify a GitHub or Hugging Face repository from a URL or slug.

    Returns {"host": "github"|"huggingface", "kind": "models"|"datasets"|"spaces"|None, "id": "owner/name"}.
    Anything that could steer a request elsewhere (a scheme other than https, credentials, a port,
    another host, "..") is refused.
    """
    s = (s or "").strip()
    if s.lower().startswith("hf:"):
        s = "https://huggingface.co/" + s[3:]
    if "://" in s:
        u = urllib.parse.urlsplit(s)
        if u.scheme.lower() != "https" or u.username or u.password or u.port is not None:
            raise QuarantineError(f"not a supported repository URL: {s[:120]}")
        host = (u.hostname or "").lower()
        segs = [x for x in u.path.split("/") if x]
        if host in ("github.com", "www.github.com"):
            if len(segs) < 2:
                raise QuarantineError(f"not a GitHub repository: {s[:120]}")
            owner, name = segs[0], segs[1].removesuffix(".git")
            _check_slug(owner, name, s)
            return {"host": "github", "kind": None, "id": f"{owner}/{name}"}
        if host in ("huggingface.co", "www.huggingface.co"):
            kind = "models"
            if segs and segs[0] in ("datasets", "spaces"):
                kind = segs.pop(0)
            if len(segs) < 2:
                raise QuarantineError(f"not a Hugging Face repository: {s[:120]}")
            _check_slug(segs[0], segs[1], s)
            return {"host": "huggingface", "kind": kind, "id": f"{segs[0]}/{segs[1]}"}
        raise QuarantineError(f"quarantine supports GitHub and Hugging Face only: {s[:120]}")
    parts = s.split("/")
    if len(parts) == 2:
        _check_slug(parts[0], parts[1].removesuffix(".git"), s)
        return {"host": "github", "kind": None, "id": f"{parts[0]}/{parts[1].removesuffix('.git')}"}
    raise QuarantineError(f"not a repository: {s[:120]}")


def _check_slug(owner: str, name: str, s: str) -> None:
    if not (_GH_OWNER.fullmatch(owner) and _NAME.fullmatch(name)) or ".." in name:
        raise QuarantineError(f"not a repository: {s[:120]}")


def source_label(src: dict) -> str:
    if src["host"] == "github":
        return "github:" + src["id"]
    prefix = "" if src["kind"] == "models" else src["kind"] + "/"
    return "huggingface:" + prefix + src["id"]


def quarantine_dirname(src: dict) -> str:
    # GitHub keeps the historical folder name "<owner>__<repo>"; Hugging Face gets a prefix.
    if src["host"] == "github":
        return src["id"].replace("/", "__")
    return source_label(src).replace(":", "__").replace("/", "__")


# ----------------------------------------------------------------- download (FETCH phase)

class _AllowlistRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str], suffixes: tuple[str, ...] = ()):
        self.allowed_hosts = allowed_hosts
        self.suffixes = suffixes

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        host = (u.hostname or "").lower()
        ok = u.scheme.lower() == "https" and (host in self.allowed_hosts or any(host.endswith(x) for x in self.suffixes))
        if not ok:
            raise QuarantineError(f"redirect to a host outside the allowlist refused: {host or newurl[:60]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, allowed_hosts: set[str], suffixes: tuple[str, ...] = (), timeout: float = 60):
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or (u.hostname or "").lower() not in allowed_hosts:
        raise QuarantineError(f"refusing to fetch outside the allowlist: {url[:120]}")
    opener = _safety().guarded_opener(_AllowlistRedirects(allowed_hosts, suffixes))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(req, timeout=timeout)


def _download_capped(url: str, dest: Path, cap: int, allowed_hosts: set[str], suffixes: tuple[str, ...] = ()) -> int:
    part = dest.with_name(dest.name + ".part")
    size = 0
    try:
        with _open(url, allowed_hosts, suffixes) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > cap:
                    raise QuarantineError(f"download larger than the cap of {cap} bytes; stopped")
                f.write(chunk)
        part.replace(dest)
        return size
    except urllib.error.HTTPError as e:
        e.close()
        part.unlink(missing_ok=True)
        raise QuarantineError(f"download failed: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        part.unlink(missing_ok=True)
        raise QuarantineError(f"download failed: {e}") from None
    except QuarantineError:
        part.unlink(missing_ok=True)
        raise


def _read_json(url: str, cap: int = 20_000_000) -> tuple[object, str | None]:
    try:
        with _open(url, HF_HOSTS) as r:
            body = r.read(cap + 1)
            link = r.headers.get("Link")
    except urllib.error.HTTPError as e:
        e.close()
        raise QuarantineError(f"Hugging Face API: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise QuarantineError(f"Hugging Face API: {e}") from None
    if len(body) > cap:
        raise QuarantineError("Hugging Face API listing too large")
    try:
        return json.loads(body.decode("utf-8")), link
    except ValueError:
        raise QuarantineError("Hugging Face API returned invalid JSON") from None


# ----------------------------------------------------------------- safe paths

_DRIVE = re.compile(r"^[A-Za-z]:")
_WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def safe_relative_path(name: str) -> str | None:
    """A normalised relative POSIX path, or None when the entry is unsafe.

    Refused: absolute paths (POSIX, UNC, drive letters), any ".." component, NUL bytes,
    and Windows device names. Backslashes count as separators so "..\\x" cannot slip through.
    """
    if not name or "\x00" in name:
        return None
    n = name.replace("\\", "/")
    if n.startswith("/") or _DRIVE.match(n):
        return None
    parts = []
    for p in PurePosixPath(n).parts:
        if p in ("", "."):
            continue
        if p == "..":
            return None
        if p.split(".")[0].lower() in _WIN_RESERVED or p.endswith((" ", ".")) or ":" in p:
            return None
        parts.append(p)
    return "/".join(parts) if parts else None


def _inside(root: Path, rel: str) -> Path:
    target = root.joinpath(*rel.split("/"))
    root_r = os.path.normcase(os.path.abspath(root))
    tgt_r = os.path.normcase(os.path.abspath(target))
    if os.path.commonpath([root_r, tgt_r]) != root_r:
        raise QuarantineError(f"entry escapes the quarantine: {rel}")
    # A parent created earlier must not be a symlink (defence in depth: we never create symlinks).
    p = target.parent
    while True:
        if p.is_symlink():
            raise QuarantineError(f"parent path is a symlink: {rel}")
        if os.path.normcase(os.path.abspath(p)) == root_r:
            break
        p = p.parent
    return target


# ----------------------------------------------------------------- safe tar extraction

def _common_prefix(names: list[str]) -> str | None:
    tops = set()
    for n in names:
        rel = safe_relative_path(n)
        if rel is None:
            return None
        tops.add(rel.split("/", 1)[0])
        if len(tops) > 1:
            return None
    return next(iter(tops), None)


def _check_stream_size(archive: Path, limits: Limits) -> None:
    """Decompress the whole stream once, counting, and stop as soon as it passes the extraction caps. Reading the member
    list means decompressing everything, so without this a small gzip bomb costs minutes of CPU before any size check
    runs. 512 bytes per entry is the tar header allowance on top of the byte cap."""
    with open(archive, "rb") as f:
        magic = f.read(6)
    if magic[:2] == b"\x1f\x8b":
        opener = gzip.open
    elif magic[:3] == b"BZh":
        opener = bz2.open
    elif magic[:6] == b"\xfd7zXZ\x00":
        opener = lzma.open
    else:
        return  # a plain tar is as large as the file on disk
    allowed = limits.max_total_bytes + 512 * (limits.max_files * 2 + 8)
    seen = 0
    try:
        with opener(archive, "rb") as z:
            while True:
                chunk = z.read(1 << 20)
                if not chunk:
                    return
                seen += len(chunk)
                if seen > allowed:
                    raise QuarantineError(f"the archive expands past {allowed} bytes (zip bomb check); stopped")
    except (OSError, EOFError, lzma.LZMAError) as e:
        raise QuarantineError(f"not a readable tar archive: {e}") from None


def safe_extract_tar(archive: Path, dest: Path, limits: Limits | None = None) -> ExtractionReport:
    """Extract a tar(.gz) into dest with every safety check. Reads members one by one and writes
    regular files only. Symlinks, hardlinks, devices and FIFOs are skipped and recorded."""
    limits = limits or Limits.from_env()
    rep = ExtractionReport()
    dest.mkdir(parents=True, exist_ok=True)
    compressed = max(1, archive.stat().st_size)
    if compressed > limits.max_archive_bytes:
        raise QuarantineError(f"archive is {compressed} bytes, over the cap of {limits.max_archive_bytes}")
    _check_stream_size(archive, limits)
    entries = 0
    try:
        tf = tarfile.open(archive, "r:*")
    except (tarfile.TarError, OSError, EOFError) as e:
        raise QuarantineError(f"not a readable tar archive: {e}") from None
    with tf:
        names, members = [], []
        for m in tf:  # streaming: sizes come from headers and are re-checked while writing
            entries += 1
            if entries > limits.max_files * 2:
                raise QuarantineError(f"archive lists more than {limits.max_files * 2} entries; stopped")
            members.append(m)
            names.append(m.name)
        # GitHub archives wrap everything in one top-level folder "<repo>-<sha>/". Strip it only when
        # that folder is a directory and every other entry sits inside it.
        # Unsafe names are ignored here: one planted "../x" entry must not stop the strip and push the
        # real files one level down (or, worse, change where they land).
        safe_names = [n for n in (safe_relative_path(x) for x in names if x not in (".", "./")) if n is not None]
        prefix = _common_prefix(safe_names)
        if prefix is not None:
            inside = [n for n in safe_names if n.startswith(prefix + "/")]
            tops = [m for m in members if safe_relative_path(m.name) == prefix]
            explicit_dir = bool(tops) and all(m.isdir() for m in tops)
            if not inside or (tops and not explicit_dir):
                prefix = None
        rep.stripped_prefix = prefix
        for m in members:
            raw = m.name
            rel = safe_relative_path(raw)
            if rel is None:
                rep.rejected.append({"path": raw[:200], "reason": "absolute path, '..', or unsafe name"})
                continue
            if prefix and rel == prefix:
                continue
            if prefix and rel.startswith(prefix + "/"):
                rel = rel[len(prefix) + 1:]
            if not rel:
                continue
            if m.issym() or m.islnk():
                kind = "symlink" if m.issym() else "hardlink"
                rep.skipped.append({"path": rel, "reason": f"{kind} (never created, never followed)",
                                    "target": (m.linkname or "")[:200]})
                continue
            if m.isdir():
                try:
                    _inside(dest, rel).mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    raise QuarantineError(f"conflicting entries at {rel}: {type(e).__name__}") from None
                continue
            if not m.isreg():
                rep.skipped.append({"path": rel, "reason": "special file (device, FIFO or socket)"})
                continue
            if m.size > limits.max_file_bytes:
                rep.skipped.append({"path": rel, "reason": f"file of {m.size} bytes over the per-file cap of {limits.max_file_bytes}"})
                continue
            if rep.files + 1 > limits.max_files:
                raise QuarantineError(f"more than {limits.max_files} files; stopped")
            if rep.bytes + m.size > limits.max_total_bytes:
                raise QuarantineError(f"extracted size would exceed {limits.max_total_bytes} bytes; stopped")
            if m.size > limits.ratio_floor_bytes and m.size / compressed > limits.max_ratio:
                raise QuarantineError(f"member {rel}: compression ratio over {limits.max_ratio:.0f}:1 (zip bomb check); stopped")
            target = _inside(dest, rel)
            if target.is_file():
                rep.skipped.append({"path": rel, "reason": "duplicate entry (conflict; kept first)"})
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:  # a file "a" and then an entry "a/b": the parent exists as a file
                raise QuarantineError(f"conflicting entries at {rel}: {type(e).__name__}") from None
            src = tf.extractfile(m)
            if src is None:
                rep.skipped.append({"path": rel, "reason": "unreadable member"})
                continue
            written = 0
            try:
                with src, open(target, "xb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > limits.max_file_bytes or rep.bytes + written > limits.max_total_bytes:
                            raise QuarantineError(f"member {rel} grew past the size caps while extracting; stopped")
                        if rep.bytes + written > limits.ratio_floor_bytes and (rep.bytes + written) / compressed > limits.max_ratio:
                            raise QuarantineError(f"compression ratio over {limits.max_ratio:.0f}:1 (zip bomb check); stopped")
                        out.write(chunk)
            except (tarfile.TarError, EOFError, OSError) as e:
                raise QuarantineError(f"corrupt archive at {rel}: {e}") from None
            rep.files += 1
            rep.bytes += written
    return rep


# ----------------------------------------------------------------- permissions

def make_read_only(root: Path) -> None:
    for dp, dns, fns in os.walk(root, topdown=False):
        for n in fns:
            p = Path(dp) / n
            if not p.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(p, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
        for n in dns:
            p = Path(dp) / n
            if not p.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o555)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o555)


def make_writable(root: Path) -> None:
    with contextlib.suppress(OSError):
        os.chmod(root, 0o755)
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = Path(dp) / n
            if not p.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o755 if p.is_dir() else 0o644)


def remove_tree(path: Path) -> None:
    if not path.exists():
        return
    make_writable(path)
    shutil.rmtree(path, ignore_errors=True)


# ----------------------------------------------------------------- network-free analysis phase

_GUARD_DEPTH = 0
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection


class NetworkUsedInAnalysis(RuntimeError):
    pass


def _blocked(*_a, **_k):
    raise NetworkUsedInAnalysis("network access attempted during the network-free analysis phase")


@contextlib.contextmanager
def offline_analysis():
    """The network-free analysis phase. While active, Python socket connections raise.
    Analysis code only opens local files under the quarantine directory."""
    global _GUARD_DEPTH
    _GUARD_DEPTH += 1
    if _GUARD_DEPTH == 1:
        socket.socket.connect = _blocked
        socket.socket.connect_ex = _blocked
        socket.create_connection = _blocked
    try:
        yield
    finally:
        _GUARD_DEPTH -= 1
        if _GUARD_DEPTH == 0:
            socket.socket.connect = _REAL_CONNECT
            socket.socket.connect_ex = _REAL_CONNECT_EX
            socket.create_connection = _REAL_CREATE_CONNECTION


# ----------------------------------------------------------------- HF snapshot

def _hf_prefix(kind: str) -> str:
    return "" if kind == "models" else kind + "/"


def fetch_hf_snapshot(src: dict, dest: Path, limits: Limits) -> tuple[ExtractionReport, dict]:
    """Hugging Face has no archive tarball endpoint. Build a snapshot from the Hub API listing
    (sizes are known up front, so caps are checked before downloading) and the resolve URLs."""
    kind = src["kind"] or "models"
    rid = src["id"]
    info, _ = _read_json(f"https://huggingface.co/api/{kind}/{rid}")
    rev = info.get("sha") if isinstance(info, dict) else None
    if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{7,64}", rev):
        rev = "main"
    entries: list[dict] = []
    url: str | None = f"https://huggingface.co/api/{kind}/{rid}/tree/{rev}?recursive=true&limit=1000"
    pages = 0
    while url:
        pages += 1
        if pages > 50:
            raise QuarantineError("Hugging Face listing has too many pages; stopped")
        data, link = _read_json(url)
        if not isinstance(data, list):
            raise QuarantineError("Hugging Face listing has an unexpected shape")
        entries += [e for e in data if isinstance(e, dict)]
        url = None
        if link:
            m = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
            if m:
                url = m.group(1)
    rep = ExtractionReport()
    downloaded = 0
    prefix = _hf_prefix(kind)
    for e in entries:
        path = str(e.get("path", ""))
        typ = e.get("type")
        rel = safe_relative_path(path)
        if rel is None:
            rep.rejected.append({"path": path[:200], "reason": "absolute path, '..', or unsafe name"})
            continue
        if typ == "directory":
            _inside(dest, rel).mkdir(parents=True, exist_ok=True)
            continue
        if typ != "file":
            rep.skipped.append({"path": rel, "reason": f"entry type {typ!r} not fetched"})
            continue
        size = int(e.get("size") or 0)
        if size > limits.max_file_bytes:
            rep.skipped.append({"path": rel, "reason": f"file of {size} bytes over the per-file cap of {limits.max_file_bytes}"
                                + (" (LFS)" if e.get("lfs") else "")})
            continue
        if rep.files + 1 > limits.max_files:
            raise QuarantineError(f"more than {limits.max_files} files; stopped")
        if rep.bytes + size > limits.max_total_bytes or downloaded + size > limits.max_archive_bytes:
            raise QuarantineError("snapshot would exceed the size caps; stopped")
        target = _inside(dest, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        quoted = "/".join(urllib.parse.quote(p) for p in rel.split("/"))
        got = _download_capped(f"https://huggingface.co/{prefix}{rid}/resolve/{rev}/{quoted}", target,
                               min(limits.max_file_bytes, limits.max_archive_bytes - downloaded), HF_HOSTS, HF_REDIRECT_SUFFIXES)
        downloaded += got
        rep.files += 1
        rep.bytes += got
    return rep, {"revision": rev}


# ----------------------------------------------------------------- orchestration

def quarantine_dir(home: Path, src: dict) -> Path:
    return Path(home) / "quarantine" / quarantine_dirname(src)


def _find_previous(q: Path, prev: Path, staging_root: Path) -> Path | None:
    if prev.exists():
        return prev
    if staging_root.is_dir():
        pat = re.compile(re.escape(q.name) + r"\.\d+\.\d+")
        for d in sorted(staging_root.iterdir(), reverse=True):
            if d.is_dir() and pat.fullmatch(d.name):
                cand = d / "previous"
                if cand.exists():
                    return cand
    return None


def _restore(prev: Path, q: Path) -> bool:
    if not prev.exists() or q.exists():
        return False
    with contextlib.suppress(OSError):
        os.chmod(prev, 0o755)
    try:
        prev.replace(q)
    except OSError:
        return False
    with contextlib.suppress(OSError):
        os.chmod(q, 0o555)
    return True


def fetch_into_quarantine(src: dict, home: Path, refresh: bool = False, limits: Limits | None = None) -> dict:
    """FETCH + EXTRACT. Downloads the snapshot into a staging folder, extracts it safely, writes
    <name>.quarantine.json next to it, makes the tree read-only and moves it into place.
    On any refusal the staging folder is deleted, so no partial quarantine is left behind. An existing copy
    (--refresh) is replaced only after the new one is complete: it is moved aside under .previous (never inside
    stage), the new tree is moved in, metadata is replaced atomically, and the old tree is deleted last;
    if anything fails before that, the old copy and its metadata are kept."""
    limits = limits or Limits.from_env()
    q = quarantine_dir(home, src)
    meta_path = q.parent / f"{q.name}.quarantine.json"
    prev_root = q.parent / ".previous"
    prev = prev_root / q.name
    staging_root = q.parent / ".staging"
    if not q.exists():
        orphan = _find_previous(q, prev, staging_root)
        if orphan is not None and _restore(orphan, q):
            with contextlib.suppress(OSError):
                prev_root.rmdir()
    if q.exists() and not refresh and meta_path.exists() and not prev.exists():
        with contextlib.suppress(ValueError, OSError):
            if meta_path.stat().st_mtime_ns >= q.stat().st_mtime_ns:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["cached"] = True
                return meta
    staging_root.mkdir(parents=True, exist_ok=True)
    stage = staging_root / f"{q.name}.{os.getpid()}.{int(time.time() * 1000)}"
    tree = stage / "tree"
    tree.mkdir(parents=True)
    meta: dict = {"source": source_label(src), "method": None, "git_used": False}
    have_prev = prev.exists()
    swapped_new = False
    committed = False
    restore_attempted = False
    try:
        if src["host"] == "github":
            arc = stage / "source.tar.gz"
            url = f"https://codeload.github.com/{src['id']}/tar.gz/HEAD"
            size = _download_capped(url, arc, limits.max_archive_bytes, GITHUB_ARCHIVE_HOSTS)
            meta.update({"method": "github-archive-tarball", "archive_url": url, "archive_bytes": size,
                         "archive_sha256": hashlib.sha256(arc.read_bytes()).hexdigest()})
            rep = safe_extract_tar(arc, tree, limits)
        else:
            meta["method"] = "huggingface-api-snapshot"
            rep, extra = fetch_hf_snapshot(src, tree, limits)
            meta.update(extra)
        meta["extraction"] = rep.as_dict()
        if rep.files == 0:
            raise QuarantineError("nothing was extracted")
        make_read_only(tree)
        # Moving a directory needs write permission on the directory itself on some systems; the
        # staging parent is ours and writable, so relax only the top of the tree for the move.
        with contextlib.suppress(OSError):
            os.chmod(tree, 0o755)
        meta["path"] = q.as_posix()
        meta["read_only"] = True
        meta_tmp = stage / "quarantine.json"
        try:
            meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            raise QuarantineError(f"could not write quarantine metadata: {e.strerror or e}") from None
        if q.exists():
            with contextlib.suppress(OSError):
                os.chmod(q, 0o755)                  # a read-only folder cannot be moved to another parent on some systems
            aside = (stage / "abandoned") if have_prev else prev
            try:
                if not have_prev:
                    prev_root.mkdir(parents=True, exist_ok=True)
                q.replace(aside)
            except OSError as e:
                with contextlib.suppress(OSError):
                    os.chmod(q, 0o555)
                raise QuarantineError(f"could not move the existing copy aside, nothing was changed: {e.strerror or e}") from None
            if not have_prev:
                have_prev = True
        try:
            tree.replace(q)
            swapped_new = True
        except OSError as e:
            restore_attempted = True
            restored = _restore(prev, q) if have_prev else False
            if not have_prev:
                msg = f"could not move the new copy into place: {e.strerror or e}"
            elif restored:
                msg = f"could not move the new copy into place, the previous copy was kept: {e.strerror or e}"
            else:
                msg = f"could not move the new copy into place, previous copy remains at {prev}: {e.strerror or e}"
            raise QuarantineError(msg) from None
        try:
            meta_tmp.replace(meta_path)
        except OSError as e:
            restore_attempted = True
            with contextlib.suppress(OSError):
                os.chmod(q, 0o755)                  # best effort: failing here must not skip the move back below
            rolled_back = False
            try:
                q.replace(stage / "rollback")
                rolled_back = True
                swapped_new = False
            except OSError:
                pass
            restored = _restore(prev, q) if (have_prev and rolled_back) else False
            if not rolled_back:
                msg = (f"could not update quarantine metadata and could not move the new copy back: it stays at {q}"
                       + (f", the previous copy remains at {prev}" if have_prev else "") + f": {e.strerror or e}")
            elif not have_prev:
                msg = f"could not update quarantine metadata: {e.strerror or e}"
            elif restored:
                msg = f"could not update quarantine metadata, the previous copy was kept: {e.strerror or e}"
            else:
                msg = f"could not update quarantine metadata, previous copy remains at {prev}: {e.strerror or e}"
            raise QuarantineError(msg) from None
        committed = True
        with contextlib.suppress(OSError):
            os.chmod(q, 0o555)
        if prev.exists():
            # Take the old copy out of the .previous slot before deleting it: a removal that fails half way then leaves
            # its rest in the scratch folder (deleted with it), not where the next run would read it as an interrupted
            # swap and download again.
            with contextlib.suppress(OSError):
                os.chmod(prev, 0o755)
            try:
                prev.replace(stage / "old")
            except OSError:
                remove_tree(prev)
        return meta
    finally:
        if not committed and not restore_attempted:
            if swapped_new and q.exists():
                with contextlib.suppress(OSError):
                    os.chmod(q, 0o755)
                    q.replace(stage / "rollback")
                    swapped_new = False
            _restore(prev, q)
        remove_tree(stage)
        with contextlib.suppress(OSError):
            prev_root.rmdir()
        with contextlib.suppress(OSError):
            staging_root.rmdir()
