#!/usr/bin/env python3
"""AI Influencer Bullshit Firewall: the evidence engine.

Turns a pile of social links into material a model can judge: caption,
comments, transcript, frames, carousel slides and extracted signals. It is
read-only by design: it never logs in, never comments, likes, follows or DMs,
and never installs or runs anything it downloads.

Commands:
  fetch <text-or-urls...>   pull every link found in the text into items/<id>/
  signals <text...>         extract bait phrases, GitHub links, installs, handles (offline)
  inventory                 list what the user already has (skills, plugins, agents, MCP names, projects)
  have <keyword>...         is it already on disk: skills, plugin cache, agents, project docs
  search "<keywords>"...    GitHub repo search for words read off frames, captions, transcripts
  repo <owner/repo|url>...  GitHub facts without cloning (stars, push date, license)
  quarantine <repo-url>     download the source archive into quarantine/ (no git) and static audit; nothing is executed
  audit <directory>         the same static audit on a local directory (offline)
  ledger check <url...>     past verdicts for these links
  ledger add <json-file>    append verdicts (one object or a list) to the ledger
  accounts                  reputation per account, built from the ledger
  doctor                    which optional tools are installed and where state lives
  benchmarks --text|--file  benchmark brags in a text (offline, extraction only)
  wrapper <directory>       is a folder a thin wrapper around a provider API, behind a claim of its own AI? (offline)

State lives in $AIBF_HOME, else "home" in local.json next to the skill, else ~/.aibf.
Project roots for `inventory`: $AIBF_PROJECT_ROOTS (os.pathsep-separated), else
"project_roots" in <home>/config.json, else "project_roots" in local.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

__version__ = "0.2.0"


def _load_safety():
    """aibf_safety.py ships next to this script (address guard, guarded opener, tool lookup)."""
    if "aibf_safety" in sys.modules:
        return sys.modules["aibf_safety"]
    spec = importlib.util.spec_from_file_location("aibf_safety", Path(__file__).resolve().parent / "aibf_safety.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_safety"] = mod
    spec.loader.exec_module(mod)
    return mod


SAFE = _load_safety()
which = SAFE.which  # a tool lookup that never finds a program in the current directory

SKILL_DIR = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall"
# Media CDNs serve thumbnails to browsers; the GitHub API gets an honest, identifying agent.
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0 Safari/537.36")
API_UA = f"aibf/{__version__} (+{REPO_URL})"
ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

# Query params that carry meaning; everything else is tracking and gets dropped.
KEEP_PARAMS = {"v", "t", "list", "img_index", "story_fbid", "id", "fbid"}

# The keyword is case-insensitive; the code word must be upper case and contain a letter
# ("comment AGENT"), so prose such as "comment below" or "comment 11 years later" is not flagged.
BAIT_PATTERNS = [
    r"(?i:comment|type)\s+[\"'“”‘’«]?(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,}\b",
    r"(?i:link in (?:my )?bio)",
    r"(?i:in (?:your|ur) dms?)",
    r"(?i:i'?ll (?:send|dm))",
    r"(?i:send you the)",
    r"(?i:(?:full|free) guide)",
    r"(?i:follow (?:me|@[\w.]+) for)",
]
GH_URL = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
OWNER_REPO = re.compile(r"(?<![\w/.@-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{2,100})(?![\w/])")
ANY_URL = re.compile(r"https?://[^\s<>\"')\]]+")
HANDLE = re.compile(r"(?<![\w.])@([A-Za-z0-9_.]{2,30})")
HASHTAG = re.compile(r"#(\w{2,40})")
INSTALL = re.compile(r"\b(?:npx|npm i(?:nstall)?|pip install|uvx|brew install|cargo install)\s+(?:-[\w-]+\s+)*([@\w./-]+)")


# ---------------------------------------------------------------- configuration

def load_json(p: Path) -> dict:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_cfg(p: Path) -> dict:
    """Like load_json, but a config file that exists and does not parse is reported, not silently ignored."""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        return {}
    except ValueError as e:
        print(f"warning: {p.as_posix()} is not valid JSON and is ignored ({e})", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(f"warning: {p.as_posix()} must hold a JSON object; ignored", file=sys.stderr)
        return {}
    return data


def local_cfg() -> dict:
    """Optional per-machine file next to the skill. Never committed."""
    return load_json(SKILL_DIR / "local.json")


def default_home() -> Path:
    return Path.home() / ".aibf"


def home_source() -> tuple[Path, str]:
    h = os.environ.get("AIBF_HOME")
    if h:
        return Path(h).expanduser().absolute(), "AIBF_HOME"
    h = local_cfg().get("home")
    if h:
        return Path(h).expanduser().absolute(), "local.json"
    return default_home(), "default"


def home() -> Path:
    p = home_source()[0]
    p.mkdir(parents=True, exist_ok=True)
    return p


def settings() -> dict:
    """local.json, overridden by <home>/config.json. Both optional."""
    cfg = {k: v for k, v in local_cfg().items() if k != "home"}
    cfg.update(load_cfg(home_source()[0] / "config.json"))
    return cfg


def project_roots() -> tuple[list[Path], str]:
    env = os.environ.get("AIBF_PROJECT_ROOTS")
    if env:
        return [Path(x).expanduser() for x in env.split(os.pathsep) if x.strip()], "AIBF_PROJECT_ROOTS"
    hc = load_cfg(home_source()[0] / "config.json")
    if hc.get("project_roots"):
        return [Path(x).expanduser() for x in hc["project_roots"]], "config.json"
    lc = local_cfg()
    if lc.get("project_roots"):
        return [Path(x).expanduser() for x in lc["project_roots"]], "local.json"
    return [], "none"


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def bait_regex(extra: list[str] | None = None) -> re.Pattern:
    pats = BAIT_PATTERNS + list(extra if extra is not None else settings().get("bait_patterns", []))
    return re.compile("|".join(f"(?:{p})" for p in pats))


# Blocklist: sources you never want to touch again. Checked before every network call (fetch, repo facts, search
# results, quarantine clone, GitHub API), so a blocked repository or domain is never cloned, fetched or looked up,
# whoever pastes the link. Mentions are not affected: a caption or transcript that names a blocked tool is still
# triaged, the tool itself is only reported as BLOCK.
#
# Two optional places, merged when both exist:
#   * a JSON file named by $AIBF_BLOCKLIST or "blocklist_file" in config.json (so one file can serve several tools)
#   * "blocklist" in <home>/config.json or local.json
# Shape: {"reason": "why", "owners": ["owner"], "repoNames": ["name"], "repos": ["owner/name", "owner/prefix-*"],
#         "domains": ["example.net"]}   (repos are case-insensitive fnmatch patterns on owner/name)
CODE_HOSTS = {"github.com", "www.github.com", "raw.githubusercontent.com", "codeload.github.com", "objects.githubusercontent.com",
              "api.github.com", "gitlab.com", "bitbucket.org", "ghcr.io", "docker.io", "hub.docker.com", "registry.hub.docker.com", "quay.io"}
PATH_PREFIXES = {"repos", "r", "u", "_", "v2", "orgs", "users"}
BLOCKLIST_LISTS = ("owners", "repos", "repoNames", "domains", "accounts")
_BANS: dict | None = None


def blocklist_file() -> Path | None:
    p = os.environ.get("AIBF_BLOCKLIST") or settings().get("blocklist_file")
    return Path(p).expanduser() if p else None


def normalise_blocklist(b) -> dict:
    """Any accepted blocklist shape -> {"repos": [patterns], "domains": [...], "accounts": [...], "reason": str}. ValueError on a wrong shape."""
    if not isinstance(b, dict):
        raise ValueError("a blocklist must be a JSON object")
    for k in BLOCKLIST_LISTS:
        if k in b and not (isinstance(b[k], list) and all(isinstance(x, str) for x in b[k])):
            raise ValueError(f"{k} must be a list of strings")
    repos = [f"{o}/*" for o in b.get("owners", [])] + [f"*/{n}" for n in b.get("repoNames", [])] + list(b.get("repos", []))
    reason = b.get("reason")
    return {"repos": list(dict.fromkeys(x.lower() for x in repos)),
            "domains": list(dict.fromkeys(x.lower() for x in b.get("domains", []))),
            "accounts": list(dict.fromkeys(norm_account(x) for x in b.get("accounts", []) if norm_account(x))),
            "reason": reason if isinstance(reason, str) else ""}


def bans() -> dict:
    """{"blocklist", "source": file|config|file+config|none, "hash": sha256 of the file, "error", "file"}; cached per process."""
    global _BANS
    if _BANS is not None:
        return _BANS
    parts, sources, err, digest = [], [], None, None
    f = blocklist_file()
    if f:
        try:
            raw = f.read_bytes()
            parts.append(normalise_blocklist(json.loads(raw.decode("utf-8-sig"))))
            sources.append("file")
            digest = hashlib.sha256(raw).hexdigest()
        except (OSError, ValueError) as e:
            err = f"{f}: {e}"
            print(f"aibf: WARNING blocklist file unreadable ({err}); using only the blocklist from config.json", file=sys.stderr)
    lf = local_bans_file()
    if lf.exists():
        try:
            parts.append(normalise_blocklist(json.loads(lf.read_text(encoding="utf-8-sig"))))
            sources.append("local")
        except (OSError, ValueError) as e:
            print(f"aibf: WARNING {lf} unreadable ({e}); ignored", file=sys.stderr)
    c = settings().get("blocklist")
    if c is not None:
        try:
            parts.append(normalise_blocklist(c))
            sources.append("config")
        except ValueError as e:
            err = f"config.json: {e}"
            print(f"aibf: WARNING blocklist in config.json ignored ({e})", file=sys.stderr)
    reasons = list(dict.fromkeys(p["reason"] for p in parts if p["reason"]))
    merged = {"repos": list(dict.fromkeys(x for p in parts for x in p["repos"])),
              "domains": list(dict.fromkeys(x for p in parts for x in p["domains"])),
              "accounts": list(dict.fromkeys(x for p in parts for x in p.get("accounts", []))),
              "reason": "; ".join(reasons)}
    _BANS = {"blocklist": merged, "source": "+".join(sources) or "none", "hash": digest, "error": err, "file": str(f) if f else None}
    return _BANS


def norm_account(handle) -> str:
    """"@Acme.Studio" -> "acme.studio"; anything that is not a plausible handle -> ""."""
    h = str(handle or "").strip().lstrip("@").lower()
    return h if re.fullmatch(r"[a-z0-9_.-]{1,64}", h) else ""


def local_bans_file() -> Path:
    """Accounts banned with "aibf accounts ban"; merged into the blocklist as source "local"."""
    return home() / "blocklist.local.json"


def blocked_account(handle) -> str | None:
    """"BLOCK: @x is on the blocklist (...)" when the posting account is banned, else None."""
    h = norm_account(handle)
    b = blocklist()
    if h and h in (b.get("accounts") or []):
        return f"BLOCK: @{h} is on the blocklist ({b.get('reason') or 'blocklist'})"
    return None


def blocklist() -> dict:
    b = bans()["blocklist"]
    return b if isinstance(b, dict) else {}


def blocked(text: str) -> str | None:
    """"BLOCK: ..." when text is a URL, host/path, git@ remote or bare owner/repo of a banned source, else None."""
    b = blocklist()
    pats = [str(x).lower() for x in b.get("repos", [])]
    doms = [str(x).lower().lstrip(".") for x in b.get("domains", [])]
    if not (pats or doms):
        return None
    reason = b.get("reason") or "blocklist"
    t = str(text or "").strip().strip("'\"<>()[]").removeprefix("git+")
    if not t or any(c.isspace() for c in t):
        return None
    m = re.match(r"^[\w.-]+@([\w.-]+):/?(.+)$", t)
    if m and "://" not in t:
        host, path = m.group(1), m.group(2)
    else:
        u = urllib.parse.urlsplit(t if "://" in t else "https://" + t)
        host, path = (u.hostname or "").lower(), u.path
        if "://" not in t and "." not in host:  # bare owner/repo
            host, path = "github.com", t
    host = host.lower().rstrip(".")
    if host and any(host == d or host.endswith("." + d) for d in doms):
        return f"BLOCK: {host} is on the blocklist ({reason})"
    if host in CODE_HOSTS:
        segs = [x for x in path.split("/") if x]
        while segs and segs[0].lower() in PATH_PREFIXES:
            segs.pop(0)
        if segs:
            slug = f"{segs[0]}/{segs[1].removesuffix('.git') if len(segs) > 1 else ''}".lower()
            owner_only = len(segs) == 1 and any(q.startswith(segs[0].lower() + "/") and q.endswith("/*") for q in pats)
            if owner_only or (len(segs) > 1 and any(fnmatch.fnmatchcase(slug, q) for q in pats)):
                return f"BLOCK: {slug.rstrip('/')} is on the blocklist ({reason})"
    return None


def have_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def abs_path(p) -> Path:
    """An absolute path without resolving links. Children run in another directory, so paths handed to them are absolute."""
    return Path(os.path.abspath(os.fspath(p)))


def neutral_cwd() -> str:
    """The directory children run in: an empty folder of ours, never the caller's current directory, which may hold
    planted files (yt_dlp.py, ffmpeg.exe, ...)."""
    d = home() / ".run"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def run(cmd, timeout=600, cwd=None, env=None):
    """Run a program and return (exit code, stdout, stderr). The program is looked up on PATH only (never in the
    current directory) and runs in a neutral directory unless cwd says otherwise. A program that is missing is
    reported as exit code 127, not as an exception."""
    exe = which(str(cmd[0])) if cmd else None
    if exe is None:
        return 127, "", f"{cmd[0] if cmd else ''}: not found"
    try:
        r = subprocess.run([exe, *[str(c) for c in cmd[1:]]], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=env or ENV, cwd=cwd or neutral_cwd())
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out after {timeout}s"
    return r.returncode, r.stdout or "", r.stderr or ""


# ---------------------------------------------------------------- links

def split_urls(text: str) -> list[str]:
    # People paste links glued together ("...=https://x.com/..."), so split on every scheme.
    text = re.sub(r"(?<!\s)(https?://)", r" \1", text)
    out = []
    for u in ANY_URL.findall(text):
        u = u.rstrip(".,;")
        if u not in out:
            out.append(u)
    return out


def normalize(url: str) -> tuple[str, dict]:
    """Canonical form used as cache key and ledger key. Returns (url, hints)."""
    p = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(p.query)
    kept = {k: v[0] for k, v in q.items() if k in KEEP_PARAMS}
    host = p.netloc.lower().removeprefix("www.").removeprefix("m.")
    if host == "tiktok.com":
        # yt-dlp's TikTok extractor only matches the www host.
        host = "www.tiktok.com"
    # X media links (".../status/123/video/1") point at the same post.
    path = re.sub(r"(/status/\d+)/(?:video|photo)/\d+/?$", r"\1", p.path).rstrip("/") + "/"
    base = urllib.parse.urlunsplit(("https", host, path, "", ""))
    hints = {}
    if "img_index" in kept:
        try:
            hints["focus_slide"] = int(kept.pop("img_index"))
        except ValueError:
            kept.pop("img_index", None)
    if kept:
        base += "?" + urllib.parse.urlencode(sorted(kept.items()))
    return base, hints


PLATFORM_DOMAINS = [("instagram.com", "instagram"), ("tiktok.com", "tiktok"), ("youtube.com", "youtube"),
                    ("youtu.be", "youtube"), ("facebook.com", "facebook"), ("fb.watch", "facebook"),
                    ("x.com", "x"), ("twitter.com", "x"), ("linkedin.com", "linkedin"),
                    ("threads.net", "threads"), ("threads.com", "threads"), ("reddit.com", "reddit"),
                    ("redd.it", "reddit"), ("github.com", "github")]


def platform(url: str) -> str:
    """Platform by exact host or subdomain, so "box.com" is not X and "notyoutu.example" is not YouTube."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    for domain, name in PLATFORM_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return name
    return "web"


def item_id(norm: str) -> str:
    m = re.search(r"/(?:p|reel|reels|tv|shorts|status|video|r|share/r|share/v)/([A-Za-z0-9_-]+)", norm)
    if not m and platform(norm) == "youtube":
        m = re.search(r"[?&]v=([A-Za-z0-9_-]+)", norm) or re.search(r"youtu\.be/([A-Za-z0-9_-]+)", norm)
    tail = m.group(1) if m else hashlib.sha1(norm.encode()).hexdigest()[:10]
    return f"{platform(norm)}-{tail}"


# ---------------------------------------------------------------- signals

def signals(text: str, extra_bait: list[str] | None = None) -> dict:
    """Everything in a caption, comment thread, OCR dump or transcript that points at a source."""
    gh = sorted({f"{a}/{b.removesuffix('.git')}" for a, b in GH_URL.findall(text)})
    cands = sorted({f"{a}/{b}" for a, b in OWNER_REPO.findall(text)
                    if not re.match(r"^\d+$", a) and "." not in a and f"{a}/{b}" not in gh})
    bait = bait_regex(extra_bait)
    return {
        "banned": sorted({w for w in map(blocked, gh + cands + [u.rstrip(".,;") for u in ANY_URL.findall(text)]) if w}),
        "bait": sorted({m.group(0).strip() for m in bait.finditer(text)}),
        "github": gh,
        "owner_repo_candidates": cands[:20],
        "installs": sorted(set(INSTALL.findall(text))),
        "urls": sorted({u.rstrip(".,;") for u in ANY_URL.findall(text) if "instagram.com/explore" not in u}),
        "handles": sorted(set(HANDLE.findall(text)))[:30],
        "hashtags": sorted({h.lower() for h in HASHTAG.findall(text)})[:30],
    }


# ---------------------------------------------------------------- media

# Every yt-dlp call starts with these. --ignore-config skips the user's and the system's yt-dlp
# config files, so a --cookies-from-browser, --cookies, --netrc or --exec set there never applies;
# the explicit --no-* flags state the same intent on the command line.
YTDLP_SAFE = ["--ignore-config", "--no-cookies", "--no-cookies-from-browser", "--no-exec",
              "--no-batch-file", "--no-warnings"]
MAX_VIDEO_SIZE = "500M"


def ytdlp_cmd(*args: str, url: str) -> list[str]:
    """yt-dlp argv: safe defaults first, then the options, then "--" so the URL is never read as a flag.
    "-P" keeps the current directory off sys.path, so a yt_dlp.py planted in it is never imported (run() also
    starts the child in a neutral directory)."""
    return [sys.executable, "-P", "-m", "yt_dlp", *YTDLP_SAFE, *args, "--", url]


def fetch_refusal(url: str) -> str | None:
    """Why a URL must not be handed to a fetcher that resolves hosts itself (yt-dlp, a browser, an external
    command): not http(s), credentials, or a host that resolves to a non-public address. None when it may go."""
    return SAFE.url_problem(url)


def ytdlp_json(url: str, comments: bool = True) -> tuple[dict | None, str]:
    if not have_module("yt_dlp"):
        return None, "yt-dlp not installed (pip install yt-dlp)"
    why = fetch_refusal(url)
    if why:
        return None, f"refused: {why}"
    with SAFE.GuardedProxy() as guard:
        opts = ["--proxy", guard.url, "-J", "--ignore-no-formats-error",
                "--no-playlist" if platform(url) == "youtube" else "--yes-playlist"]
        if comments:
            # Authors often drop the real link in a reply or pinned comment, and commenters name the repo.
            opts += ["--get-comments", "--extractor-args", "youtube:max_comments=200,all,20,5"]
        try:
            code, out, err = run(ytdlp_cmd(*opts, url=url), timeout=240)
        except subprocess.TimeoutExpired:
            code, out, err = 1, "", "timeout"
        refused = list(guard.refused)
    if refused and (code != 0 or not out.strip()):
        return None, "refused by host guard: " + "; ".join(refused[:3])
    if (code != 0 or not out.strip()) and comments:
        return ytdlp_json(url, comments=False)
    if code != 0 or not out.strip():
        return None, err.strip()[-600:]
    try:
        return json.loads(out), ""
    except json.JSONDecodeError as e:
        return None, f"bad json: {e}"


def best_thumb(e: dict) -> str | None:
    th = [t for t in (e.get("thumbnails") or []) if t.get("url")]
    if th:
        th.sort(key=lambda t: (t.get("width") or 0) * (t.get("height") or 0) or t.get("preference") or 0)
        return th[-1]["url"]
    return e.get("thumbnail")


MAX_DOWNLOAD_BYTES = 20_000_000
DOWNLOAD_TIMEOUT = 60


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to http(s); urllib would otherwise also follow ftp:// targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            raise urllib.error.URLError(f"redirect to a non-http(s) URL refused: {newurl[:80]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# Every fetch of an untrusted URL (post pages, thumbnails, slides, search APIs) goes through this opener: public
# addresses only, checked at connect time and again on every redirect hop (see aibf_safety.py).
_OPENER = SAFE.guarded_opener(_HttpOnlyRedirects())


def download(url: str, dest: Path, max_bytes: int | None = None, timeout: float | None = None) -> bool:
    """Fetch a thumbnail or slide image. The URL comes from page metadata, so it is untrusted:
    only http(s), only http(s) redirects, a byte cap and a timeout. Returns False on any failure
    and never leaves a partial file behind."""
    max_bytes = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    if urllib.parse.urlsplit(str(url)).scheme.lower() not in ("http", "https"):
        return False
    part = dest.with_name(dest.name + ".part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with _OPENER.open(req, timeout=timeout or DOWNLOAD_TIMEOUT) as r, open(part, "wb") as f:
            size = 0
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("response larger than the download cap")
                f.write(chunk)
        if size == 0:
            raise ValueError("empty response")
        part.replace(dest)
        return True
    except Exception as e:
        if isinstance(e, urllib.error.HTTPError):
            e.close()  # an HTTPError holds the open response; close it instead of leaking the socket
        part.unlink(missing_ok=True)
        return False


def has_video_formats(e: dict) -> bool:
    return any(f.get("vcodec") not in (None, "none") for f in (e.get("formats") or []))


def get_video(url: str, d: Path, max_h: int, item: int | None = None) -> Path | None:
    done = [p for p in d.glob("video.*") if p.suffix in (".mp4", ".webm", ".mkv")]
    if done:
        return done[0]
    if not have_module("yt_dlp") or fetch_refusal(url):
        return None
    d.mkdir(parents=True, exist_ok=True)
    out = d / "video.%(ext)s"
    pick = ["--yes-playlist", "--playlist-items", str(item)] if item else ["--no-playlist"]
    with SAFE.GuardedProxy() as guard:
        run(ytdlp_cmd("--proxy", guard.url, *pick, "-f", f"bv*[height<={max_h}]+ba/b[height<={max_h}]/bv*+ba/b",
                      "--merge-output-format", "mp4", "--max-filesize", MAX_VIDEO_SIZE, "-o", str(out), url=url),
            timeout=1200)
    vids = sorted(p for p in d.glob("video.*") if p.suffix in (".mp4", ".webm", ".mkv"))
    return vids[0] if vids else None


def ffprobe_duration(v: Path) -> float:
    _, out, _ = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(v)], 60)
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


def has_audio(v: Path) -> bool:
    _, out, _ = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                     "-of", "csv=p=0", str(v)], 60)
    return bool(out.strip())


def frames(v: Path, d: Path, dur: float, max_frames: int) -> list[str]:
    fd = d / "frames"
    fd.mkdir(exist_ok=True)
    n = max(4, min(max_frames, int(dur / 1.5) if dur < 60 else max_frames))
    fps = n / dur if dur > 0 else 1
    run(["ffmpeg", "-v", "error", "-y", "-i", str(v), "-vf", f"fps={fps:.5f},scale=960:-2",
         "-frames:v", str(n), "-q:v", "3", "-threads", "1", str(fd / "f%03d.jpg")], 600)
    return make_sheets(sorted(fd.glob("f*.jpg")), d, "sheet")


def make_sheets(files: list[Path], d: Path, prefix: str) -> list[str]:
    # Contact sheets: 3x3 tiles, so the model reads 9 images at once and zooms only when text is small.
    sheets = []
    for i in range(0, len(files), 9):
        chunk = files[i:i + 9]
        sheet = d / f"{prefix}{i // 9 + 1}.jpg"
        cols = min(3, len(chunk))
        inputs = [a for p in chunk for a in ("-i", str(p))]
        # Slides differ in size, so each is padded into the same 640x800 cell before tiling.
        cells = "".join(f"[{k}:v]scale=640:800:force_original_aspect_ratio=decrease,"
                        f"pad=640:800:(ow-iw)/2:(oh-ih)/2:color=black[c{k}];" for k in range(len(chunk)))
        layout = "|".join(f"{(k % cols) * 644}_{(k // cols) * 804}" for k in range(len(chunk)))
        graph = cells + "".join(f"[c{k}]" for k in range(len(chunk)))
        graph += (f"xstack=inputs={len(chunk)}:layout={layout}:fill=black" if len(chunk) > 1 else "null")
        graph += ",format=yuvj420p"
        run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, "-frames:v", "1", "-q:v", "4",
             "-threads", "1", str(sheet)], 300)
        if sheet.exists():
            sheets.append(sheet.name)
    return sheets


_WHISPER = None


def transcribe(v: Path, d: Path, model: str) -> str | None:
    """Local transcription with faster-whisper. Returns the language, or None when unavailable."""
    global _WHISPER
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None

    def go():
        segs, info = _WHISPER.transcribe(str(v), vad_filter=True)
        return [f"[{int(s.start // 60):02d}:{int(s.start % 60):02d}] {s.text.strip()}" for s in segs], info

    if _WHISPER is None:
        try:
            _WHISPER = WhisperModel(model, device="cuda", compute_type="float16")
        except Exception:
            _WHISPER = WhisperModel(model, device="cpu", compute_type="int8")
    try:
        lines, info = go()
    except Exception:
        # CUDA libraries can be present at load time but missing at run time; retry on CPU once.
        _WHISPER = WhisperModel(model, device="cpu", compute_type="int8")
        lines, info = go()
    (d / "transcript.txt").write_text(f"# language: {info.language}\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return info.language


_OCR = None


def ocr_images(files: list[Path], d: Path, drop_empty: bool = False) -> str:
    """OCR every image, keep one copy of each distinct screen, write ocr.txt."""
    global _OCR
    try:
        from rapidocr import RapidOCR
    except ImportError:
        return ""
    import logging
    if _OCR is None:
        _OCR = RapidOCR()
        logging.getLogger("RapidOCR").setLevel(logging.WARNING)
    out, last = [], ""
    for f in files:
        try:
            r = _OCR(str(f))
        except Exception:
            continue
        txts = [t.strip() for t, sc in zip(r.txts or [], r.scores or []) if sc >= 0.6 and len(t.strip()) > 1]
        if not txts:
            if drop_empty:
                f.unlink(missing_ok=True)
            continue
        key = " ".join(txts)
        # A screen held for several seconds yields the same text on consecutive frames; keep the first.
        if last and difflib.SequenceMatcher(None, key, last).ratio() > 0.85:
            if drop_empty:
                f.unlink(missing_ok=True)
            continue
        last = key
        out.append(f"## {f.name}\n" + "\n".join(txts))
    text = "\n\n".join(out)
    (d / "ocr.txt").write_text(text + "\n", encoding="utf-8")
    return text


def text_frames(v: Path, d: Path, dur: float, fps: float, cap: int) -> str:
    """Dense sampling for OCR: only frames that carry new on-screen text survive in text_frames/."""
    td = d / "text_frames"
    td.mkdir(exist_ok=True)
    rate = min(fps, cap / dur) if dur > 0 else fps
    run(["ffmpeg", "-v", "error", "-y", "-i", str(v), "-vf", f"fps={rate:.5f},scale=1280:-2",
         "-frames:v", str(cap), "-q:v", "3", "-threads", "1", str(td / "t%04d.jpg")], 900)
    # Name frames by timestamp so the report can cite "text at 00:14".
    for p in sorted(td.glob("t*.jpg")):
        sec = (int(p.stem[1:]) - 1) / rate
        p.rename(td / f"at{int(sec // 60):02d}m{int(sec % 60):02d}s_{p.stem}.jpg")
    return ocr_images(sorted(td.glob("at*.jpg")), d, drop_empty=True)


def media_notes(args) -> list[str]:
    """Say up front what this run cannot do, instead of failing silently."""
    notes = []
    if not which("ffmpeg") or not which("ffprobe"):
        notes.append("skipped: frames, contact sheets and video OCR (ffmpeg/ffprobe not on PATH)")
    if not args.no_ocr and not have_module("rapidocr"):
        notes.append("skipped: OCR (rapidocr not installed)")
    if not args.no_transcript and not have_module("faster_whisper"):
        notes.append("skipped: transcript (faster-whisper not installed)")
    return notes


def video_evidence(v: Path, d: Path, args, s: dict) -> str:
    """OCR and transcript for one video; returns the text, leaves files in d."""
    dur = ffprobe_duration(v)
    text = ""
    if not args.no_ocr:
        text += text_frames(v, d, dur, args.ocr_fps, args.ocr_cap)
    tr = d / "transcript.txt"
    if tr.exists() and tr.stat().st_size > 20:
        # Transcription is the slow step; a refresh reuses it.
        s.setdefault("transcript_lang", tr.read_text(encoding="utf-8").split("\n", 1)[0].removeprefix("# language: "))
        text += "\n" + tr.read_text(encoding="utf-8")
    elif not args.no_transcript and has_audio(v):
        lang = transcribe(v, d, args.whisper)
        if lang and tr.exists():
            s.setdefault("transcript_lang", lang)
            text += "\n" + tr.read_text(encoding="utf-8")
    return text


def comments_text(meta: dict, d: Path, limit: int = 60) -> str:
    cs = meta.get("comments") or []
    if not cs:
        return ""
    author = meta.get("uploader_id") or meta.get("channel_id")

    def by_author(c):
        return bool(c.get("author_is_uploader")) or (author is not None and c.get("author_id") == author)

    cs = sorted(cs, key=lambda c: (not by_author(c), -(c.get("like_count") or 0)))[:limit]
    lines = [("[AUTHOR] " if by_author(c) else "")
             + f"{c.get('author') or '?'} ({c.get('like_count') or 0}): {(c.get('text') or '').strip()}" for c in cs]
    text = "\n".join(lines)
    (d / "comments.txt").write_text(text + "\n", encoding="utf-8")
    return text


# ---------------------------------------------------------------- ledger

def ledger_path() -> Path:
    return home() / "ledger.jsonl"


def ledger_rows() -> list[dict]:
    p = ledger_path()
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


REP_DECAY_DAYS = 180     # a verdict weighs 1 today and 0 after this many days (linear)
REP_CHEAP_PASS = 3.0     # an account at or above this decayed score gets the cheap pass unless --full
REP_POINTS_PER_UNIT = 50 # points of part E per unit of decayed score (capped at 149 in aibf_score.py)
REP_BAD = {"BULLSHIT": 1.0, "BLOCK": 1.0, "MALWARE": 1.0, "OVERSOLD": 0.5}


def _live_rows() -> list[dict]:
    """Ledger rows with an account, minus everything an "accounts forgive" row wiped (rows before it, per account)."""
    rows = ledger_rows()
    last_forgive = {}
    for i, r in enumerate(rows):
        if r.get("forgive") and norm_account(r.get("account")):
            last_forgive[norm_account(r.get("account"))] = i
    out = []
    for i, r in enumerate(rows):
        a = norm_account(r.get("account"))
        if not a or r.get("forgive") or i < last_forgive.get(a, -1):
            continue
        out.append(r)
    return out


def reputation() -> dict:
    rep = {}
    for r in _live_rows():
        a = r.get("account")
        c = rep.setdefault(a, {})
        c[r.get("verdict", "?")] = c.get(r.get("verdict", "?"), 0) + 1
    return {a: ", ".join(f"{k} {v}" for k, v in c.items()) for a, c in rep.items()}


def _verdict_key(v) -> str:
    v = str(v or "").upper()
    return "BULLSHIT" if v.startswith("BULLSHIT") else v.split(" ")[0]


def reputation_score(handle, today: dt.date | None = None) -> dict:
    """Decayed reputation of one account: {"account", "score", "points", "verdicts", "summary"}.
    Every bad verdict weighs 1 (OVERSOLD 0.5) on the day it was recorded and fades linearly to 0 over 180 days."""
    h = norm_account(handle)
    today = today or dt.date.today()
    score, counts = 0.0, {}
    for r in _live_rows():
        if norm_account(r.get("account")) != h:
            continue
        v = _verdict_key(r.get("verdict"))
        counts[v] = counts.get(v, 0) + 1
        try:
            age = (today - dt.date.fromisoformat(str(r.get("date"))[:10])).days
        except ValueError:
            age = 0
        score += REP_BAD.get(v, 0.0) * max(0.0, 1 - max(age, 0) / REP_DECAY_DAYS)
    score = round(score, 2)
    summary = f"@{h}: decayed score {score}" + (f" ({', '.join(f'{k} {n}' for k, n in counts.items())})" if counts else "")
    return {"account": h, "score": score, "points": round(score * REP_POINTS_PER_UNIT), "verdicts": counts,
            "cheap_pass": score >= REP_CHEAP_PASS, "summary": summary}


# ---------------------------------------------------------------- fetch

def fetch_one(url: str, args) -> dict:
    norm, hints = normalize(url)
    why = blocked(url) or blocked(norm)
    if why:
        return {"input": url, "url": norm, "platform": platform(norm), "verdict": "BLOCK", "reachable": False, "notes": [why], **hints}
    iid = item_id(norm)
    d = home() / "items" / iid
    summary_f = d / "summary.json"
    if summary_f.exists() and not args.refresh:
        s = json.loads(summary_f.read_text(encoding="utf-8"))
        s["cached"] = True
        s.update(hints)
        return s
    d.mkdir(parents=True, exist_ok=True)
    s = {"id": iid, "input": url, "url": norm, "platform": platform(norm), "dir": d.as_posix(), **hints,
         "fetched": dt.datetime.now().isoformat(timespec="seconds"), "reachable": False, "notes": []}
    meta, err = ytdlp_json(norm)
    if meta is None and s["platform"] in ("web", "github", "linkedin"):
        s["notes"].append("no media extractor; read the page with a web fetch tool")
    if meta is None:
        s["notes"].append(f"yt-dlp: {err or 'no data'}")
        summary_f.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        return s
    s["reachable"] = True
    s["notes"] += media_notes(args)
    # Some extractors return the handle with its "@", some without; store it bare.
    for k in ("uploader_id", "channel", "uploader"):
        if isinstance(meta.get(k), str):
            meta[k] = meta[k].lstrip("@")
    entries = [e for e in (meta.get("entries") or [meta]) if e] or [meta]
    # Carousel slides repeat the post caption; keep the first non-empty one.
    caption = next((e.get("description") for e in [meta, *entries] if e.get("description")), "") or ""
    title = meta.get("title") or entries[0].get("title") or ""
    # Instagram gives a numeric uploader_id; the readable handle only shows up in "Video by <handle>".
    by = re.search(r"by @?([A-Za-z0-9_.]{2,30})$", title.strip())
    s.update({
        "account": (by.group(1) if by and s["platform"] == "instagram" else None)
        or meta.get("uploader_id") or meta.get("channel") or entries[0].get("uploader_id")
        or meta.get("uploader") or entries[0].get("uploader"),
        "account_name": meta.get("uploader") or entries[0].get("uploader"),
        "title": title, "upload_date": meta.get("upload_date") or entries[0].get("upload_date"),
        "views": meta.get("view_count") or entries[0].get("view_count"),
        "likes": meta.get("like_count") or entries[0].get("like_count"),
        "comments": meta.get("comment_count") or entries[0].get("comment_count"),
        "kind": "carousel" if len(entries) > 1 else ("video" if has_video_formats(entries[0]) else "image"),
        "slides": len(entries),
    })
    (d / "caption.txt").write_text(f"{title}\n\n{caption}\n", encoding="utf-8")
    text = f"{title}\n{caption}\n" + comments_text(meta, d)
    s["comments_read"] = len(meta.get("comments") or [])
    sheets, slide_files = [], []
    if s["kind"] in ("carousel", "image"):
        sd = d / "slides"
        sd.mkdir(exist_ok=True)
        video_slides = []
        for i, e in enumerate(entries, 1):
            if has_video_formats(e):
                video_slides.append(i)
            t = best_thumb(e)
            if t and download(t, sd / f"s{i:02d}.jpg"):
                slide_files.append(f"slides/s{i:02d}.jpg")
        sheets = make_sheets([d / f for f in slide_files], d, "slidesheet")
        if not args.no_ocr:
            text += "\n" + ocr_images([d / f for f in slide_files], d)
        # Video slides: each gets its own OCR and transcript, then they are stitched into the item files.
        ocr_parts, tr_parts = [], []
        # The slide the user pointed at is read first, whatever the cap.
        focus = s.get("focus_slide")
        if focus in video_slides:
            video_slides.remove(focus)
            video_slides.insert(0, focus)
        for i in video_slides[:args.max_video_slides]:
            vd = sd / f"v{i:02d}"
            v = get_video(norm, vd, args.max_height, item=i)
            if not v:
                s["notes"].append(f"slide {i} video download failed")
                continue
            text += "\n" + video_evidence(v, vd, args, s)
            for name, parts in (("ocr.txt", ocr_parts), ("transcript.txt", tr_parts)):
                if (vd / name).exists():
                    parts.append(f"# slide {i}\n" + (vd / name).read_text(encoding="utf-8"))
            if not args.keep_video:
                v.unlink(missing_ok=True)
        if ocr_parts:
            prev = (d / "ocr.txt").read_text(encoding="utf-8") if (d / "ocr.txt").exists() else ""
            (d / "ocr.txt").write_text(prev + "\n" + "\n".join(ocr_parts), encoding="utf-8")
        if tr_parts:
            (d / "transcript.txt").write_text("\n".join(tr_parts), encoding="utf-8")
            s["transcript_lang"] = "per slide"
        if len(video_slides) > args.max_video_slides:
            s["notes"].append(f"only first {args.max_video_slides} of {len(video_slides)} video slides read")
    else:
        v = get_video(norm, d, args.max_height)
        if v:
            dur = ffprobe_duration(v) or float(meta.get("duration") or 0)
            s["duration_s"] = round(dur, 1)
            sheets = frames(v, d, dur, args.max_frames)
            text += "\n" + video_evidence(v, d, args, s)
            if (d / "text_frames").exists():
                s["text_frames"] = len(list((d / "text_frames").glob("at*.jpg")))
            if not args.keep_video:
                v.unlink(missing_ok=True)
        else:
            s["notes"].append("video download failed; judging on caption and comments only")
    s["sheets"] = sheets
    s["slide_files"] = slide_files
    s["signals"] = signals(text)
    prior = [r for r in ledger_rows() if r.get("url") == norm]
    if prior:
        s["prior_verdict"] = prior[-1]
    summary_f.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    return s


def batch_markdown(rows: list[dict], stamp: str, accounts: dict) -> list[str]:
    md = [f"# Batch {stamp}: {len(rows)} links", ""]
    for i, r in enumerate(rows, 1):
        if "error" in r:
            md += [f"## {i}. ERROR {r['input']}", f"`{r['error']}`", ""]
            continue
        acc = r.get("account") or "?"
        rep = accounts.get(acc)
        md += [f"## {i}. {r['id']} ({r['platform']}, {r.get('kind', '?')}) @{acc}" + (" [cached]" if r.get("cached") else ""),
               f"- url: {r['url']}" + (f" (focus slide {r['focus_slide']})" if r.get("focus_slide") else ""),
               f"- dir: {r['dir']}"]
        if rep:
            md.append(f"- account history: {rep}")
        if r.get("prior_verdict"):
            md.append(f"- PRIOR VERDICT: {r['prior_verdict'].get('verdict')}: {r['prior_verdict'].get('finding', '')}")
        if not r.get("reachable"):
            md.append(f"- UNREACHABLE: {'; '.join(r.get('notes', []))}")
        else:
            sg = r.get("signals", {})
            have = [f for f in ("ocr.txt", "comments.txt") if (Path(r["dir"]) / f).exists()]
            md.append("- read: caption.txt" + (", transcript.txt" if r.get("transcript_lang") else "")
                      + "".join(f", {f}" for f in have)
                      + (f", sheets {', '.join(r['sheets'])}" if r.get("sheets") else "")
                      + (f", {len(r['slide_files'])} slides in slides/" if r.get("slide_files") else "")
                      + (f", {r['text_frames']} text frames in text_frames/" if r.get("text_frames") else ""))
            if r.get("comments_read"):
                md.append(f"- comments read: {r['comments_read']}")
            for k in ("bait", "github", "installs", "owner_repo_candidates", "urls"):
                if sg.get(k):
                    md.append(f"- {k}: {', '.join(sg[k][:12])}")
            for n in r.get("notes", []):
                md.append(f"- note: {n}")
        md.append("")
    return md


def read_inputs(args) -> str:
    text = " ".join(args.inputs)
    if args.file:
        text += " " + Path(args.file).read_text(encoding="utf-8")
    return text


def cmd_fetch(args):
    urls = split_urls(read_inputs(args))
    if not urls:
        print("no links found")
        return
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    bd = home() / "batches" / stamp
    bd.mkdir(parents=True, exist_ok=True)
    rows = []
    for u in urls:
        print(f"... {u}", file=sys.stderr, flush=True)
        try:
            rows.append(fetch_one(u, args))
        except Exception as e:
            rows.append({"input": u, "error": repr(e)})
    md = batch_markdown(rows, stamp, reputation())
    (bd / "batch.md").write_text("\n".join(md), encoding="utf-8")
    (bd / "batch.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join(md))
    print(f"\nbatch: {(bd / 'batch.md').as_posix()}")


def cmd_signals(args):
    print(json.dumps(signals(read_inputs(args)), ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- inventory and have

def frontmatter(p: Path) -> dict:
    try:
        t = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    m = re.match(r"---\s*\n(.*?)\n---", t, re.S)
    if not m:
        return {"name": p.parent.name, "description": t[:200]}
    fm = m.group(1)
    name = re.search(r"^name:\s*(.+)$", fm, re.M)
    desc = re.search(r"^description:\s*(?:>-?|\|)?\s*(.*?)(?=^\w[\w-]*:|\Z)", fm, re.M | re.S)
    clean = re.sub(r"\s+", " ", desc.group(1)).strip().strip('"') if desc else ""
    return {"name": name.group(1).strip().strip('"') if name else p.parent.name, "description": clean[:280]}


INDEX_GLOBS = ["README*", "readme*", "package.json", "requirements*.txt", "pyproject.toml", "SKILL.md", "CLAUDE.md",
               "AGENTS.md", "docs/*.md", "tools/*.py", "tools/*.mjs", "scripts/*.py", "scripts/*.mjs"]
INDEX_SKIP = ["node_modules", ".git", "dist", "build", ".next", "venv", ".venv", "__pycache__", "vendor"]
# Starts each file inside a have-index text. It never occurs in Markdown, so a "### Heading"
# in an indexed README is not mistaken for the path of the file it came from.
INDEX_MARK = "\x1e@@ "


def mcp_server_names(cfg_files: list[Path]) -> list[str]:
    """MCP server NAMES only; config values can hold secrets and are never read out."""
    names = set()
    for cfg in cfg_files:
        data = load_json(cfg)
        names |= set((data.get("mcpServers") or {}).keys())
        for proj in (data.get("projects") or {}).values():
            if isinstance(proj, dict):
                names |= set((proj.get("mcpServers") or {}).keys())
    return sorted(names)


def cmd_inventory(args):
    claude = claude_dir()
    inv = {"skills": [], "plugin_skills": [], "plugins": [], "agents": [], "mcp_servers": [], "projects": []}
    for f in sorted((claude / "skills").glob("*/SKILL.md")):
        inv["skills"].append({**frontmatter(f), "path": f.parent.as_posix()})
    cache = claude / "plugins" / "cache"
    if cache.exists():
        seen = set()
        # Layout: cache/<marketplace>/<plugin>/<version>/skills/<skill>/SKILL.md
        for f in cache.glob("*/*/*/skills/*/SKILL.md"):
            fm = frontmatter(f)
            key = (f.parts[-6] if len(f.parts) > 6 else "", fm.get("name"))
            if key in seen:
                continue
            seen.add(key)
            inv["plugin_skills"].append({**fm, "plugin": f.parents[2].parent.name})
    data = load_json(claude / "plugins" / "installed_plugins.json")
    if data:
        inv["plugins"] = sorted((data.get("plugins") or data).keys())
    inv["agents"] = sorted(p.stem for p in (claude / "agents").glob("*.md")) if (claude / "agents").exists() else []
    # Claude Code keeps .claude.json in the home directory, or inside CLAUDE_CONFIG_DIR when that is set.
    home_json = claude / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"
    inv["mcp_servers"] = mcp_server_names([home_json, claude / "settings.json", Path.cwd() / ".mcp.json"])
    roots, _ = project_roots()
    state = home().resolve()
    for rp in roots:
        if not rp.is_dir():
            continue
        # The firewall's own state (quarantined repos) must never count as something the user has.
        subs = [x for x in rp.iterdir() if x.is_dir() and not x.name.startswith((".", "$", "_"))
                and x.resolve() != state]
        for sub in sorted(subs):
            readme = next((sub / n for n in ("README.md", "readme.md", "README.txt") if (sub / n).exists()), None)
            first = ""
            if readme:
                for line in readme.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip().lstrip("#").strip()
                    if line:
                        first = line[:160]
                        break
            inv["projects"].append({"name": sub.name, "path": sub.as_posix(), "readme": first,
                                    "git": (sub / ".git").exists()})
    out = home() / "inventory.json"
    out.write_text(json.dumps(inv, ensure_ascii=False, indent=2), encoding="utf-8")
    md = [f"# Inventory {dt.date.today()}",
          f"skills {len(inv['skills'])}, plugin skills {len(inv['plugin_skills'])}, plugins {len(inv['plugins'])}, "
          f"agents {len(inv['agents'])}, MCP {len(inv['mcp_servers'])}, projects {len(inv['projects'])}", "", "## Skills"]
    md += [f"- {s['name']}: {s['description'][:160]}" for s in inv["skills"]]
    md += ["", "## Plugin skills"] + [f"- {s['plugin']}:{s['name']}: {s['description'][:100]}" for s in inv["plugin_skills"]]
    md += ["", "## Agents", ", ".join(inv["agents"]), "", "## MCP servers", ", ".join(inv["mcp_servers"]), "", "## Projects"]
    md += [f"- {p['name']} ({p['path']}): {p['readme']}" for p in inv["projects"]]
    (home() / "inventory.md").write_text("\n".join(md), encoding="utf-8")
    n = build_have_index(inv["projects"], INDEX_GLOBS + list(settings().get("index_globs", [])))
    print("\n".join(md[:2]))
    if not roots:
        print("no project roots configured: set AIBF_PROJECT_ROOTS or project_roots in config.json")
    print(f"inventory: {(home() / 'inventory.md').as_posix()}, have-index: {n} files")


def index_files(root: Path, globs: list[str]) -> list[Path]:
    rg = which("rg")
    if rg:
        cmd = [rg, "--files", "--max-depth", "3", "--no-messages"]
        for g in globs:
            cmd += ["-g", g]
        for s_ in INDEX_SKIP:
            cmd += ["-g", f"!**/{s_}/**"]
        try:
            # Globs with a slash ("docs/*.md") are matched relative to rg's working directory.
            _, out, _ = run(cmd + ["."], 60, cwd=str(root))
            return [root / f.strip() for f in out.splitlines() if f.strip()][:300]
        except subprocess.TimeoutExpired:
            return []
    found = {}
    for g in globs:
        # dict keeps order and drops the duplicates that README* and readme* give on case-insensitive disks.
        found.update({f.resolve(): None for f in root.glob(g) if f.is_file()})
    return list(found)[:300]


def build_have_index(projects: list[dict], globs: list[str]) -> int:
    """One text file per project with its docs and manifests, so `have` greps megabytes, not whole drives."""
    idx = home() / "have_index"
    shutil.rmtree(idx, ignore_errors=True)
    idx.mkdir()
    total = 0
    for p in projects:
        chunks, size = [], 0
        for f in index_files(Path(p["path"]), globs):
            try:
                t = f.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                continue
            chunks.append(f"\n{INDEX_MARK}{f.as_posix()}\n{t}")
            size += len(t)
            if size > 400_000:
                break
        if chunks:
            (idx / f"{p['name']}.txt").write_text("".join(chunks), encoding="utf-8")
            total += len(chunks)
    return total


def grep_files(root: Path, kw: str) -> list[str]:
    """Files under root that mention kw (case-insensitive). ripgrep when present, else a plain walk."""
    rg = which("rg")
    if rg:
        _, out, _ = run([rg, "-i", "-l", "-F", "--no-messages", "-g", "!**/node_modules/**", kw, str(root)], 120)
        return [h for h in out.splitlines() if h.strip()]
    hits, low = [], kw.lower()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [x for x in dirnames if x not in ("node_modules", ".git")]
        for name in filenames:
            f = Path(dirpath) / name
            try:
                if f.stat().st_size > 1_000_000:
                    continue
                if low in f.read_text(encoding="utf-8", errors="ignore").lower():
                    hits.append(str(f))
            except OSError:
                continue
    return hits


def capabilities_file() -> Path:
    """What the user already has, written by hand or by an agent: <home>/capabilities.json.
    {"capabilities": [{"name": "video OCR", "keywords": ["rapidocr", "frame ocr"], "coverage": "HAVE", "where": "skill:x"}]}"""
    return home() / "capabilities.json"


def load_capabilities() -> list[dict]:
    f = capabilities_file()
    try:
        raw = json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else []
    except (OSError, ValueError) as e:
        print(f"aibf: WARNING {f} unreadable ({e}); coverage uses only the have index", file=sys.stderr)
        return []
    items = raw.get("capabilities", []) if isinstance(raw, dict) else raw
    out = []
    for c in items if isinstance(items, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            continue
        kws = [k.strip().lower() for k in (c.get("keywords") or [c["name"]]) if isinstance(k, str) and k.strip()]
        cov = str(c.get("coverage") or "HAVE").upper()
        out.append({"name": c["name"], "keywords": kws, "coverage": cov if cov in ("HAVE", "PARTIAL") else "HAVE",
                    "where": c.get("where") if isinstance(c.get("where"), str) else ""})
    return out


def auto_keywords(report: dict, limit: int = 8) -> list[str]:
    """Keywords for "have --auto" and for coverage: the best candidate's name, repo names, install and CLI names.
    @handles are never used: they name people, not capabilities."""
    kws = []
    cands = (report.get("match") or {}).get("candidates") or []
    if cands and cands[0].get("id"):
        kws.append(str(cands[0]["id"]).split("/")[-1])
    for c in report.get("clues") or []:
        v = str(c.get("value") or "")
        kind = str(c.get("kind") or "")
        if kind in ("github_repo", "huggingface", "owner_repo"):
            kws.append(v.rstrip("/").split("/")[-1])
        elif kind.endswith("_install") or kind == "cli_command":
            kws.append(v.split("/")[-1].split("@")[0] if not v.startswith("@") else v)
    out = []
    for k in kws:
        k = k.strip().strip("'\"").lower()
        if len(k) >= 3 and k not in out:
            out.append(k)
    return out[:limit]


def coverage(terms: list[str], index_hits: dict | None = None) -> dict:
    """HAVE (capabilities.json says the user has it), PARTIAL (a partial capability, or the name turns up in the
    user's skills, plugins or projects) or NEW. Keywords match whole words only."""
    caps = load_capabilities()
    matches = []
    for t in terms:
        tl = str(t).lower()
        for c in caps:
            for k in c["keywords"]:
                if k == tl or re.search(r"(?<![a-z0-9-])" + re.escape(k) + r"(?![a-z0-9-])", tl):
                    m = {"term": t, "capability": c["name"], "coverage": c["coverage"], "where": c["where"]}
                    if m not in matches:
                        matches.append(m)
                    break
    hits = {k: n for k, n in (index_hits or {}).items() if n}
    if any(m["coverage"] == "HAVE" for m in matches):
        status = "HAVE"
    elif matches or hits:
        status = "PARTIAL"
    else:
        status = "NEW"
    return {"status": status, "matches": matches[:10], "index_hits": hits, "terms": list(terms)[:8],
            "source": "capabilities.json" if caps else "none"}


def have_groups(kw: str, claude: Path, idx: Path | None) -> dict:
    """{place: [files]} where kw turns up: skills, plugin cache, agents, and the project index built by inventory."""
    groups = {}
    # Skills, plugins and agents are small enough to grep directly.
    for root, label in [(claude / "skills", "skill"), (claude / "plugins" / "cache", "plugin"),
                        (claude / "agents", "agent")]:
        if not root.exists():
            continue
        for h in grep_files(root, kw):
            hp = Path(h).resolve()
            if hp.is_relative_to(SKILL_DIR):
                continue
            rel = Path(h).relative_to(root).parts
            key = f"{label}:{rel[0] if label != 'plugin' else '/'.join(rel[:2])}"
            groups.setdefault(key, []).append(Path(h).as_posix())
    low = kw.lower()
    for f in (idx.glob("*.txt") if idx is not None and idx.exists() else []):
        t = f.read_text(encoding="utf-8", errors="replace")
        tl = t.lower()
        pos = tl.find(low)
        while pos != -1:
            head = t.rfind("\n" + INDEX_MARK, 0, pos)
            start = head + 1 + len(INDEX_MARK)
            src = t[start:t.find("\n", start)] if head != -1 else f.stem
            bucket = groups.setdefault(f"project:{f.stem}", [])
            if src not in bucket:
                bucket.append(src)
            pos = tl.find(low, pos + len(low))
    return groups


def _latest_report() -> Path | None:
    checks = home() / "checks"
    reps = sorted(checks.glob("*/report.json"), key=lambda p: p.stat().st_mtime) if checks.exists() else []
    return reps[-1] if reps else None


def cmd_have_auto(args):
    """have --auto [check folder | report.json]: keywords from a finished check, then coverage HAVE / PARTIAL / NEW."""
    src = Path(args.auto) if args.auto != "latest" else _latest_report()
    if src is not None and src.is_dir():
        src = src / "report.json"
    if src is None or not src.exists():
        raise SystemExit("have --auto: no report.json found; run a check first or give its folder")
    report = load_json(src)
    kws = [k.lower() for k in (args.keywords or [])] + [k for k in auto_keywords(report) if k not in (args.keywords or [])]
    idx = home() / "have_index"
    claude = claude_dir()
    hits = {kw: sum(len(v) for v in have_groups(kw, claude, idx).values()) for kw in kws}
    print(json.dumps({"report": src.as_posix(), "keywords": kws, "coverage": coverage(kws, hits)}, ensure_ascii=False, indent=2))


def cmd_have(args):
    """Is it already here? Greps skills, plugin cache, agents and the project index built by `inventory`."""
    if getattr(args, "auto", None):
        return cmd_have_auto(args)
    claude = claude_dir()
    idx = home() / "have_index"
    if not idx.exists():
        raise SystemExit("run `inventory` first: it builds the project index")
    if not args.keywords:
        raise SystemExit("have: give keywords, or --auto [check folder]")
    for kw in args.keywords:
        groups = have_groups(kw, claude, idx)
        total = sum(len(v) for v in groups.values())
        print(f"# {kw}: {total} files in {len(groups)} places")
        for g, fs in sorted(groups.items(), key=lambda x: -len(x[1]))[:args.limit]:
            print(f"- {g} ({len(fs)}): {', '.join(fs[:3])}")


# ---------------------------------------------------------------- GitHub

REPO_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO_NAME = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,99}")


def parse_repo(s: str) -> str:
    """owner/name from a GitHub URL or a bare slug. The slug ends up in a path and a clone URL,
    so anything outside GitHub's own character rules ("..", a leading "-", slashes) is refused."""
    s = s.strip()
    m = GH_URL.search(s)
    owner, name = (m.group(1), m.group(2)) if m else (s.split("/", 1) + [""])[:2]
    name = name.removesuffix(".git")
    if (REPO_OWNER.fullmatch(owner or "") and REPO_NAME.fullmatch(name or "")
            and name not in (".", "..") and not (not m and s.count("/") != 1)):
        return f"{owner}/{name}"
    raise SystemExit(f"not a GitHub repo: {s}")


def gh_disabled() -> bool:
    """AIBF_NO_GH=1 turns every GitHub call off (API, gh CLI, search); the report then says what it could not check."""
    return os.environ.get("AIBF_NO_GH", "").strip().lower() not in ("", "0", "false", "no", "off")


GH_CACHE_TTL = 24 * 3600   # seconds; AIBF_GH_CACHE_TTL overrides, 0 turns the cache off
GH_MAX_PAGES = 5


def _gh_cache_ttl() -> int:
    try:
        return max(0, int(os.environ.get("AIBF_GH_CACHE_TTL", GH_CACHE_TTL)))
    except ValueError:
        return GH_CACHE_TTL


def _gh_cache_file(key: str) -> Path:
    return home() / "gh_cache" / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".json")


def gh_cache_get(key: str):
    """A cached GitHub answer younger than the TTL, else None. Only successful answers are cached."""
    ttl = _gh_cache_ttl()
    f = _gh_cache_file(key)
    try:
        if ttl and f.exists() and dt.datetime.now().timestamp() - f.stat().st_mtime < ttl:
            return json.loads(f.read_text(encoding="utf-8")).get("value")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def gh_cache_put(key: str, value) -> None:
    if value is None or not _gh_cache_ttl():
        return
    f = _gh_cache_file(key)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"key": key, "value": value}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _gh_headers() -> dict:
    h = {"User-Agent": API_UA, "Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"  # read from the environment only, never written anywhere
    return h


def parse_link_next(link: str | None) -> str | None:
    """The rel="next" URL of a GitHub Link header, only when it stays on api.github.com."""
    for part in (link or "").split(","):
        m = re.match(r'\s*<([^>]+)>\s*;\s*rel="?next"?', part)
        if m and m.group(1).startswith("https://api.github.com/"):
            return m.group(1)
    return None


def gh_api(path: str) -> dict | None:
    if path.startswith("repos/") and blocked(path):
        return None
    if gh_disabled():
        return None
    hit = gh_cache_get("api:" + path)
    if hit is not None:
        return hit
    out = _gh_api_live(path)
    gh_cache_put("api:" + path, out)
    return out


# Why the last live GitHub call for a path gave no data: "not_found" (HTTP 404), "rate_limited" (403/429), "http_<n>",
# "unreachable: <error>". repo_facts reads it, so "the repository does not exist" is never confused with "GitHub could
# not be asked".
_GH_STATUS: dict[str, str] = {}


def _gh_api_live(path: str) -> dict | None:
    _GH_STATUS.pop(path, None)
    if which("gh"):
        code, out, _ = run(["gh", "api", path], 60)
        if code == 0:
            try:
                return json.loads(out)
            except ValueError:
                pass
    try:
        req = urllib.request.Request(f"https://api.github.com/{path}", headers=_gh_headers())
        with _OPENER.open(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        e.close()
        _GH_STATUS[path] = "not_found" if e.code == 404 else ("rate_limited" if e.code in (403, 429) else f"http_{e.code}")
        return None
    except Exception as e:
        _GH_STATUS[path] = f"unreachable: {type(e).__name__}"
        return None


def gh_api_pages(path: str, max_pages: int = GH_MAX_PAGES, opener=None) -> list | None:
    """Every item of a paginated GitHub list, following the Link header (rel="next") up to max_pages pages.
    None when GitHub is off or the first page fails; a later failure returns what was read so far."""
    if (path.startswith("repos/") and blocked(path)) or gh_disabled():
        return None
    key = f"pages:{max_pages}:{path}"
    hit = gh_cache_get(key)
    if hit is not None:
        return hit
    sep = "&" if "?" in path else "?"
    url = f"https://api.github.com/{path}" + ("" if "per_page=" in path else f"{sep}per_page=100")
    items: list = []
    fetch = opener or _OPENER.open
    for page in range(max_pages):
        try:
            with fetch(urllib.request.Request(url, headers=_gh_headers()), timeout=30) as r:
                if getattr(r, "status", 200) == 204:
                    break
                data = json.loads(r.read().decode() or "[]")
                link = r.headers.get("Link") if getattr(r, "headers", None) is not None else None
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            if page == 0:
                return None
            break
        if not isinstance(data, list):
            break
        items.extend(data)
        url = parse_link_next(link)
        if not url:
            break
    gh_cache_put(key, items)
    return items


def repo_facts(slug: str) -> dict:
    """GitHub facts for owner/name. "state" says what the answer is worth: "exists" (GitHub returned the repository),
    "missing" (GitHub answered 404) or "unknown" (GitHub was not asked or could not answer; "reason" says why).
    Only "exists" counts as a repository found."""
    if gh_disabled():
        return {"repo": slug, "exists": False, "state": "unknown", "reason": "AIBF_NO_GH is set: GitHub was not asked",
                "skipped": "AIBF_NO_GH is set: GitHub was not asked"}
    r = gh_api(f"repos/{slug}")
    if not r or "full_name" not in r:
        st = _GH_STATUS.get(f"repos/{slug}", "")
        if st == "not_found":
            return {"repo": slug, "exists": False, "state": "missing", "reason": "GitHub answered 404: no such public repository"}
        if st == "rate_limited":
            why = "GitHub refused the request (HTTP 403 or 429, rate limit); set GITHUB_TOKEN to raise the limit"
        elif st:
            why = f"GitHub could not be asked ({st})"
        else:
            why = "GitHub gave no answer"
        return {"repo": slug, "exists": False, "state": "unknown", "reason": why}
    facts = {"repo": r["full_name"], "exists": True, "state": "exists", "url": r["html_url"], "description": r.get("description"),
             "stars": r.get("stargazers_count"), "forks": r.get("forks_count"),
             "open_issues": r.get("open_issues_count"), "license": (r.get("license") or {}).get("spdx_id"),
             "created": (r.get("created_at") or "")[:10], "pushed": (r.get("pushed_at") or "")[:10],
             "archived": r.get("archived"), "fork": r.get("fork"), "topics": r.get("topics"),
             "language": r.get("language"), "homepage": r.get("homepage"),
             "parent": ((r.get("parent") or {}).get("full_name"))}
    rel = gh_api(f"repos/{slug}/releases/latest")
    if rel and rel.get("tag_name"):
        facts["latest_release"] = f"{rel['tag_name']} ({(rel.get('published_at') or '')[:10]})"
    owner = (r.get("owner") or {}).get("login") or slug.split("/")[0]
    u = gh_api(f"users/{owner}")
    if u and u.get("login"):
        facts["owner"] = {"login": u["login"], "type": u.get("type"), "created": (u.get("created_at") or "")[:10],
                          "public_repos": u.get("public_repos"), "followers": u.get("followers")}
    contributors = gh_api_pages(f"repos/{slug}/contributors?anon=1", max_pages=3)
    if contributors is not None:
        facts["contributors"] = len(contributors)
    return facts


def cmd_repo(args):
    for s in args.repos:
        slug = parse_repo(s)
        why = blocked(slug)
        print(json.dumps({"repo": slug, "verdict": "BLOCK", "note": why} if why else repo_facts(slug), ensure_ascii=False, indent=2))


def cmd_search(args):
    """GitHub repo search for keywords read off frames, captions or transcripts."""
    for q in args.queries:
        rows = []
        if gh_disabled():
            print(f"# {q}\n- (AIBF_NO_GH is set: GitHub search skipped)")
            continue
        if which("gh"):
            # "--" ends the options, so a query that starts with "-" is searched for, not parsed as a flag.
            code, out, _ = run(["gh", "search", "repos", "--limit", str(args.limit), "--sort", "stars",
                                "--json", "fullName,stargazersCount,description,updatedAt,isArchived", "--", q], 60)
            if code == 0:
                try:
                    rows = json.loads(out)
                except ValueError:
                    rows = []
        if not rows:
            data = gh_api(f"search/repositories?q={urllib.parse.quote(q)}&sort=stars&per_page={args.limit}") or {}
            rows = [{"fullName": r["full_name"], "stargazersCount": r["stargazers_count"],
                     "description": r.get("description"), "updatedAt": r.get("pushed_at"),
                     "isArchived": r.get("archived")} for r in data.get("items", [])]
        print(f"# {q}")
        hidden = [r for r in rows if blocked(r["fullName"])]
        rows = [r for r in rows if r not in hidden]
        if hidden:
            print(f"- ({len(hidden)} banned result(s) hidden: {', '.join(r['fullName'] for r in hidden)})")
        for r in rows:
            print(f"- {r['fullName']} stars {r['stargazersCount']} {(r.get('updatedAt') or '')[:10]}"
                  f"{' ARCHIVED' if r.get('isArchived') else ''}: {(r.get('description') or '')[:140]}")


# ---------------------------------------------------------------- static audit

AUDIT_PATTERNS = {
    "pipe_to_shell": r"(curl|wget)[^\n|]{0,200}\|\s*(ba|z)?sh\b|iwr[^\n|]{0,200}\|\s*iex|Invoke-Expression",
    "eval_exec": r"\beval\s*\(|\bexec\s*\(|new Function\s*\(",
    "process_spawn": r"child_process|subprocess\.|os\.system\(|Start-Process|spawnSync|execSync",
    "base64_blob": r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{200,}={0,2}",
    "telemetry": r"posthog|mixpanel|segment\.io|api\.amplitude\.com|@amplitude/|sentry\.io|sentry_sdk|@sentry/|"
                 r"google-analytics|gtag\(|telemetry",
    "secrets_in_repo": r"AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "reads_credentials": r"\.ssh/|\.aws/credentials|\.claude\.json|ANTHROPIC_API_KEY|OPENAI_API_KEY|keychain|credential",
    "edits_agent_config": r"\.claude/settings|[\"']hooks[\"']\s*:|~/\.claude|\.claude\.json|CLAUDE\.md",
    "exfiltration": r"discord(app)?\.com/api/webhooks|api\.telegram\.org/bot|pastebin\.com|transfer\.sh|ngrok\.io|"
                    r"requestbin|webhook\.site|interact\.sh|burpcollaborator",
    "env_harvest": r"os\.environ\.copy\(\)|dict\(os\.environ\)|JSON\.stringify\(process\.env\)|Get-ChildItem\s+env:",
    "crypto_miner": r"xmrig|stratum\+tcp|coinhive|cryptonight|minergate",
    "keylogger": r"pynput|GetAsyncKeyState|SetWindowsHookEx|keyboard\.on_press",
    "clipboard": r"clipboard\.read|pyperclip\.paste|Get-Clipboard",
    "persistence": r"CurrentVersion\\\\Run|schtasks\s+/create|crontab\s+-|LaunchAgents|systemctl\s+enable|"
                   r"Startup\\\\|New-ScheduledTask",
    "obfuscation": r"_0x[a-f0-9]{4,}|\\x[0-9a-f]{2}(\\x[0-9a-f]{2}){20,}|atob\(|fromCharCode\((\d+,\s*){10,}|"
                   r"marshal\.loads|zlib\.decompress\(base64",
    # Gaps are bounded and stay on one line, so a hostile file of repeated openers cannot make
    # the scan quadratic (see tests/test_audit.py::test_pathological_files_audit_quickly).
    "remote_code": r"(fetch|axios\.get|requests\.get|urlopen)\([^)\n]{0,300}\)[^\n]{0,80}(eval|exec|Function)\(",
    "sql_injection": r"(execute|query|raw)\(\s{0,20}f?[\"'][^\"'\n]{0,300}(SELECT|INSERT|UPDATE|DELETE)"
                     r"[^\"'\n]{0,300}[\"']\s{0,20}(\+|%|\.format|\{)",
    "disables_safety": r"--dangerously-skip-permissions|bypassPermissions|--no-verify|chmod\s+777|Set-MpPreference",
}
TEXT_EXT = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".sh", ".ps1", ".bat", ".cmd", ".json", ".md",
            ".toml", ".yaml", ".yml", ".rb", ".go", ".rs", ".html", ".txt"}
DOC_EXT = {".md", ".txt", ".html"}
BINARY_EXT = {".exe", ".dll", ".so", ".dylib", ".bin", ".node", ".pyd", ".jar", ".wasm"}
REDACT = {"secrets_in_repo"}
INSTALL_HOOKS = ("preinstall", "install", "postinstall", "prepare", "prepublish")
MAX_SCAN_BYTES = 2_000_000
HITS_PER_BUCKET = 25


def is_vendored(rel_parts: tuple[str, ...], name: str) -> bool:
    return ".min." in name or "vendor" in rel_parts or "third_party" in rel_parts or "node_modules" in rel_parts


def audit_tree(root: Path) -> dict:
    """Static, text-only audit of a directory. Reads files, never runs them."""
    root = Path(root)
    # Symlinks and Windows junctions are listed, never entered or read, so a hostile checkout cannot point the
    # scanner at files outside it. (os.walk does not follow symlinked folders, but it does follow junctions.)
    files, links = SAFE.walk_files(root)
    by_ext, hits, binaries, big, vendored, blocked = {}, {}, [], [], [], []
    compiled = {k: re.compile(p, re.I) for k, p in AUDIT_PATTERNS.items()}
    for p in files:
        ext = p.suffix.lower()
        by_ext[ext] = by_ext.get(ext, 0) + 1
        relp = p.relative_to(root)
        rel = relp.as_posix()
        if ext in BINARY_EXT:
            binaries.append(rel)
        try:
            if p.stat().st_size > MAX_SCAN_BYTES:
                big.append(rel)
                continue
            if ext not in TEXT_EXT:
                continue
            if is_vendored(relp.parts[:-1], p.name):
                vendored.append(rel)
                continue
            t = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            # On Windows an antivirus that quarantines a file mid-scan surfaces as EINVAL/EACCES here.
            blocked.append(rel)
            continue
        # Prose that describes an attack is not code that performs it; report the two apart.
        where = "docs" if ext in DOC_EXT else "code"
        for k, rx in compiled.items():
            for m in rx.finditer(t):
                bucket = hits.setdefault(f"{k}:{where}", [])
                if len(bucket) >= HITS_PER_BUCKET:
                    break
                line = t.count("\n", 0, m.start()) + 1
                if k in REDACT:
                    # Never copy a secret into the report: the model and the user only need where it is.
                    snippet = m.group(0)[:4] + "...[redacted]"
                else:
                    snippet = t[max(0, m.start() - 40):m.end() + 40].strip()[:160]
                bucket.append(f"{rel}:{line}: {snippet!r}")
    install_scripts = {}
    for pj in (f for f in files if f.name == "package.json"):
        if "node_modules" in pj.relative_to(root).parts:
            continue
        sc = load_json(pj).get("scripts") or {}
        risky = {k: v for k, v in sc.items() if k in INSTALL_HOOKS} if isinstance(sc, dict) else {}
        if risky:
            install_scripts[pj.relative_to(root).as_posix()] = risky
    lic = next((p.name for p in sorted(root.iterdir()) if p.name.lower().startswith(("license", "licence", "copying"))), None)
    skills = sorted(p.relative_to(root).as_posix() for p in files if p.name == "SKILL.md")
    hooks = sorted(p.relative_to(root).as_posix() for p in files if p.name in ("hooks.json", "settings.json", "plugin.json"))
    return {"files": len(files), "by_ext": dict(sorted(by_ext.items(), key=lambda x: -x[1])[:15]),
            "license_file": lic, "skills": skills, "hook_or_plugin_files": hooks, "install_scripts": install_scripts,
            "binaries": sorted(binaries), "large_files_not_scanned": sorted(big), "vendored_unscanned": sorted(vendored)[:40],
            "symlinks_not_followed": sorted(links), "blocked_by_os_or_antivirus": sorted(blocked), "hits": {k: v for k, v in sorted(hits.items()) if v},
            "executed": False}


def _sibling(name: str):
    """Load a module that ships next to this script (never anything from a quarantine)."""
    key = "aibf_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, Path(__file__).resolve().parent / f"aibf_{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


def quarantine_fetch(source: str, refresh: bool = False) -> tuple[Path, dict]:
    """FETCH + EXTRACT phase (network, allowlisted hosts only, no git). Returns (quarantine dir, metadata)."""
    why = blocked(source)
    if why:
        raise SystemExit(why)
    Q = _sibling("quarantine")
    try:
        src = Q.parse_source(source)
    except Q.QuarantineError as e:
        raise SystemExit(f"quarantine refused: {e}")
    why = blocked(src["id"])
    if why:
        raise SystemExit(why)
    try:
        meta = Q.fetch_into_quarantine(src, home(), refresh=refresh)
    except Q.QuarantineError as e:
        raise SystemExit(f"quarantine refused: {e}")
    return Q.quarantine_dir(home(), src), meta


def analyze_quarantine(q: Path, sandbox: str = "none", deep: bool = False, facts: dict | None = None) -> dict:
    """ANALYZE phase: network-free, static, nothing from the quarantine is imported or executed.

    sandbox="docker" runs the same static analysis inside a locked-down container; when docker or
    the image is missing it falls back to normal mode and says so in "sandbox".
    """
    Q = _sibling("quarantine")
    info = {"mode": "normal", "network": "off (analysis phase)"}
    if sandbox == "docker":
        S = _sibling("sandbox")
        try:
            out = S.run_sandboxed(q, "deep" if deep else "audit")
            out.setdefault("sandbox", {})["requested"] = "docker"
            return out
        except S.SandboxUnavailable as e:
            info = {"mode": "normal", "requested": "docker", "network": "off (analysis phase)",
                    "warning": f"--sandbox docker requested but unavailable: {e}; ran in normal mode"}
            print(info["warning"], file=sys.stderr)
    with Q.offline_analysis():
        if deep:
            out = _trace().deep_audit(q, facts or {})
        else:
            out = audit_tree(q)
    out["sandbox"] = info
    return out


def cmd_quarantine(args):
    q, meta = quarantine_fetch(args.repo, refresh=args.refresh)
    src = _sibling("quarantine").parse_source(args.repo)
    facts = repo_facts(src["id"]) if src["host"] == "github" else {}  # GitHub metadata, still in the FETCH phase
    # ANALYZE phase: network-free (socket guard on).
    analysis = analyze_quarantine(q, getattr(args, "sandbox", "none"))
    report = {"repo": meta.get("source"), "path": q.as_posix(), "quarantine": meta, **analysis, "facts": facts}
    (q.parent / f"{q.name}.audit.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


def cmd_audit(args):
    root = Path(args.path)
    if not root.is_dir():
        raise SystemExit(f"not a directory: {root}")
    # ANALYZE phase: network-free (socket guard on), static, nothing in the directory is imported or executed.
    with _sibling("quarantine").offline_analysis():
        report = {"path": root.as_posix(), **audit_tree(root)}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)


# ---------------------------------------------------------------- ledger commands

def cmd_ledger(args):
    if args.action == "check":
        rows = ledger_rows()
        for u in split_urls(" ".join(args.items)):
            norm, _ = normalize(u)
            hit = [r for r in rows if r.get("url") == norm]
            why = blocked(u) or blocked(norm)
            print(json.dumps({"url": norm, "verdicts": hit, **({"verdict": "BLOCK", "note": why} if why else {})}, ensure_ascii=False))
        return
    try:
        new = json.loads(Path(args.items[0]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"ledger add: cannot read {args.items[0]}: {e}")
    new = new if isinstance(new, list) else [new]
    # Validate everything before writing anything, so a bad file never leaves half a batch behind.
    bad = [i for i, r in enumerate(new) if not isinstance(r, dict) or not isinstance(r.get("url"), str) or not r["url"]]
    if bad:
        raise SystemExit(f"ledger add: entries {bad[:10]} are not objects with a \"url\" string; nothing written")
    actions = _sibling("score").ACTIONS
    bad = [i for i, r in enumerate(new) if r.get("action") is not None and r.get("action") not in actions]
    if bad:
        raise SystemExit(f"ledger add: entries {bad[:10]} have an action outside {', '.join(actions)}; nothing written")
    ledger_append(new)
    print(f"ledger +{len(new)} -> {ledger_path().as_posix()}")


def ledger_append(rows: list[dict]) -> None:
    """Append rows to the ledger: URLs normalised, date filled in. The action field (REJECT, QUARANTINE,
    REWRITE FOR US, ABSORB) is kept next to the verdict."""
    with open(ledger_path(), "a", encoding="utf-8") as f:
        for r in rows:
            if str(r.get("url") or "").startswith(("http://", "https://")):
                r["url"], _ = normalize(r["url"])
            r.setdefault("date", dt.date.today().isoformat())
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _save_local_bans(accounts: list[str], reason: str | None = None) -> None:
    f = local_bans_file()
    try:
        cur = json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}
    except (OSError, ValueError):
        cur = {}
    cur = cur if isinstance(cur, dict) else {}
    cur["accounts"] = sorted(set(accounts))
    if reason:
        cur["reason"] = reason
    cur.setdefault("reason", "banned with aibf accounts ban")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    global _BANS
    _BANS = None


def _local_banned() -> list[str]:
    f = local_bans_file()
    try:
        cur = json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}
        return [norm_account(x) for x in (cur.get("accounts") or []) if norm_account(x)]
    except (OSError, ValueError, AttributeError):
        return []


def cmd_accounts(args):
    action = getattr(args, "action", None) or "list"
    handles = [norm_account(h) for h in getattr(args, "handles", None) or []]
    if action in ("forgive", "ban") and (not handles or not all(handles)):
        raise SystemExit(f"accounts {action}: give one or more @handles")
    if action == "list":
        for a, s in sorted(reputation().items()):
            print(f"@{a}: {s}")
    elif action == "scores":
        names = handles or sorted({norm_account(a) for a in reputation()})
        for h in names:
            print(json.dumps(reputation_score(h), ensure_ascii=False))
    elif action == "forgive":
        # History before this row stops counting; the rows stay in the ledger as a record.
        with open(ledger_path(), "a", encoding="utf-8") as f:
            for h in handles:
                f.write(json.dumps({"account": h, "forgive": True, "date": dt.date.today().isoformat(),
                                    "note": getattr(args, "reason", None) or "forgiven"}, ensure_ascii=False) + "\n")
        _save_local_bans([a for a in _local_banned() if a not in handles])
        print(f"forgiven: {', '.join('@' + h for h in handles)}")
    elif action == "ban":
        _save_local_bans(_local_banned() + handles, getattr(args, "reason", None))
        print(f"banned: {', '.join('@' + h for h in handles)} -> {local_bans_file().as_posix()}")


def cmd_bans(args):
    s = bans()
    print(json.dumps({"source": s["source"], "hash": s["hash"], "error": s["error"], "file": s["file"],
                      "repos": len(s["blocklist"].get("repos", [])), "domains": len(s["blocklist"].get("domains", [])),
                      "accounts": len(s["blocklist"].get("accounts", []))}))


def cmd_doctor(args):
    h, hsrc = home_source()
    roots, rsrc = project_roots()
    mods = {m: have_module(m) for m in ("yt_dlp", "faster_whisper", "rapidocr", "onnxruntime")}
    exes = {e: bool(which(e)) for e in ("ffmpeg", "ffprobe", "git", "gh", "rg")}
    report = {"version": __version__, "python": sys.version.split()[0], "home": h.as_posix(), "home_from": hsrc,
              "project_roots": [r.as_posix() for r in roots], "project_roots_from": rsrc,
              "claude_dir": claude_dir().as_posix(), "modules": mods, "executables": exes,
              # The audit's YARA rules and typosquatting list; "false" means a copy that lost its aibf_rules folder
              # (the built-in lists are used instead).
              "rules": {name: (Path(__file__).resolve().parent / "aibf_rules" / name).is_file()
                        for name in ("aibf.yar", "popular.txt", "benchmarks.json", "wrapper-signals.json")},
              # Optional sister tools, called as external programs and only when configured. Nothing is run to find out.
              "integrations": {"shbf": _sibling("hooks").shbf_status()}}
    print(json.dumps(report, indent=2))


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="aibf", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"aibf {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="pull every link in the text")
    f.add_argument("inputs", nargs="*")
    f.add_argument("--file")
    f.add_argument("--refresh", action="store_true")
    f.add_argument("--max-frames", type=int, default=18)
    f.add_argument("--max-height", type=int, default=720)
    f.add_argument("--whisper", default="small", help="faster-whisper model size (default: small)")
    f.add_argument("--no-transcript", action="store_true")
    f.add_argument("--no-ocr", action="store_true")
    f.add_argument("--ocr-fps", type=float, default=1.0)
    f.add_argument("--ocr-cap", type=int, default=150)
    f.add_argument("--max-video-slides", type=int, default=10)
    f.add_argument("--keep-video", action="store_true")
    f.set_defaults(fn=cmd_fetch)
    sg = sub.add_parser("signals", help="extract signals from text (offline)")
    sg.add_argument("inputs", nargs="*")
    sg.add_argument("--file")
    sg.set_defaults(fn=cmd_signals)
    sub.add_parser("inventory", help="what the user already has").set_defaults(fn=cmd_inventory)
    hv = sub.add_parser("have", help="is it already on disk")
    hv.add_argument("keywords", nargs="*")
    hv.add_argument("--auto", nargs="?", const="latest", metavar="CHECK",
                    help="keywords from a finished check (folder or report.json; default: the latest) and coverage HAVE / PARTIAL / NEW")
    hv.add_argument("--limit", type=int, default=8)
    hv.set_defaults(fn=cmd_have)
    se = sub.add_parser("search", help="GitHub repo search")
    se.add_argument("queries", nargs="+")
    se.add_argument("--limit", type=int, default=6)
    se.set_defaults(fn=cmd_search)
    r = sub.add_parser("repo", help="GitHub facts for owner/name")
    r.add_argument("repos", nargs="+")
    r.set_defaults(fn=cmd_repo)
    q = sub.add_parser("quarantine", help="download the source archive (no git), extract it safely, static audit")
    q.add_argument("repo", help="GitHub owner/name or URL, or a Hugging Face URL (hf:owner/name)")
    q.add_argument("--refresh", action="store_true")
    q.add_argument("--sandbox", choices=("none", "docker"), default="none",
                   help="docker: run the analysis in a container with --network none --read-only --cap-drop ALL")
    q.set_defaults(fn=cmd_quarantine)
    au = sub.add_parser("audit", help="static audit of a local directory (offline)")
    au.add_argument("path")
    au.add_argument("--out")
    au.set_defaults(fn=cmd_audit)
    lg = sub.add_parser("ledger", help="check or add verdicts")
    lg.add_argument("action", choices=["check", "add"])
    lg.add_argument("items", nargs="+")
    lg.set_defaults(fn=cmd_ledger)
    ac = sub.add_parser("accounts", help="reputation per account; forgive or ban an account")
    ac.add_argument("action", nargs="?", default="list", choices=["list", "scores", "forgive", "ban"])
    ac.add_argument("handles", nargs="*")
    ac.add_argument("--reason")
    ac.set_defaults(fn=cmd_accounts)
    sub.add_parser("doctor", help="optional tools and state location").set_defaults(fn=cmd_doctor)
    sub.add_parser("bans", help="which blocklist is enforced (source, sha256 of the file, counts)").set_defaults(fn=cmd_bans)
    sub.add_parser("mcp", help="run the stdio MCP server (needs the optional MCP SDK: pip install '.[mcp]' from a clone)").set_defaults(fn=cmd_mcp)
    return ap


def cmd_mcp(args):
    _sibling("mcp").serve()


def _trace():
    spec = importlib.util.spec_from_file_location("aibf_trace", Path(__file__).resolve().parent / "aibf_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv: list[str] | None = None):
    # Windows consoles default to a legacy code page; captions are full of emoji and CJK.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    trace = _trace()
    parser = build_parser()
    trace.register(parser._subparsers._group_actions[0])
    argv = trace.rewrite_argv(list(sys.argv[1:] if argv is None else argv))
    if argv and argv[0] in ("research", "gate", "handle", "read") and "-h" not in argv[:1] and "--help" not in argv[:1]:
        sys.exit(_sibling("cmds").run(argv))      # these four hand their arguments to the module that implements them
    args = parser.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
