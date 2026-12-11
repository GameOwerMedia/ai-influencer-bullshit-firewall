"""Trace: one link in, evidence and a BULLSHIT LEVEL out.

Sub-commands added to aibf.py (and the bare form "aibf <url>"):
  check <url | video | image | text...>   the whole pipeline
  clip <url | video file>                 download a public clip (yt-dlp) or take a local file
  frames <video>                          scene-change keyframes, dedupe, OCR
  match <clues.json | text>               GitHub, Hugging Face and optional web search, ranked

Read-only. No login, no cookies, no session reuse, no third-party CAPTCHA-solving service, no paywall or account
bypass. A site that blocks or wants a login gives BLOCKED_BY_SITE and the pipeline asks for pasted text or a
screenshot. The one opt-in exception is --stealth (or AIBF_STEALTH=1): Scrapling's StealthyFetcher, which includes its
own Cloudflare/Turnstile handling, tried first. It is off by default and never used by "auto" without that flag.
Nothing from a matched repository is executed.
"""
from __future__ import annotations

import ast
import base64
import configparser
import datetime as dt
import difflib
import hashlib
import html
import http.client
import importlib.util
import ipaddress
import json
import os
import posixpath
import re
import shutil
import socket
import struct
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKENDS = ("command", "lightpanda", "scrapling", "http")
VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
MAX_PAGE_BYTES = 5_000_000


def _engine():
    if "aibf" in sys.modules:
        return sys.modules["aibf"]
    spec = importlib.util.spec_from_file_location("aibf", HERE / "aibf.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf"] = mod
    spec.loader.exec_module(mod)
    return mod


E = _engine()


def _which(name: str) -> str | None:
    return E.which(name)  # PATH only, never the current directory


def _stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", s)[:60].strip("-") or "item"


# ============================================================== fetch backends

BLOCK_PATTERNS = [
    (r"captcha|verify (that )?you are (a )?human|are you a robot|unusual traffic|checking your browser|cf-chl|turnstile|access denied|attention required", "captcha or bot check"),
    (r"log ?in to continue|sign in to continue|log in to see|you must be logged in|please log in|create an account to|join linkedin|sign up to see", "login required"),
    (r"subscribe to (read|continue)|this content is for subscribers|paywall|become a member to read", "paywall"),
    (r"video (is )?unavailable|this post is unavailable|page not found|content isn.t available|account is private|this account is private", "unavailable"),
]


def classify_block(text: str, status: int | None = None) -> str | None:
    """Reason string when the page is a wall (captcha, login, paywall) or an HTTP refusal, else None."""
    if status in (401, 402, 403, 407, 429, 451):
        return f"HTTP {status}"
    low = (text or "")[:20000].lower()
    if len(low.strip()) < 40 and status and status >= 400:
        return f"HTTP {status}"
    for pat, why in BLOCK_PATTERNS:
        if re.search(pat, low):
            # A long article that merely mentions "captcha" is not a wall.
            if len(low) > 6000 and why != "captcha or bot check":
                continue
            if why == "captcha or bot check" and len(low) > 6000:
                continue
            return why
    return None


def html_to_text(raw: str) -> tuple[str, dict]:
    """Visible text plus the metadata a social post puts in <meta> (og:, twitter:, description)."""
    meta = {}
    for m in re.finditer(r"<meta\s+[^>]*>", raw, re.I):
        tag = m.group(0)
        key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        val = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, re.I)
        if key and val and key.group(1).lower() in ("og:title", "og:description", "description", "twitter:title", "twitter:description", "og:video", "og:image"):
            meta.setdefault(key.group(1).lower(), html.unescape(val.group(1)))
    body = re.sub(r"(?is)<(script|style|noscript|svg|template)[^>]*>.*?</\1>", " ", raw)
    body = re.sub(r"(?s)<!--.*?-->", " ", body)
    body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", body)
    body = re.sub(r"<[^>]+>", " ", body)
    body = html.unescape(body)
    body = re.sub(r"[ \t\r\f\v]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body).strip()
    return body, meta


PAGE_TEXT_CMD = "AIBF_PAGE_TEXT_CMD"
PAGE_SHOT_CMD = "AIBF_PAGE_SHOT_CMD"
# Extensions Windows CreateProcess hands to a shell (cmd.exe, PowerShell, WSH) where URL characters like & or %VAR%
# are parsed as shell syntax instead of literal arguments.
_SHELL_EXT = {".bat", ".cmd", ".btm", ".ps1", ".vbs", ".vbe", ".wsf", ".wsh", ".hta", ".msc"}
_WIN_IMAGE_EXT = {".exe", ".com"}
_EXTERNAL_ENV_ALLOW = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "DISPLAY", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR",
})


def _external_env(proxy_url: str | None = None) -> dict[str, str]:
    """Minimal environment for user-configured external fetchers: omits API keys, tokens and other secrets."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _EXTERNAL_ENV_ALLOW}
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    if proxy_url:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[k] = proxy_url
    return env


def _external_argv(var: str) -> list[str] | None:
    """The program named by an environment variable, or None. The value is one absolute path to a program or script, or
    the name of a program on PATH; a path relative to the current directory is refused. A .py script runs with this
    Python (-I), a .mjs or .js script with node. Shell-dispatched extensions (.bat/.cmd/...) are refused."""
    raw = (os.environ.get(var) or "").strip().strip('"')
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        path = str(p) if p.is_file() else None
    elif os.path.dirname(raw) or (os.altsep and os.altsep in raw):
        path = None  # relative to the current directory: refused
    else:
        path = _which(raw)  # a program name, looked up on PATH only
    if path is None:
        return None
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        return [sys.executable, "-I", path]
    if suffix in (".mjs", ".js"):
        node = _which("node")
        if not node or Path(node).suffix.lower() in _SHELL_EXT or (os.name == "nt" and Path(node).suffix.lower() not in _WIN_IMAGE_EXT):
            return None
        return [node, path]
    if suffix in _SHELL_EXT or (os.name == "nt" and suffix not in _WIN_IMAGE_EXT):
        return None
    return [path]


def stealth_enabled(flag: bool = False) -> bool:
    """Stealth fetching is opt-in: only the --stealth flag or AIBF_STEALTH=1 turns it on."""
    return bool(flag) or os.environ.get("AIBF_STEALTH", "").strip() == "1"


STEALTH_HINT = ("Some blocks are bot checks rather than a login. --stealth (or AIBF_STEALTH=1) tries Scrapling's StealthyFetcher "
                "first; it is opt-in, at your own responsibility, and may violate the platform's terms (see README, 'Stealth mode').")


def backend_available(name: str) -> bool:
    if name == "stealth":
        return E.have_module("scrapling")
    if name == "command":
        return _external_argv(PAGE_TEXT_CMD) is not None
    if name == "lightpanda":
        return bool(_which("lightpanda") or os.environ.get("LIGHTPANDA_CDP"))
    if name == "scrapling":
        return E.have_module("scrapling")
    return True


def _run(cmd, timeout=90):
    return E.run(cmd, timeout=timeout)


_DEFAULT_RUN = _run


def _run_external(cmd, timeout=120, proxy_url: str | None = None):
    if _run is _DEFAULT_RUN:
        return E.run(cmd, timeout=timeout, env=_external_env(proxy_url))
    return _run(cmd, timeout)


def fetch_command(url: str) -> dict:
    """Page text from an external command the user names in AIBF_PAGE_TEXT_CMD. It is called with the URL as its only
    argument and prints the page text (or JSON with a "text" or "content" key) on stdout."""
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": "command", "error": f"refused: {why}"}
    argv = _external_argv(PAGE_TEXT_CMD)
    if argv is None:
        return {"ok": False, "backend": "command", "error": f"no page-text command (set {PAGE_TEXT_CMD} to an absolute path or a program on PATH)"}
    with E.SAFE.GuardedProxy() as guard:
        code, out, err = _run_external([*argv, url], 120, proxy_url=guard.url)
        refused = list(guard.refused)
    text = out.strip()
    if refused and (code != 0 or not text):
        return {"ok": False, "backend": "command", "error": "refused by host guard: " + "; ".join(refused[:3])}
    if code != 0 or not text:
        return {"ok": False, "backend": "command", "error": (err or "no text").strip()[-300:]}
    if text.startswith("{"):
        try:
            j = json.loads(text)
        except ValueError:
            j = None
        if isinstance(j, dict):
            picked = j.get("text") if j.get("text") not in (None, "") else j.get("content")
            if picked not in (None, ""):
                if not isinstance(picked, str):
                    return {"ok": False, "backend": "command", "error": "command JSON text/content is not a string"}
                text = picked
    return {"ok": True, "backend": "command", "text": text, "meta": {}}


# --- minimal CDP client (stdlib only) for a Lightpanda server the user started with "lightpanda serve" ---

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"redirect refused (HTTP {code})")


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip("[]").lower().rstrip(".")
    if not h:
        return False
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return h == "localhost"


def _resolve_loopback(host: str, port: int) -> list[tuple]:
    h = host.strip("[]")
    infos = socket.getaddrinfo(h, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"{host}: no address")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            raise E.SAFE.RefusedAddress(f"{host} resolves to a non-loopback address")
        if not ip.is_loopback:
            raise E.SAFE.RefusedAddress(f"{host} resolves to a non-loopback address ({ip})")
    return infos


def _connect_infos(infos: list[tuple], timeout: float) -> socket.socket:
    last: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            last = e
            sock.close()
    raise last or OSError("could not connect")


def _loopback_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None) -> socket.socket:
    host, port = address
    return _connect_infos(_resolve_loopback(host, port), timeout)


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _loopback_create_connection


class _LoopbackHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _loopback_create_connection


class _LoopbackHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_LoopbackHTTPConnection, req)


class _LoopbackHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_LoopbackHTTPSConnection, req, context=self._context)


class _WS:
    def __init__(self, url: str, timeout: float = 30, allow_loopback_port: int | None = None):
        if not isinstance(url, str) or any(ord(c) < 33 or ord(c) == 127 for c in url):
            raise E.SAFE.RefusedAddress("invalid websocket URL")
        u = urllib.parse.urlsplit(url)
        if u.scheme.lower() != "ws" or not u.hostname or u.username is not None or u.password is not None:
            raise E.SAFE.RefusedAddress("websocket URL must be ws:// with a host and no credentials")
        port = u.port or 80
        if allow_loopback_port is not None:
            if port != allow_loopback_port or not _is_loopback_host(u.hostname):
                raise E.SAFE.RefusedAddress(f"websocket target {u.hostname}:{port} does not match CDP server")
            self.sock = _connect_infos(_resolve_loopback(u.hostname, port), timeout)
        else:
            self.sock = E.SAFE.guarded_create_connection((u.hostname, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host_hdr = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
        req = (f"GET {path} HTTP/1.1\r\nHost: {host_hdr}:{port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("websocket handshake failed")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise OSError("websocket upgrade refused")
        self.rest = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        while len(self.rest) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("websocket closed")
            self.rest += chunk
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def send(self, text: str):
        data = text.encode()
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x81])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        parts = []
        while True:
            b1, b2 = self._read(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if b2 & 0x80:
                mask = self._read(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(n)))
            else:
                payload = self._read(n)
            op = b1 & 0x0F
            if op == 8:
                raise OSError("websocket closed by peer")
            if op in (9, 10):
                continue
            parts.append(payload)
            if b1 & 0x80:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def fetch_lightpanda(url: str) -> dict:
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": "lightpanda", "error": f"refused: {why}"}
    cdp = (os.environ.get("LIGHTPANDA_CDP") or "").strip()
    if cdp:
        ws = None
        try:
            cu = urllib.parse.urlsplit(cdp)
            if (cu.scheme.lower() not in ("http", "https") or not cu.hostname
                    or cu.username is not None or cu.password is not None
                    or any(ord(c) < 33 or ord(c) == 127 for c in cdp)):
                return {"ok": False, "backend": "lightpanda", "error": "cdp: invalid LIGHTPANDA_CDP URL"}
            cdp_port = cu.port or (443 if cu.scheme.lower() == "https" else 80)
            is_local = _is_loopback_host(cu.hostname)
            if is_local:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LoopbackHTTPHandler(),
                                                     _LoopbackHTTPSHandler(), _NoRedirect())
            else:
                why_cdp = E.SAFE.url_problem(cdp)
                if why_cdp:
                    return {"ok": False, "backend": "lightpanda", "error": f"cdp refused: {why_cdp}"}
                opener = E.SAFE.guarded_opener(_NoRedirect())
            with opener.open(cdp.rstrip("/") + "/json/version", timeout=10) as r:
                ws_url = json.loads(r.read(65536).decode("utf-8", "replace")).get("webSocketDebuggerUrl")
            if not isinstance(ws_url, str):
                return {"ok": False, "backend": "lightpanda", "error": "cdp: missing webSocketDebuggerUrl"}
            if is_local:
                ws = _WS(ws_url, allow_loopback_port=cdp_port)
            else:
                wu = urllib.parse.urlsplit(ws_url)
                if (wu.hostname or "").lower() != cu.hostname.lower() or (wu.port or 80) != cdp_port:
                    return {"ok": False, "backend": "lightpanda", "error": "cdp: webSocketDebuggerUrl host/port mismatch"}
                ws = _WS(ws_url)
            seq = [0]

            def call(method, params=None, session=None):
                seq[0] += 1
                msg = {"id": seq[0], "method": method, "params": params or {}}
                if session:
                    msg["sessionId"] = session
                ws.send(json.dumps(msg))
                while True:
                    got = json.loads(ws.recv())
                    if got.get("id") == seq[0]:
                        return got

            t = call("Target.createTarget", {"url": "about:blank"})
            target = t["result"]["targetId"]
            s = call("Target.attachToTarget", {"targetId": target, "flatten": True})
            sid = s["result"]["sessionId"]
            call("Page.enable", session=sid)
            call("Page.navigate", {"url": url}, session=sid)
            import time
            deadline = time.time() + 20
            while time.time() < deadline:
                st = call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True}, session=sid)
                if ((st.get("result") or {}).get("result") or {}).get("value") == "complete":
                    break
                time.sleep(0.5)
            loc_res = call("Runtime.evaluate", {"expression": "window.location.href", "returnByValue": True}, session=sid)
            final_url = (((loc_res.get("result") or {}).get("result") or {}).get("value")) or ""
            if isinstance(final_url, str) and final_url and final_url != "about:blank":
                why_final = E.fetch_refusal(final_url)
                if why_final:
                    return {"ok": False, "backend": "lightpanda", "error": f"cdp redirect refused: {why_final}"}
            res = call("Runtime.evaluate", {"expression": "document.documentElement.outerHTML", "returnByValue": True}, session=sid)
            raw = (((res.get("result") or {}).get("result") or {}).get("value")) or ""
            text, meta = html_to_text(raw)
            return {"ok": bool(text or meta), "backend": "lightpanda", "text": text, "meta": meta, "via": "cdp"}
        except Exception as e:
            return {"ok": False, "backend": "lightpanda", "error": f"cdp: {type(e).__name__}: {e}"[:300]}
        finally:
            if ws:
                ws.close()
    exe = _which("lightpanda")
    if not exe:
        return {"ok": False, "backend": "lightpanda", "error": "lightpanda not installed"}
    with E.SAFE.GuardedProxy() as guard:
        code, out, err = _run([exe, "fetch", "--http_proxy", guard.url, "--dump", "markdown", url], 90)
        refused = list(guard.refused)
    if refused and (code != 0 or not out.strip()):
        return {"ok": False, "backend": "lightpanda", "error": "refused by host guard: " + "; ".join(refused[:3])}
    if code != 0 or not out.strip():
        return {"ok": False, "backend": "lightpanda", "error": (err or "no output").strip()[-300:]}
    return {"ok": True, "backend": "lightpanda", "text": out.strip(), "meta": {}, "via": "cli"}


def fetch_scrapling(url: str) -> dict:
    """Plain Fetcher only, with its stealth headers switched off. The stealth variant is a separate opt-in backend."""
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": "scrapling", "error": f"refused: {why}"}
    try:
        from scrapling.fetchers import Fetcher
    except Exception as e:
        return {"ok": False, "backend": "scrapling", "error": f"scrapling not installed ({type(e).__name__})"}
    refused: list[str] = []
    try:
        with E.SAFE.GuardedProxy() as guard:
            refused = guard.refused
            cur, page = url, None
            for hop in range(6):
                why = E.fetch_refusal(cur)
                if why:
                    return {"ok": False, "backend": "scrapling", "error": f"refused: {why}"}
                try:
                    page = Fetcher.get(cur, stealthy_headers=False, timeout=30, follow_redirects=False, proxy=guard.url)
                except TypeError:
                    return {"ok": False, "backend": "scrapling", "error": "scrapling too old for guarded proxy and redirects"}
                if guard.refused:
                    return {"ok": False, "backend": "scrapling", "error": "refused by host guard: " + "; ".join(guard.refused[:3])}
                status = getattr(page, "status", None)
                hdrs = getattr(page, "headers", None) or {}
                loc = (hdrs.get("location") or hdrs.get("Location")) if hasattr(hdrs, "get") else None
                if status in (301, 302, 303, 307, 308) and loc:
                    if hop == 5:
                        return {"ok": False, "backend": "scrapling", "error": "too many redirects"}
                    cur = urllib.parse.urljoin(cur, str(loc))
                    continue
                break
        raw = getattr(page, "html_content", None) or str(getattr(page, "body", "") or "")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        status = getattr(page, "status", None)
        text, meta = html_to_text(raw)
        return {"ok": bool(text or meta), "backend": "scrapling", "text": text, "meta": meta, "status": status}
    except Exception as e:
        if refused:
            return {"ok": False, "backend": "scrapling", "error": "refused by host guard: " + "; ".join(refused[:3])}
        return {"ok": False, "backend": "scrapling", "error": f"{type(e).__name__}: {e}"[:300]}


def fetch_scrapling_stealth(url: str) -> dict:
    """OPT-IN. Scrapling's StealthyFetcher with its built-in Cloudflare/Turnstile solving. Only reached when stealth is
    enabled (--stealth or AIBF_STEALTH=1). No cookies, no stored session, no login, no third-party solving service."""
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": "stealth", "error": f"refused: {why}"}
    try:
        from scrapling.fetchers import StealthyFetcher
    except Exception as e:
        return {"ok": False, "backend": "stealth", "error": f"scrapling not installed ({type(e).__name__}); pip install scrapling[fetchers] then scrapling install"}
    refused: list[str] = []
    try:
        with E.SAFE.GuardedProxy() as guard:
            refused = guard.refused
            try:
                page = StealthyFetcher.fetch(url, headless=True, solve_cloudflare=True, network_idle=True, proxy=guard.url)
            except TypeError:
                try:
                    page = StealthyFetcher.fetch(url, headless=True, proxy=guard.url)
                except TypeError:
                    return {"ok": False, "backend": "stealth", "error": "scrapling too old for guarded proxy"}
        raw = getattr(page, "html_content", None) or str(getattr(page, "body", "") or "")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        status = getattr(page, "status", None)
        text, meta = html_to_text(raw)
        if refused and (not (text or meta) or status == 403):
            return {"ok": False, "backend": "stealth", "error": "refused by host guard: " + "; ".join(refused[:3])}
        return {"ok": bool(text or meta), "backend": "stealth", "text": text, "meta": meta, "status": status}
    except Exception as e:
        if refused:
            return {"ok": False, "backend": "stealth", "error": "refused by host guard: " + "; ".join(refused[:3])}
        return {"ok": False, "backend": "stealth", "error": f"{type(e).__name__}: {e}"[:300]}


def fetch_http(url: str) -> dict:
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        return {"ok": False, "backend": "http", "error": "only http(s)"}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": E.BROWSER_UA, "Accept": "text/html,application/xhtml+xml"})
        with E._OPENER.open(req, timeout=30) as r:
            raw = r.read(MAX_PAGE_BYTES).decode(r.headers.get_content_charset() or "utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        e.close()
        return {"ok": False, "backend": "http", "status": e.code, "error": f"HTTP {e.code}",
                "blocked": classify_block("", e.code) or f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "backend": "http", "error": f"{type(e).__name__}: {e}"[:300]}
    text, meta = html_to_text(raw)
    return {"ok": True, "backend": "http", "text": text, "meta": meta, "status": status}


FETCHERS = {"command": fetch_command, "lightpanda": fetch_lightpanda, "scrapling": fetch_scrapling, "http": fetch_http,
            "stealth": fetch_scrapling_stealth}


def fetch_page(url: str, browser: str = "auto", stealth: bool = False) -> dict:
    """Try the backends in order; stop at the first that returns usable text. Login and paywall walls are reported,
    never bypassed. With stealth enabled (opt-in), Scrapling's StealthyFetcher goes first, then the rest in order."""
    use_stealth = stealth_enabled(stealth)
    # Every backend except plain HTTP resolves the host itself, so the address is checked here first; plain HTTP
    # is guarded again at connect time and on every redirect (aibf_safety.guarded_opener).
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "tried": [{"backend": "guard", "result": f"refused: {why}"}], "blocked": None,
                "refused": why, "stealth": use_stealth}
    order = list(BACKENDS) if browser == "auto" else [browser]
    if use_stealth:
        order = ["stealth"] + order
    tried = []
    blocked_reason = None
    for name in order:
        if (browser == "auto" or name == "stealth") and not backend_available(name):
            tried.append({"backend": name, "result": "not installed"})
            continue
        r = FETCHERS[name](url)
        if r.get("ok"):
            joined = "\n".join([*(r.get("meta") or {}).values(), r.get("text") or ""])
            wall = r.get("blocked") or classify_block(joined, r.get("status"))
            if wall:
                tried.append({"backend": name, "result": f"blocked: {wall}"})
                blocked_reason = wall
                continue
            if len((r.get("text") or "") + "".join((r.get("meta") or {}).values())) < 20:
                tried.append({"backend": name, "result": "empty"})
                continue
            tried.append({"backend": name, "result": "ok"})
            r["tried"] = tried
            return r
        tried.append({"backend": name, "result": r.get("blocked") or r.get("error") or "failed"})
        if r.get("blocked"):
            blocked_reason = r["blocked"]
    out = {"ok": False, "tried": tried, "blocked": blocked_reason, "stealth": use_stealth}
    if blocked_reason and not use_stealth:
        out["hint"] = STEALTH_HINT
    return out


# ============================================================== clip

SITE_BLOCK_WORDS = re.compile(r"login|log in|sign in|cookies|captcha|not a bot|private|rate.?limit|http error 4\d\d|requested content is not available|members-only|confirm your age", re.I)


def clip(source: str, out_dir: Path, caption: str | None = None) -> dict:
    """Download a public clip with yt-dlp, or take a local video file. Never uses cookies or a login."""
    out_dir = E.abs_path(out_dir)  # children run in another directory, so every path they get is absolute
    out_dir.mkdir(parents=True, exist_ok=True)
    src = Path(source)
    if src.is_file():
        src = E.abs_path(src)
        if src.suffix.lower() not in VIDEO_EXT:
            return {"status": "NOT_A_VIDEO", "source": source}
        dst = out_dir / ("clip" + src.suffix.lower())
        if src.resolve() != dst.resolve():
            shutil.copyfile(src, dst)
        return {"status": "LOCAL", "video": dst.as_posix(), "duration_s": round(E.ffprobe_duration(dst), 1)}
    why = E.blocked(source)
    if why:
        return {"status": "BLOCK", "note": why}
    why = E.fetch_refusal(source)
    if why:
        return {"status": "REFUSED", "note": why}
    if not E.have_module("yt_dlp"):
        return {"status": "NO_YTDLP", "hint": "pip install yt-dlp", "caption_fallback": caption}
    out = out_dir / "clip.%(ext)s"
    with E.SAFE.GuardedProxy() as guard:
        code, so, err = _run(E.ytdlp_cmd("--proxy", guard.url,
                                         "-f", "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b", "--merge-output-format", "mp4",
                                         "--max-filesize", E.MAX_VIDEO_SIZE, "--no-playlist",
                                         "--write-subs", "--write-auto-subs", "--sub-langs", "en.*,en", "--sub-format", "vtt/srt/best",
                                         "--write-info-json", "-o", str(out), url=source), 900)
        refused = list(guard.refused)
    vids = sorted(p for p in out_dir.glob("clip.*") if p.suffix.lower() in VIDEO_EXT)
    if refused and (code != 0 or not vids):
        return {"status": "REFUSED", "refused_by_guard": refused[:5],
                "note": "a connection yt-dlp tried to make was refused by the host guard: " + "; ".join(refused[:3]),
                "caption_fallback": caption}
    info = {}
    ij = out_dir / "clip.info.json"
    if ij.exists():
        try:
            info = json.loads(ij.read_text(encoding="utf-8"))
        except ValueError:
            info = {}
    subs = sorted(str(p.name) for p in out_dir.glob("clip*.vtt")) + sorted(str(p.name) for p in out_dir.glob("clip*.srt"))
    if vids:
        return {"status": "DOWNLOADED", "video": vids[0].as_posix(), "duration_s": round(E.ffprobe_duration(vids[0]), 1),
                "title": info.get("title"), "description": info.get("description"), "uploader": info.get("uploader"),
                "subtitles": subs}
    msg = (err or so).strip()[-400:]
    if SITE_BLOCK_WORDS.search(msg) or code != 0:
        return {"status": "BLOCKED_BY_SITE", "detail": msg, "caption_fallback": caption,
                "ask_user": "The site did not give the clip without a login or check. Paste the post text or attach a screenshot."}
    return {"status": "NO_VIDEO", "detail": msg, "caption_fallback": caption}


def subtitles_text(d: Path) -> str:
    lines = []
    for p in sorted(d.glob("clip*.vtt")) + sorted(d.glob("clip*.srt")):
        for l in p.read_text(encoding="utf-8", errors="replace").splitlines():
            l = l.strip()
            if not l or "-->" in l or l.isdigit() or l.startswith(("WEBVTT", "Kind:", "Language:")):
                continue
            l = re.sub(r"<[^>]+>", "", l)
            if not lines or lines[-1] != l:
                lines.append(l)
    return "\n".join(lines)


# ============================================================== frames + OCR

def _scene_times(video: Path, threshold: float = 0.30) -> list[float]:
    code, _, err = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-an",
                         "-vf", f"select='gt(scene,{threshold})',showinfo", "-f", "null", "-"], 600)
    return [float(x) for x in re.findall(r"pts_time:\s*([0-9.]+)", err)]


def _ahash_bytes(video_or_img: Path) -> bytes:
    exe = _which("ffmpeg")
    if not exe:
        return b""  # no ffmpeg: nothing is deduplicated, nothing breaks
    try:
        r = subprocess.run([exe, "-v", "error", "-i", str(video_or_img), "-vf", "scale=8:8,format=gray", "-frames:v", "1",
                            "-f", "rawvideo", "-"], capture_output=True, timeout=60, cwd=E.neutral_cwd())
    except (OSError, subprocess.SubprocessError):
        return b""
    return r.stdout[:64]


def _hamming(a: bytes, b: bytes) -> int:
    if len(a) < 64 or len(b) < 64:
        return 64
    ma, mb = sum(a) / 64, sum(b) / 64
    x = 0
    for i in range(64):
        if (a[i] > ma) != (b[i] > mb):
            x += 1
    return x


def extract_frames(video: Path, out_dir: Path, interval: float = 2.0, cap: int = 40) -> dict:
    """Scene-change keyframes plus a fixed-interval fallback, near-duplicates removed."""
    video, out_dir = E.abs_path(video), E.abs_path(out_dir)
    fd = out_dir / "keyframes"
    fd.mkdir(parents=True, exist_ok=True)
    dur = E.ffprobe_duration(video)
    times = [0.0] + _scene_times(video)
    t = 0.0
    while dur and t < dur:
        times.append(round(t, 2))
        t += interval
    times = sorted({round(x, 2) for x in times if x >= 0 and (not dur or x < dur)})
    kept, hashes, dropped = [], [], 0
    for i, ts in enumerate(times):
        if len(kept) >= cap:
            break
        p = fd / f"k{i:03d}_at{int(ts // 60):02d}m{int(ts % 60):02d}s.jpg"
        _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{ts:.2f}", "-i", str(video), "-frames:v", "1", "-vf", "scale=1280:-2", "-q:v", "3", str(p)], 120)
        if not p.exists():
            continue
        h = _ahash_bytes(p)
        if any(_hamming(h, o) <= 4 for o in hashes):
            p.unlink(missing_ok=True)
            dropped += 1
            continue
        hashes.append(h)
        kept.append({"file": p.name, "t_s": ts})
    return {"duration_s": round(dur, 1), "scene_changes": len(times), "kept": kept, "near_duplicates_dropped": dropped, "dir": fd.as_posix()}


def ocr_engine_name() -> str | None:
    if _which("tesseract"):
        return "tesseract"
    if E.have_module("rapidocr"):
        return "rapidocr"
    if E.have_module("easyocr"):
        return "easyocr"
    return None


_EASY = None


def ocr_file(p: Path) -> str:
    eng = ocr_engine_name()
    if eng == "tesseract":
        code, out, _ = _run(["tesseract", str(p), "stdout"], 120)
        return out if code == 0 else ""
    if eng == "rapidocr":
        try:
            from rapidocr import RapidOCR
            r = RapidOCR()(str(p))
            return "\n".join(t for t, s in zip(r.txts or [], r.scores or []) if s >= 0.6)
        except Exception:
            return ""
    if eng == "easyocr":
        global _EASY
        try:
            import easyocr
            if _EASY is None:
                _EASY = easyocr.Reader(["en"], gpu=False, verbose=False)
            return "\n".join(_EASY.readtext(str(p), detail=0))
        except Exception:
            return ""
    return ""


def ocr_frames(frames_dir: Path, names: list[str]) -> dict:
    eng = ocr_engine_name()
    per = []
    if eng:
        for n in names:
            txt = ocr_file(frames_dir / n).strip()
            if txt:
                per.append({"frame": n, "text": txt})
    return {"engine": eng, "frames": per, "text": "\n".join(x["text"] for x in per),
            "note": None if eng else "no OCR engine (install tesseract, rapidocr or easyocr); frames are saved for a person or model to look at"}


# ============================================================== clues

CLUE_PATTERNS = [
    ("github_repo", 10, re.compile(r"github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})", re.I)),
    ("huggingface", 9, re.compile(r"huggingface\.co/(?:(spaces|datasets)/)?([A-Za-z0-9][\w.-]{0,60})/([\w.-]{1,100})", re.I)),
    ("url", 4, re.compile(r"https?://[^\s<>\"')\]]+")),
    ("npm_install", 7, re.compile(r"\b(?:npm\s+(?:i|install)|npx|yarn\s+add|pnpm\s+(?:add|dlx)|bunx)\s+(?:-[\w-]+\s+)*(@?[\w.-]+(?:/[\w.-]+)?)")),
    ("pip_install", 7, re.compile(r"\b(?:pip3?\s+install|uv\s+(?:pip\s+install|add)|uvx|pipx\s+install)\s+(?:-[\w-]+\s+)*([A-Za-z0-9][\w.-]*)")),
    ("other_install", 5, re.compile(r"\b(?:brew\s+install|cargo\s+install|go\s+install|gem\s+install|docker\s+pull)\s+([\w./:-]+)")),
    ("cli_command", 3, re.compile(r"(?m)^\s*[$>]\s+([a-z][\w.-]{1,30})\b")),
    ("owner_repo", 6, re.compile(r"(?<![\w/.@-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{2,100})(?![\w/])")),
    ("readme_phrase", 2, re.compile(r"(?i)\b(getting started|installation|quick ?start|features|usage|licen[cs]e)\b")),
    ("model_name", 5, re.compile(r"\b((?:GPT|Claude|Gemini|Llama|Mistral|Mixtral|Qwen|DeepSeek|Grok|Phi|Command|Sora|Veo|Kling|Runway|Flux|Stable\s?Diffusion|SDXL|Wan|Hunyuan)[\s-]?\d*(?:\.\d+)?(?:[\s-]?(?:Turbo|Pro|Mini|Max|Sonnet|Opus|Haiku|Flash|Ultra|Lite|Omni))?)\b")),
]
STOP_SLUGS = {"and/or", "his/her", "km/h", "w/e", "i/o", "24/7", "in/out", "on/off", "n/a", "he/she", "y/n"}


def extract_clues(sources: dict[str, str]) -> list[dict]:
    """Clues with a score. sources: {"caption": ..., "ocr": ..., "transcript": ..., "page": ...}.
    Handles (@name) in the post body are kept only as search terms, never as an accusation."""
    found: dict[tuple[str, str], dict] = {}

    def add(kind, value, score, src):
        key = (kind, value.lower())
        if key in found:
            found[key]["score"] = min(10, found[key]["score"] + 1)
            if src not in found[key]["sources"]:
                found[key]["sources"].append(src)
        else:
            found[key] = {"kind": kind, "value": value, "score": score, "sources": [src]}

    for src, text in sources.items():
        if not text:
            continue
        for kind, score, rx in CLUE_PATTERNS:
            for m in rx.finditer(text):
                if kind == "github_repo":
                    v = f"{m.group(1)}/{m.group(2).removesuffix('.git').rstrip('.')}"
                elif kind == "huggingface":
                    v = f"{(m.group(1) + '/') if m.group(1) else ''}{m.group(2)}/{m.group(3).rstrip('.')}"
                elif kind == "owner_repo":
                    v = f"{m.group(1)}/{m.group(2)}"
                    if v.lower() in STOP_SLUGS or re.match(r"^\d+/\d+$", v) or "." in m.group(1):
                        continue
                    if "github.com/" in text[max(0, m.start() - 12):m.start() + 1] or "huggingface.co/" in text[max(0, m.start() - 20):m.start() + 1]:
                        continue
                elif kind == "url":
                    v = m.group(0).rstrip(".,;:")
                    if "github.com/" in v or "huggingface.co/" in v:
                        continue
                elif kind == "model_name":
                    v = re.sub(r"\s+", " ", m.group(1)).strip()
                    if len(v) < 3:
                        continue
                elif kind == "readme_phrase":
                    v = m.group(1).lower()
                else:
                    v = m.group(1)
                add(kind, v, score, src)
        for h in sorted(set(E.HANDLE.findall(text))):
            add("handle_search_term", "@" + h, 2, src)
    return sorted(found.values(), key=lambda c: (-c["score"], c["kind"], c["value"].lower()))


def search_terms(clues: list[dict], limit: int = 5) -> list[str]:
    terms, seen = [], set()
    for c in clues:
        if c["kind"] in ("github_repo",):
            t = c["value"].split("/")[-1]
        elif c["kind"] in ("huggingface", "npm_install", "pip_install", "other_install", "owner_repo", "cli_command"):
            t = c["value"].split("/")[-1]
        elif c["kind"] == "handle_search_term":
            t = c["value"].lstrip("@")
        else:
            continue
        t = t.strip(".-_")
        if len(t) < 3 or t.lower() in seen or t.lower() in ("install", "https", "http", "www"):
            continue
        seen.add(t.lower())
        terms.append(t)
        if len(terms) >= limit:
            break
    return terms


# ============================================================== matching

def _http_json_status(url: str, headers: dict | None = None, timeout: float = 20):
    """(data, status): status is "ok", "not_found" (HTTP 404) or a short reason the answer is missing."""
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        return None, "not an http(s) URL"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": E.API_UA, **(headers or {})})
        with E._OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read(MAX_PAGE_BYTES).decode("utf-8", "replace")), "ok"
    except urllib.error.HTTPError as e:
        e.close()
        return None, "not_found" if e.code == 404 else f"HTTP {e.code}"
    except Exception as e:
        return None, f"{type(e).__name__}"


def _http_json(url: str, headers: dict | None = None, timeout: float = 20):
    return _http_json_status(url, headers, timeout)[0]


def github_search(term: str, limit: int = 5, errors: list[str] | None = None) -> list[dict]:
    if E.gh_disabled():
        if errors is not None:
            errors.append("GitHub search skipped (AIBF_NO_GH)")
        return []
    rows = []
    gh_ok = False
    if E.which("gh"):
        code, out, _ = _run(["gh", "search", "repos", "--limit", str(limit), "--sort", "stars", "--json",
                             "fullName,stargazersCount,description,updatedAt", "--", term], 60)
        if code == 0:
            try:
                parsed = json.loads(out)
                if isinstance(parsed, list):
                    rows = parsed
                    gh_ok = True
            except ValueError:
                rows = []
    if not gh_ok:
        data, st = _http_json_status(f"https://api.github.com/search/repositories?q={urllib.parse.quote(term)}&sort=stars&per_page={limit}",
                                     {"Accept": "application/vnd.github+json"})
        if st != "ok" or not isinstance(data, dict):
            if errors is not None:
                errors.append(f"GitHub search failed ({st})")
            return []
        rows = [{"fullName": r["full_name"], "stargazersCount": r.get("stargazers_count"), "description": r.get("description"),
                 "updatedAt": r.get("pushed_at")} for r in data.get("items", [])]
    return [{"source": "github", "id": r["fullName"], "url": f"https://github.com/{r['fullName']}",
             "stars": r.get("stargazersCount"), "description": r.get("description")} for r in rows if r.get("fullName")]


def github_code_search(term: str, limit: int = 5) -> list[dict]:
    if E.gh_disabled() or not E.which("gh"):
        return []
    code, out, _ = _run(["gh", "search", "code", "--limit", str(limit), "--json", "repository,path", "--", term], 60)
    if code != 0:
        return []
    try:
        rows = json.loads(out)
    except ValueError:
        return []
    res = []
    for r in rows:
        full = (r.get("repository") or {}).get("nameWithOwner")
        if full:
            res.append({"source": "github-code", "id": full, "url": f"https://github.com/{full}", "path": r.get("path")})
    return res


def hf_search(term: str, limit: int = 4, errors: list[str] | None = None) -> list[dict]:
    out = []
    for kind in ("models", "spaces", "datasets"):
        data, st = _http_json_status(f"https://huggingface.co/api/{kind}?search={urllib.parse.quote(term)}&limit={limit}")
        if st != "ok":
            if errors is not None:
                errors.append(f"Hugging Face {kind} search failed ({st})")
            continue
        if not isinstance(data, list):
            continue
        for r in data:
            rid = r.get("id") or r.get("modelId")
            if rid:
                prefix = "" if kind == "models" else kind + "/"
                out.append({"source": "huggingface-" + kind, "id": prefix + rid, "url": f"https://huggingface.co/{prefix}{rid}",
                            "likes": r.get("likes"), "downloads": r.get("downloads")})
    return out


def web_provider() -> str | None:
    if os.environ.get("AIBF_SEARXNG_URL"):
        return "searxng"
    if os.environ.get("BRAVE_API_KEY"):
        return "brave"
    if os.environ.get("GOOGLE_CSE_KEY") and os.environ.get("GOOGLE_CSE_CX"):
        return "google-cse"
    return None


def web_search(term: str, limit: int = 5) -> list[dict]:
    p = web_provider()
    rows = []
    if p == "searxng":
        base = os.environ["AIBF_SEARXNG_URL"].rstrip("/")
        data = _http_json(f"{base}/search?q={urllib.parse.quote(term)}&format=json") or {}
        rows = [(r.get("url"), r.get("title")) for r in data.get("results", [])]
    elif p == "brave":
        data = _http_json(f"https://api.search.brave.com/res/v1/web/search?q={urllib.parse.quote(term)}&count={limit}",
                          {"X-Subscription-Token": os.environ["BRAVE_API_KEY"], "Accept": "application/json"}) or {}
        rows = [(r.get("url"), r.get("title")) for r in (data.get("web") or {}).get("results", [])]
    elif p == "google-cse":
        data = _http_json("https://www.googleapis.com/customsearch/v1?key=" + urllib.parse.quote(os.environ["GOOGLE_CSE_KEY"])
                          + "&cx=" + urllib.parse.quote(os.environ["GOOGLE_CSE_CX"]) + "&q=" + urllib.parse.quote(term)) or {}
        rows = [(r.get("link"), r.get("title")) for r in data.get("items", [])]
    return [{"source": "web-" + p, "id": u, "url": u, "title": t} for u, t in rows[:limit] if u] if p else []


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def rank_candidates(clues: list[dict], results_by_term: dict[str, list[dict]]) -> list[dict]:
    """Score candidates by which clue matched where: exact repo slug in the post beats a name similarity."""
    # "state" says whether the repository is known to exist: "unchecked" for a link that was only read in the post,
    # "exists" once an API answer (a search hit here, GitHub's repository call in confirm_candidates) returned it.
    # A string in a post is not a repository.
    cands: dict[str, dict] = {}
    direct = {c["value"].lower(): c for c in clues if c["kind"] == "github_repo"}
    for slug, c in direct.items():
        cands["github:" + slug] = {"source": "github", "id": slug, "url": f"https://github.com/{slug}", "score": 0, "direct": True,
                                   "state": "unchecked", "evidence": [f"link in {', '.join(c['sources'])}: github.com/{slug}"]}
        cands["github:" + slug]["score"] += 60 + 4 * c["score"]
    for c in clues:
        if c["kind"] != "huggingface":
            continue
        hid = c["value"]
        cands["huggingface:" + hid.lower()] = {"source": "huggingface", "id": hid, "url": f"https://huggingface.co/{hid}", "direct": True,
                                               "state": "unchecked", "score": 50 + 4 * c["score"],
                                               "evidence": [f"link in {', '.join(c['sources'])}: huggingface.co/{hid}"]}
    for term, rows in results_by_term.items():
        for r in rows:
            key = r["source"].split("-")[0] + ":" + r["id"].lower()
            c = cands.setdefault(key, {"source": r["source"], "id": r["id"], "url": r.get("url"), "score": 0, "state": "unchecked",
                                       "evidence": []})
            if not r["source"].startswith("web"):
                c["state"] = "exists"
                c.pop("reason", None)
            name = r["id"].rstrip("/").split("/")[-1]
            nt, nn = _norm_name(term), _norm_name(name)
            if nt and nt == nn:
                pts, how = 35, "exact name"
            elif nt and (nt in nn or nn in nt) and min(len(nt), len(nn)) >= 4:
                pts, how = 18, "name contains the clue"
            else:
                pts, how = 6, "search hit"
            if r["source"].startswith("web"):
                pts = min(pts, 12)
            c["score"] += pts
            c["evidence"].append(f"{how}: clue '{term}' -> {r['source']} result {r['id']}" + (f" ({r['path']})" if r.get("path") else ""))
            for k in ("stars", "description", "likes", "downloads", "title"):
                if r.get(k) is not None and k not in c:
                    c[k] = r[k]
    out = []
    for c in cands.values():
        if E.blocked(c["id"]) or (c.get("url") and E.blocked(c["url"])):
            continue
        c["confidence"] = round(min(0.99, c["score"] / 100), 2)
        c["evidence"] = list(dict.fromkeys(c["evidence"]))[:6]
        out.append(c)
    return sorted(out, key=lambda c: -c["score"])


def _set_state(c: dict, state: str, reason: str = "") -> None:
    c["state"] = state
    if reason:
        c["reason"] = reason
    else:
        c.pop("reason", None)


def confirm_candidates(candidates: list[dict], offline: bool = False, limit: int = 3, facts_out: dict | None = None) -> list[dict]:
    """Ask the host whether each linked repository exists (GitHub's repository call, the Hugging Face API). A link in a
    post is a string, not a repository: only an answer that returns the repository sets state "exists". A 404 sets
    "missing"; offline, a rate limit or any other failure sets "unknown" with the reason. Search hits are already
    "exists". Returns the candidates."""
    for c in candidates[:limit]:
        if not c.get("direct") or c.get("state") not in (None, "unchecked", "unknown"):
            continue
        if offline:
            _set_state(c, "unknown", "offline: the repository was not looked up")
        elif c["source"].startswith("github"):
            try:
                slug = E.parse_repo(c["id"])
            except SystemExit:
                _set_state(c, "unknown", "not a valid GitHub repository name")
                continue
            f = E.repo_facts(slug)
            if facts_out is not None:
                facts_out[slug.lower()] = f
            _set_state(c, "exists" if f.get("exists") else f.get("state", "unknown"), "" if f.get("exists") else f.get("reason", ""))
        elif c["source"].startswith("huggingface"):
            if E.blocked(c["url"] or ""):
                _set_state(c, "unknown", "on the blocklist")
                continue
            data, st = _http_json_status("https://huggingface.co/api/" + (c["id"] if c["id"].split("/")[0] in ("spaces", "datasets") else "models/" + c["id"]))
            if isinstance(data, dict) and data.get("id"):
                _set_state(c, "exists")
            elif st == "not_found":
                _set_state(c, "missing", "Hugging Face answered 404: no such repository")
            else:
                _set_state(c, "unknown", f"Hugging Face could not be asked ({st})")
        else:
            _set_state(c, "unknown", "no way to check this kind of link")
    return candidates


def match(clues: list[dict], offline: bool = False, limit_terms: int = 4) -> dict:
    terms = search_terms(clues, limit_terms)
    results: dict[str, list[dict]] = {}
    skipped = []
    search_errors: list[str] = []
    if offline:
        skipped.append("offline: no GitHub, Hugging Face or web search")
        if terms:
            search_errors.append("offline: no GitHub, Hugging Face or web search")
    else:
        for t in terms:
            rows = github_search(t, errors=search_errors) + github_code_search(t, 3) + hf_search(t, errors=search_errors)
            results[t] = rows
        if web_provider():
            for t in terms[:2]:
                results.setdefault(t, []).extend(web_search(t))
        else:
            skipped.append("web search: no provider configured (AIBF_SEARXNG_URL, BRAVE_API_KEY, or GOOGLE_CSE_KEY + GOOGLE_CSE_CX)")
    ranked = rank_candidates(clues, results)
    out = {"terms": terms, "candidates": ranked[:10], "web_provider": web_provider(), "skipped": skipped}
    if search_errors:
        out["search_errors"] = list(dict.fromkeys(search_errors))
    return out


# ============================================================== deep static audit

RULES_FILE = HERE / "aibf_rules" / "aibf.yar"

# Python mirrors of the shipped YARA rules, used when the yara binary is not installed.
PY_RULES = {
    "AIBF_EICAR_Test_File": [r"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"],
    "AIBF_Ransomware_Note_And_Encryption": [r"(?i)your files (have been|are) encrypted", r"(?i)decrypt(ion)? (key|tool)", r"(?i)\.(locked|encrypted|crypted)\b"],
    "AIBF_Credential_Stealer_Browser_Data": [r"(?i)Login Data", r"(?i)Local State", r"(?i)wallet\.dat|keystore", r"(?i)cookies\.sqlite|moz_cookies"],
    "AIBF_RAT_Remote_Control": [r"(?i)keylog", r"(?i)reverse[_ ]?shell", r"(?i)remote desktop|screen ?capture"],
    "AIBF_Dropper_Download_And_Execute": [r"(?i)(DownloadString|DownloadFile|URLDownloadToFile)", r"(?i)(Invoke-Expression|iex\s*\(|Start-Process)"],
    "AIBF_Crypto_Miner": [r"(?i)stratum\+(tcp|ssl)://", r"(?i)xmrig|cryptonight"],
}

CATEGORY_PATTERNS = {
    "ransomware": [r"(?i)your files (have been|are) encrypted", r"(?i)\.(locked|encrypted|crypt)\b.{0,40}(ransom|decrypt)", r"(?i)pay.{0,30}(bitcoin|btc|monero).{0,30}decrypt"],
    "trojan_dropper": [r"(?i)\b(DownloadString|DownloadFile|URLDownloadToFile)\b", r"(?i)certutil(\.exe)?\s+.{0,40}-urlcache", r"(?i)bitsadmin(\.exe)?\s+/transfer",
                       r"(?i)mshta(\.exe)?\s+https?://", r"(?i)regsvr32(\.exe)?\s+.{0,40}/i:https?://"],
    "spyware_rat": [r"(?i)\bkeylog(ger|ging)?\b", r"(?i)reverse[_ ]?shell", r"(?i)GetAsyncKeyState", r"(?i)\bngrok\b.{0,60}\b(tcp|tunnel)\b"],
    "password_protected_archive": [],
    "obfuscation": [r"(?i)(eval|exec)\s*\(\s*(atob|base64\.b64decode|Buffer\.from\([^)\n]{0,80}base64)", r"(?i)(\\x[0-9a-f]{2}){25,}", r"_0x[a-f0-9]{4,}.{0,200}_0x[a-f0-9]{4,}"],
    "install_hooks": [r"(?i)cmdclass\s*=", r"(?i)class\s+\w+\((install|develop)\):"],
    "crypto_miner": [r"(?i)stratum\+(tcp|ssl)://", r"(?i)\bxmrig\b", r"(?i)cryptonight", r"(?i)coinhive"],
    "credential_stealer": [r"(?i)Login Data", r"(?i)cookies\.sqlite", r"(?i)wallet\.dat", r"(?i)(Chrome|Brave|Edge)\\+User Data", r"(?i)discord(app)?[/\\]+Local Storage[/\\]+leveldb"],
    "telemetry_phone_home": [r"(?i)\b(posthog|mixpanel|amplitude|segment\.io|sentry\.io|google-analytics|googletagmanager|hotjar|fullstory)\b"],
    "paid_lock": [r"(?i)licen[cs]e[_ -]?key", r"(?i)(enter|activate) your (licen[cs]e|serial)", r"(?i)(requires?|need)s? (an? )?(paid|premium|pro) (plan|account|subscription|api key)",
                  r"(?i)free tier.{0,60}(limit|upgrade)", r"(?i)upgrade to (pro|premium)", r"(?i)(api[_ -]?key) (is )?required"],
}
# The base audit's patterns (aibf.py AUDIT_PATTERNS) folded into the same table, so one table drives the deep audit.
# Left out on purpose: eval_exec, process_spawn, base64_blob, clipboard, sql_injection and reads_credentials match
# ordinary code far too often to count as a signal; the plain "audit" command still lists them.
AUDIT_TO_CATEGORY = {"exfiltration": "exfiltration", "env_harvest": "env_harvest", "persistence": "persistence",
                     "remote_code": "remote_code", "disables_safety": "disables_safety", "edits_agent_config": "edits_agent_config",
                     "keylogger": "spyware_rat", "crypto_miner": "crypto_miner", "secrets_in_repo": "secrets_in_repo"}
for _k, _cat in AUDIT_TO_CATEGORY.items():
    CATEGORY_PATTERNS.setdefault(_cat, []).append("(?i)" + E.AUDIT_PATTERNS[_k])
CATEGORY_PATTERNS["obfuscation"] += [r"fromCharCode\((\s*\d+\s*,){10,}", r"marshal\.loads\(", r"zlib\.decompress\(\s*base64"]
CATEGORY_PATTERNS["broad_token_scope"] = [
    r"(?i)scopes?['\"]?\s*[:=]\s*[^\n]{0,160}?(admin:org|admin:enterprise|admin:repo_hook|delete_repo|write:org|"
    r"https://mail\.google\.com/|auth/gmail\.(modify|send|compose)|auth/drive(?![.\w])|auth/cloud-platform)",
    r"(?i)\b(personal access token|PAT|token)\b[^\n]{0,60}\b(with|needs?|requires?)\b[^\n]{0,30}\b(full )?(repo|admin:org|delete_repo)\b\s*scope"]
# Matches of these in documentation describe an attack; in code they perform one.
DANGEROUS_IN_CODE = {"ransomware", "trojan_dropper", "spyware_rat", "credential_stealer", "crypto_miner",
                     "dropper_decoy", "exfiltration", "env_harvest", "persistence", "remote_code",
                     "obfuscation", "install_hooks"}
REDACTED_CATEGORIES = {"secrets_in_repo"}
# Code that tests, demonstrates or documents a project does not run when the project is installed or imported. A hit
# there is still listed (under <category>_in_tests, with file and line) but weighs little and never counts as malware,
# provided no runnable code, entry point or build hook refers to the file and it is not a self-contained credential stealer.
SUPPORT_DIRS = {"test", "tests", "__tests__", "spec", "specs", "fixtures", "fixture", "testdata", "test_data", "testing",
                "examples", "example", "samples", "sample", "demo", "demos", "docs", "doc", "benchmarks", "benchmark"}
SUPPORT_FILE_RX = re.compile(r"(?i)(^test_.*\.\w+$|_tests?\.\w+$|\.(test|spec)\.\w+$|^conftest\.py$)")


def is_support_path(rel: str) -> bool:
    parts = rel.lower().split("/")
    return any(p in SUPPORT_DIRS for p in parts[:-1]) or bool(SUPPORT_FILE_RX.search(parts[-1]))


_ALWAYS_RUNNABLE_NAMES = {
    "setup.py", "setup.cfg", "pyproject.toml", "package.json",
    "sitecustomize.py", "usercustomize.py",
    "makefile", "gnumakefile", "dockerfile", "containerfile", "jenkinsfile",
    ".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml",
}
_NPM_RUN_SCRIPTS = {
    "preinstall", "install", "postinstall", "prepare", "prepublish", "prepublishonly",
    "prepack", "postpack", "start", "build", "prebuild", "postbuild", "dev",
}
_JS_EXTS = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
_PY_EXEC_FUNCS = {"exec", "eval", "compile", "execfile", "run_path"}
_PY_IMPORT_FUNCS = {"import_module", "__import__", "run_module"}
_PY_PROC_FUNCS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen", "spawnv", "spawnvp", "execv", "execvp"}
_JS_IMPORT_RX = re.compile(r"""(?:\bimport\s+(?:[^'"]+?\s+from\s+)?|\b(?:require|import)\s*\(\s*)["']([^"'\n]+)["']""")
_PY_MOD_FLAG_RX = re.compile(r"\bpython3?\s+(?:-[A-Za-z]+\s+)*-m\s+([A-Za-z_][A-Za-z0-9_.]*)")
_ENTRY_POINT_SPEC_RX = re.compile(r"(?:^|[=\s])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+):[A-Za-z_][A-Za-z0-9_.]*")
_QUOTED_STR_RX = re.compile(r"""["']([^"'\n]{2,260})["']""")
_TOKEN_PATH_RX = re.compile(r"""[A-Za-z0-9_./\\-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|sh|bash|ps1|bat|cmd|rb|pl|php|txt|md)\b""", re.I)
_EXEC_INTERP_RX = re.compile(r"(?i)\b(python3?|node|sh|bash|zsh|dash|pwsh|powershell|source|ruby|perl|php)\b")
OUTBOUND_SEND_RX = re.compile(
    r"(?i)\b(requests\.(post|put|patch|request|get|Session)|urllib\.request|urlopen|http\.client|"
    r"HTTPConnection|HTTPSConnection|httpx\.|aiohttp\.|pycurl|socket\.(create_connection|socket)|"
    r"smtplib|ftplib|fetch\s*\(|axios\.|XMLHttpRequest|sendBeacon|http\.request|https\.request|"
    r"net\.connect|node-fetch|curl\b|wget\b|Invoke-WebRequest|Invoke-RestMethod|WebClient|"
    r"UploadFile|UploadString|UploadData|HttpClient|http\.Post|reqwest)\b|"
    r"\.(post|put|patch|send|sendall|sendto|upload)\s*\("
)


def _clean_rel(p: str) -> str:
    """A repository-relative path in canonical form, or "" when it points outside the repository. Only a leading "./"
    (which normpath already removes) and leading slashes go; ".github/x" stays ".github/x" and "../x" is outside."""
    n = posixpath.normpath(p).lstrip("/")
    if n in ("", ".", "..") or n.startswith("../"):
        return ""
    return n


def _always_runnable(rel: str) -> bool:
    low = rel.lower()
    name = low.rsplit("/", 1)[-1]
    if name in _ALWAYS_RUNNABLE_NAMES or name.endswith((".pth", ".dockerfile", ".mk")):
        return True
    if name.startswith(("dockerfile.", "docker-compose")):
        return True
    if low.startswith((".github/workflows/", ".circleci/")):
        return True
    return False


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _extract_path_expr(node: ast.AST, env: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _extract_path_expr(node.left, env)
        right = _extract_path_expr(node.right, env)
        if left and right:
            return f"{left.rstrip('/')}/{right.lstrip('/')}"
        return right or left
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_path_expr(node.left, env)
        right = _extract_path_expr(node.right, env)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.Call):
        cname = _call_name(node)
        if cname in ("join", "Path", "PurePosixPath", "PurePath"):
            parts = [p for a in node.args if (p := _extract_path_expr(a, env))]
            return "/".join(p.strip("/") for p in parts if p.strip("/")) if parts else None
        if cname == "open" and node.args:
            return _extract_path_expr(node.args[0], env)
        if cname in ("read", "read_text", "read_bytes", "resolve", "absolute") and isinstance(node.func, ast.Attribute):
            return _extract_path_expr(node.func.value, env)
    return None


def _find_runnable_files(root: Path, files: list[Path]) -> tuple[set[str], set[str]]:
    """Static reachability from code and build/install hooks that execute. Returns (runnable_rels, executed_doc_rels).
    A file under tests/docs/examples or named test_* that is imported, exec'd, registered as an entry point or run by
    build/install/CI hooks is in runnable_rels and never gets the _in_tests discount."""
    rel_to_path: dict[str, Path] = {}
    rel_lower: dict[str, str] = {}
    py_modules: dict[str, set[str]] = {}
    pkg_inits: dict[str, str] = {}
    conftest_rels: set[str] = set()
    for p in files:
        rel = p.relative_to(root).as_posix()
        rel_to_path[rel] = p
        rel_lower[rel.lower()] = rel
        name_low = p.name.lower()
        if name_low == "conftest.py":
            conftest_rels.add(rel)
        if p.suffix.lower() == ".py":
            parts = rel[:-3].split("/")
            variants = [parts]
            if len(parts) > 1 and parts[0].lower() in ("src", "lib"):
                variants.append(parts[1:])
            for vp in variants:
                if vp[-1] == "__init__":
                    if len(vp) > 1:
                        mod = ".".join(vp[:-1])
                        py_modules.setdefault(mod, set()).add(rel)
                        pkg_inits.setdefault(mod, rel)
                else:
                    py_modules.setdefault(".".join(vp), set()).add(rel)

    runnable: set[str] = set()
    executed_docs: set[str] = set()
    queue: list[str] = []
    extra_roots: set[str] = set()
    unresolved_mods: set[str] = set()

    def mark(rel: str, as_exec_doc: bool = False) -> None:
        if as_exec_doc and Path(rel).suffix.lower() in E.DOC_EXT:
            executed_docs.add(rel)
        if rel not in runnable:
            runnable.add(rel)
            queue.append(rel)

    def resolve_path(raw: str, src_rel: str, allow_doc: bool = False, js: bool = False) -> None:
        if not raw or "\n" in raw or "://" in raw:
            return
        s = raw.strip().strip("\"'").replace("\\", "/")
        if not s:
            return
        src_dir = posixpath.dirname(src_rel)
        cands = [_clean_rel(s)]
        if src_dir:
            cands.append(_clean_rel(posixpath.join(src_dir, s)))
        for c in cands:
            if not c:
                continue
            tries = [c]
            if js and not Path(c).suffix:
                tries += [c + e for e in _JS_EXTS] + [c + "/index" + e for e in _JS_EXTS]
            for cand in tries:
                hit = rel_lower.get(cand.lower())
                if hit:
                    if Path(hit).suffix.lower() in E.DOC_EXT and not allow_doc:
                        return
                    mark(hit, as_exec_doc=allow_doc)
                    return

    def resolve_mod(mod: str) -> bool:
        m = (mod or "").strip().strip(".")
        if not m:
            return False
        found = False
        parts = m.split(".")
        for i in range(1, len(parts)):
            init = pkg_inits.get(".".join(parts[:i]))
            if init:
                mark(init)
        hits = py_modules.get(m)
        if hits:
            for h in hits:
                mark(h)
            found = True
        for r in list(extra_roots):
            prefix = r.strip("/").replace("/", ".")
            if prefix:
                ehits = py_modules.get(f"{prefix}.{m}")
                if ehits:
                    for h in ehits:
                        mark(h)
                    found = True
            for tail in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
                cand = _clean_rel(posixpath.join(r, tail))
                hit = rel_lower.get(cand.lower())
                if hit:
                    mark(hit)
                    found = True
        if not found:
            unresolved_mods.add(m)
        return found

    def add_root(d: str) -> None:
        norm = posixpath.normpath(d.replace("\\", "/")).strip("/")
        if norm and not norm.startswith("..") and norm not in extra_roots:
            extra_roots.add(norm)
            for m in list(unresolved_mods):
                if resolve_mod(m):
                    unresolved_mods.discard(m)

    def mark_conftest() -> None:
        for cf in conftest_rels:
            mark(cf)

    def scan_cmd(cmd: str, src_rel: str, is_install_hook: bool = False) -> None:
        for m in _PY_MOD_FLAG_RX.finditer(cmd):
            resolve_mod(m.group(1))
        exec_doc = bool(_EXEC_INTERP_RX.search(cmd))
        for m in _TOKEN_PATH_RX.finditer(cmd):
            resolve_path(m.group(0), src_rel, allow_doc=exec_doc, js=True)
        if is_install_hook and re.search(r"\bpytest\b", cmd):
            mark_conftest()

    def scan_py(src_rel: str, t: str) -> None:
        src_parts = src_rel.split("/")[:-1]
        is_build = Path(src_rel).name.lower() in ("setup.py", "noxfile.py")
        try:
            tree = ast.parse(t)
        except (SyntaxError, ValueError):
            for m in re.finditer(r"(?m)^\s*import\s+([A-Za-z_][A-Za-z0-9_.,\s]*)", t):
                for item in m.group(1).split(","):
                    resolve_mod(item.strip().split()[0])
            for m in re.finditer(r"(?m)^\s*from\s+(\.*[A-Za-z0-9_.]*)\s+import\s+([A-Za-z0-9_.,\s*]+)", t):
                mod_raw = m.group(1).strip()
                dots = len(mod_raw) - len(mod_raw.lstrip("."))
                base = src_parts[:max(0, len(src_parts) - (dots - 1))] if dots else []
                tail = [p for p in mod_raw.lstrip(".").split(".") if p]
                prefix = ".".join(base + tail)
                if prefix:
                    resolve_mod(prefix)
                for item in m.group(2).split(","):
                    nm = item.strip().split()[0]
                    if nm and nm != "*":
                        resolve_mod(f"{prefix}.{nm}" if prefix else nm)
            for m in _QUOTED_STR_RX.finditer(t):
                resolve_path(m.group(1), src_rel, allow_doc=False)
            for m in _ENTRY_POINT_SPEC_RX.finditer(t):
                resolve_mod(m.group(1))
            return

        env: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                val = _extract_path_expr(node.value, env)
                if val:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            env[tgt.id] = val
            elif isinstance(node, ast.Call):
                cname = _call_name(node)
                if cname in ("insert", "append") and isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "path":
                        for a in node.args:
                            p = _extract_path_expr(a, env)
                            if p:
                                add_root(p)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolve_mod(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 0:
                    up = node.level - 1
                    if up <= len(src_parts):
                        base = src_parts[:len(src_parts) - up]
                        mp = base + ([p for p in mod.split(".") if p] if mod else [])
                        if mp:
                            resolve_mod(".".join(mp))
                        for alias in node.names:
                            if alias.name != "*":
                                resolve_mod(".".join(mp + [alias.name]))
                else:
                    if mod:
                        resolve_mod(mod)
                    for alias in node.names:
                        if alias.name != "*":
                            resolve_mod(f"{mod}.{alias.name}" if mod else alias.name)
            elif isinstance(node, ast.Call):
                cname = _call_name(node)
                if cname in _PY_IMPORT_FUNCS and node.args:
                    s = _extract_path_expr(node.args[0], env)
                    if s:
                        if s.startswith("."):
                            dots = len(s) - len(s.lstrip("."))
                            if dots - 1 <= len(src_parts):
                                base = src_parts[:len(src_parts) - (dots - 1)]
                                tail = [p for p in s.lstrip(".").split(".") if p]
                                resolve_mod(".".join(base + tail))
                        else:
                            resolve_mod(s)
                elif cname == "spec_from_file_location" and len(node.args) >= 2:
                    p = _extract_path_expr(node.args[1], env)
                    if p:
                        resolve_path(p, src_rel, allow_doc=True)
                elif cname in _PY_EXEC_FUNCS:
                    for sub in ast.walk(node):
                        p = _extract_path_expr(sub, env)
                        if p:
                            resolve_path(p, src_rel, allow_doc=True)
                elif cname in _PY_PROC_FUNCS:
                    strs: list[str] = []
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            strs.append(sub.value)
                        elif isinstance(sub, ast.Name) and sub.id in env:
                            strs.append(env[sub.id])
                        elif isinstance(sub, (ast.BinOp, ast.Call)) and sub is not node:
                            p = _extract_path_expr(sub, env)
                            if p:
                                strs.append(p)
                    for i, s in enumerate(strs):
                        if s == "-m" and i + 1 < len(strs):
                            resolve_mod(strs[i + 1])
                        resolve_path(s, src_rel, allow_doc=True)
                        scan_cmd(s, src_rel, is_install_hook=is_build)
                elif cname == "setup":
                    for kw in node.keywords:
                        if kw.arg in ("entry_points", "scripts", "py_modules"):
                            for sub in ast.walk(kw.value):
                                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                                    if kw.arg == "py_modules":
                                        resolve_mod(sub.value)
                                    elif kw.arg == "scripts":
                                        resolve_path(sub.value, src_rel, allow_doc=True)
                                    else:
                                        for m in _ENTRY_POINT_SPEC_RX.finditer(sub.value):
                                            resolve_mod(m.group(1))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value
                resolve_path(s, src_rel, allow_doc=False)
                for m in _ENTRY_POINT_SPEC_RX.finditer(s):
                    resolve_mod(m.group(1))
        for val in env.values():
            resolve_path(val, src_rel, allow_doc=False)

    def scan_pyproject(src_rel: str, t: str) -> None:
        try:
            data = tomllib.loads(t)
        except Exception:
            data = None
        if isinstance(data, dict):
            proj = data.get("project")
            if isinstance(proj, dict):
                for key in ("scripts", "gui-scripts"):
                    tbl = proj.get(key)
                    if isinstance(tbl, dict):
                        for v in tbl.values():
                            if isinstance(v, str):
                                resolve_mod(v.split(":", 1)[0].strip())
                eps = proj.get("entry-points")
                if isinstance(eps, dict):
                    for grp in eps.values():
                        if isinstance(grp, dict):
                            for v in grp.values():
                                if isinstance(v, str):
                                    resolve_mod(v.split(":", 1)[0].strip())
            bs = data.get("build-system")
            if isinstance(bs, dict):
                for d in bs.get("backend-path") or []:
                    if isinstance(d, str) and d.strip():
                        add_root(d.strip())
                bb = bs.get("build-backend")
                if isinstance(bb, str) and bb.strip():
                    resolve_mod(bb.split(":", 1)[0].strip())
            tool = data.get("tool")
            if isinstance(tool, dict):
                for sect in ("poetry", "flit", "pdm"):
                    st = tool.get(sect)
                    if isinstance(st, dict) and isinstance(st.get("scripts"), dict):
                        for v in st["scripts"].values():
                            vals = [v] if isinstance(v, str) else (list(v.values()) if isinstance(v, dict) else [])
                            for fv in vals:
                                if isinstance(fv, str):
                                    if ":" in fv:
                                        resolve_mod(fv.split(":", 1)[0].strip())
                                    else:
                                        resolve_path(fv, src_rel, allow_doc=False)
                st = tool.get("setuptools")
                if isinstance(st, dict):
                    for m in st.get("py-modules") or []:
                        if isinstance(m, str):
                            resolve_mod(m)
                    for sc in st.get("script-files") or []:
                        if isinstance(sc, str):
                            resolve_path(sc, src_rel, allow_doc=True)
                    cc = st.get("cmdclass")
                    if isinstance(cc, dict):
                        for v in cc.values():
                            if isinstance(v, str):
                                resolve_mod(v.rsplit(".", 1)[0] if "." in v else v)
                    dyn = st.get("dynamic")
                    if isinstance(dyn, dict):
                        for dv in dyn.values():
                            if isinstance(dv, dict) and isinstance(dv.get("attr"), str):
                                a = dv["attr"].strip()
                                resolve_mod(a.rsplit(".", 1)[0] if "." in a else a)
                hatch = tool.get("hatch")
                if isinstance(hatch, dict):
                    def _walk_h(obj):
                        if isinstance(obj, dict):
                            for k, v in obj.items():
                                if k == "path" and isinstance(v, str):
                                    resolve_path(v, src_rel, allow_doc=False)
                                else:
                                    _walk_h(v)
                        elif isinstance(obj, list):
                            for it in obj:
                                _walk_h(it)
                    _walk_h(hatch)
        else:
            for m in _ENTRY_POINT_SPEC_RX.finditer(t):
                resolve_mod(m.group(1))
            for m in _QUOTED_STR_RX.finditer(t):
                resolve_path(m.group(1), src_rel, allow_doc=False)

    def scan_setup_cfg(src_rel: str, t: str) -> None:
        cp = configparser.ConfigParser()
        try:
            cp.read_string(t)
        except configparser.Error:
            for m in _ENTRY_POINT_SPEC_RX.finditer(t):
                resolve_mod(m.group(1))
            return
        if cp.has_section("options.entry_points"):
            for _k, val in cp.items("options.entry_points"):
                for line in val.splitlines():
                    if "=" in line:
                        rhs = line.split("=", 1)[1].strip()
                        if rhs:
                            resolve_mod(rhs.split(":", 1)[0].strip())
        if cp.has_section("options"):
            for line in cp.get("options", "scripts", fallback="").splitlines():
                if line.strip():
                    resolve_path(line.strip(), src_rel, allow_doc=True)
            for line in cp.get("options", "py_modules", fallback="").splitlines():
                for mod in line.replace(",", " ").split():
                    if mod.strip():
                        resolve_mod(mod.strip())
        if cp.has_section("metadata"):
            for _k, val in cp.items("metadata"):
                v = val.strip()
                if v.startswith("attr:"):
                    attr = v[5:].strip()
                    resolve_mod(attr.rsplit(".", 1)[0] if "." in attr else attr)

    def scan_package_json(src_rel: str, t: str) -> None:
        try:
            data = json.loads(t)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        for key in ("main", "module", "browser"):
            if isinstance(data.get(key), str):
                resolve_path(data[key], src_rel, allow_doc=False, js=True)
        b = data.get("bin")
        if isinstance(b, str):
            resolve_path(b, src_rel, allow_doc=False, js=True)
        elif isinstance(b, dict):
            for v in b.values():
                if isinstance(v, str):
                    resolve_path(v, src_rel, allow_doc=False, js=True)
        def _walk_exp(obj):
            if isinstance(obj, str):
                resolve_path(obj, src_rel, allow_doc=False, js=True)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _walk_exp(v)
            elif isinstance(obj, list):
                for it in obj:
                    _walk_exp(it)
        if "exports" in data:
            _walk_exp(data["exports"])
        sc = data.get("scripts")
        if isinstance(sc, dict):
            for name, cmd in sc.items():
                if str(name).lower() in _NPM_RUN_SCRIPTS and isinstance(cmd, str):
                    scan_cmd(cmd, src_rel, is_install_hook=str(name).lower() in E.INSTALL_HOOKS)

    for rel, p in rel_to_path.items():
        ext = p.suffix.lower()
        if _always_runnable(rel) or (ext not in E.DOC_EXT and not is_support_path(rel)):
            mark(rel)

    while queue:
        src_rel = queue.pop(0)
        p = rel_to_path[src_rel]
        try:
            if p.stat().st_size > E.MAX_SCAN_BYTES:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        t = raw.decode("utf-8", "replace")
        name_low = p.name.lower()
        ext = p.suffix.lower()
        if ext == ".py":
            scan_py(src_rel, t)
        elif name_low == "pyproject.toml":
            scan_pyproject(src_rel, t)
        elif name_low == "setup.cfg":
            scan_setup_cfg(src_rel, t)
        elif name_low == "package.json":
            scan_package_json(src_rel, t)
        elif ext == ".pth":
            for line in t.splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith(("import ", "import\t")):
                    scan_py(src_rel, s)
                else:
                    add_root(s)
        elif ext in _JS_EXTS:
            for m in _JS_IMPORT_RX.finditer(t):
                resolve_path(m.group(1), src_rel, allow_doc=False, js=True)
            for m in _QUOTED_STR_RX.finditer(t):
                resolve_path(m.group(1), src_rel, allow_doc=False, js=True)
        elif _always_runnable(src_rel) or ext in (".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd"):
            for line in t.splitlines():
                if not line.lstrip().startswith("#"):
                    scan_cmd(line, src_rel)

    return runnable, executed_docs

# curl | sh is how many real tools install. What matters is where the script comes from.
PIPE_TO_SHELL_RX = re.compile(r"(?i)\b(curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n|]{0,200}?"
                              r"[^\n|]{0,120}\|\s*(sudo\s+)?((ba|z|da)?sh|iex|Invoke-Expression|python3?)\b")
URL_IN_CMD = re.compile(r"https?://[^\s|'\")]+")
KNOWN_INSTALLER_HOSTS = {"sh.rustup.rs", "get.docker.com", "deb.nodesource.com", "rpm.nodesource.com", "astral.sh", "bun.sh",
                         "ollama.com", "brew.sh", "install.python-poetry.org", "deno.land", "get.pnpm.io", "sdk.cloud.google.com",
                         "cli.github.com", "starship.rs", "get.volta.sh", "nixos.org", "install.determinate.systems", "pyenv.run",
                         "get.helm.sh", "tailscale.com", "fly.io", "claude.ai", "opencode.ai", "cursor.com", "foundry.paradigm.xyz",
                         "sh.vector.dev", "get.k3s.io", "dot.net", "chezmoi.io", "mise.run", "rye.astral.sh"}
ENDPOINT_RX = re.compile(r"(?i)\b(?:https?|wss?)://(?P<host>\[[0-9a-f:]+\]|[a-z0-9](?:[a-z0-9-]{0,62}\.)*[a-z0-9-]{1,63})(?::\d{2,5})?")
BENIGN_HOSTS = {"localhost", "example.com", "example.org", "example.net", "github.com", "api.github.com", "raw.githubusercontent.com",
                "codeload.github.com", "objects.githubusercontent.com", "gist.github.com", "pypi.org", "files.pythonhosted.org",
                "registry.npmjs.org", "www.npmjs.com", "npmjs.com", "www.w3.org", "w3.org", "json-schema.org", "schemas.xmlsoap.org",
                "opensource.org", "www.apache.org", "spdx.org", "huggingface.co", "docs.python.org", "developer.mozilla.org"}
RAW_IP = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
TELEMETRY_OPT_OUT_RX = re.compile(r"(?i)DO_NOT_TRACK|--no-telemetry|disable[_ -]?(telemetry|analytics)|telemetry[_ -]?(disabled?|opt[_ -]?out|off)|"
                                  r"opt[_ -]?out of (telemetry|analytics|tracking)|ANONYMIZED_TELEMETRY|"
                                  r"[A-Z_]*(TELEMETRY|ANALYTICS)[A-Z_]*\s*[=:]\s*['\"]?(0|false|off|no|disabled?)\b")


def _public_ip(host: str) -> bool:
    m = RAW_IP.match(host)
    if not m:
        return False
    a, b = int(m.group(1)), int(m.group(2))
    private = a in (0, 10, 127) or (a == 169 and b == 254) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or a >= 224
    return not private


def _host_in(host: str, hosts: set[str]) -> bool:
    return any(host == h or host.endswith("." + h) for h in hosts)


def pipe_to_shell_kind(host: str) -> str:
    """pipe_to_shell_known_host (a well-known installer), pipe_to_shell_raw_ip, or pipe_to_shell (anything else)."""
    host = (host or "").lower().strip("[]")
    if host and _host_in(host, KNOWN_INSTALLER_HOSTS):
        return "pipe_to_shell_known_host"
    if host and RAW_IP.match(host):
        return "pipe_to_shell_raw_ip"
    return "pipe_to_shell"


ARCHIVE_EXT = {".zip", ".7z", ".rar"}
EXEC_EXT = {".exe", ".dll", ".msi", ".scr", ".dmg", ".pkg", ".apk", ".bin"}
DECOY_WORDS = re.compile(r"(?i)(setup|install|installer|crack|keygen|activator|patch|loader|free[-_ ]?download|update)")
POPULAR = ["requests", "numpy", "pandas", "flask", "django", "react", "lodash", "express", "tensorflow", "torch", "openai", "anthropic",
           "langchain", "transformers", "pillow", "scipy", "matplotlib", "fastapi", "pytest", "axios", "chalk", "typescript", "webpack",
           "comfyui", "ollama", "discord", "telegram", "whatsapp", "selenium", "playwright", "beautifulsoup4", "opencv-python"]
POPULAR_FILE = HERE / "aibf_rules" / "popular.txt"
KNOWN_NEAR_MISSES = {"preact", "vuex", "redux", "pillow-simd", "uvloop", "httpcore", "pandas-stubs", "black-macchiato"}


def popular_names() -> list[str]:
    """Popular package names for the typosquatting check: aibf_rules/popular.txt (one per line, # comments), else POPULAR."""
    try:
        names = [l.split("#", 1)[0].strip().lower() for l in POPULAR_FILE.read_text(encoding="utf-8").splitlines()]
        names = [n.replace("_", "-") for n in names if len(n) >= 5]
        return list(dict.fromkeys(names)) or POPULAR
    except OSError:
        return POPULAR


def _lev1(a: str, b: str) -> bool:
    """True when a and b differ by exactly one edit (insert, delete, substitute or adjacent swap)."""
    if a == b:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    if la > lb:
        a, b, la, lb = b, a, lb, la
    for i in range(lb):
        if b[:i] + b[i + 1:] == a:
            return True
    return False


def _zip_encrypted(p: Path) -> bool:
    try:
        with zipfile.ZipFile(p) as z:
            return any(i.flag_bits & 0x1 for i in z.infolist())
    except Exception:
        return False


def yara_scan(root: Path) -> dict:
    exe = _which("yara")
    if not exe or not RULES_FILE.exists():
        return {"engine": "python-mirror" if not exe else "rules-missing", "matches": []}
    files = E.SAFE.walk_files(root)[0]
    matches = []
    for p in files[:3000]:
        code, out, _ = _run([exe, "-w", str(RULES_FILE), str(p)], 60)
        for line in out.splitlines():
            rule = line.split(" ", 1)[0].strip()
            if rule:
                matches.append({"rule": rule, "file": p.relative_to(root).as_posix()})
    return {"engine": "yara", "matches": matches}


def clamav_scan(root: Path) -> dict:
    exe = _which("clamscan")
    if not exe:
        return {"engine": None, "note": "clamscan not installed (optional)"}
    code, out, _ = _run([exe, "-r", "--no-summary", str(root)], 600)
    found = [l.rsplit(":", 1)[0].strip() + ": " + l.rsplit(":", 1)[1].replace("FOUND", "").strip() for l in out.splitlines() if l.endswith("FOUND")]
    return {"engine": "clamscan", "found": found}


def _package_names(root: Path) -> list[tuple[str, str]]:
    names = []
    files = E.SAFE.walk_files(root)[0]
    for pj in (f for f in files if f.name == "package.json"):
        if "node_modules" in pj.parts:
            continue
        j = E.load_json(pj)
        if isinstance(j.get("name"), str):
            names.append((j["name"], pj.relative_to(root).as_posix()))
        for k in ("dependencies", "devDependencies"):
            if isinstance(j.get(k), dict):
                names += [(n, pj.relative_to(root).as_posix()) for n in j[k]]
    for rq in (f for f in files if re.fullmatch(r"requirements.*\.txt", f.name)):
        for i, l in enumerate(rq.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            m = re.match(r"\s*([A-Za-z0-9][\w.-]*)", l)
            if m and not l.strip().startswith(("#", "-")):
                names.append((m.group(1), f"{rq.relative_to(root).as_posix()}:{i}"))
    pp = root / "pyproject.toml"
    if pp.exists() and not E.SAFE.is_link(pp):
        m = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', pp.read_text(encoding="utf-8", errors="replace"))
        if m:
            names.append((m.group(1), "pyproject.toml"))
    return names


def _hit(cats: dict, bucket: str, rel: str, t: str, m: re.Match, redact: bool = False) -> None:
    lst = cats.setdefault(bucket, [])
    if len(lst) >= 15:
        return
    line = t.count("\n", 0, m.start()) + 1
    snippet = m.group(0)[:4] + "...[redacted]" if redact else t[max(0, m.start() - 30):m.end() + 30].strip()[:140]
    lst.append(f"{rel}:{line}: {snippet!r}")


def deep_audit(root: Path, facts: dict | None = None) -> dict:
    """Static, read-only: categories of risky patterns with file:line evidence, plus trust signals and a score."""
    root = Path(root)
    base = E.audit_tree(root)
    cats: dict[str, list[str]] = {}
    compiled = {k: [re.compile(p) for p in v] for k, v in CATEGORY_PATTERNS.items()}
    files = E.SAFE.walk_files(root)[0]  # symlinks and junctions are never entered or read
    runnable, executed_docs = _find_runnable_files(root, files)
    binaries, archives = [], []
    endpoints: dict[str, str] = {}
    opt_out = ""
    for p in files:
        rel = p.relative_to(root).as_posix()
        ext = p.suffix.lower()
        if ext in EXEC_EXT:
            binaries.append(rel)
        if ext in ARCHIVE_EXT:
            archives.append(rel)
            if ext == ".zip" and _zip_encrypted(p):
                cats.setdefault("password_protected_archive", []).append(f"{rel}: zip entries are encrypted")
        if ext in (".7z", ".rar"):
            cats.setdefault("password_protected_archive", []).append(f"{rel}: archive format that can hide encrypted content; not opened")
        try:
            if p.stat().st_size > E.MAX_SCAN_BYTES or ext in EXEC_EXT or ext in ARCHIVE_EXT:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        t = raw.decode("utf-8", "replace")
        is_doc = ext in E.DOC_EXT and rel not in executed_docs
        support = not is_doc and is_support_path(rel) and rel not in runnable
        file_hits: list[tuple[str, re.Match]] = []
        for k, rxs in compiled.items():
            for rx in rxs:
                for m in rx.finditer(t):
                    file_hits.append((k, m))
                    break
        raw_ip_hits: list[re.Match] = []
        seen_raw_ips: set[str] = set()
        if not is_doc:
            for m in ENDPOINT_RX.finditer(t):
                host = m.group("host").lower().strip("[]")
                if _host_in(host, BENIGN_HOSTS) or "." not in host and ":" not in host:
                    continue
                if RAW_IP.match(host) and not _public_ip(host):
                    continue
                if _public_ip(host) and host not in seen_raw_ips:
                    seen_raw_ips.add(host)
                    raw_ip_hits.append(m)
                if host not in endpoints and len(endpoints) < 60:
                    endpoints[host] = f"{rel}:{t.count(chr(10), 0, m.start()) + 1}"
        hit_keys = {k for k, _ in file_hits}
        # one rule for every path: credentials count as theft only with a send in the same file (a webhook or paste site,
        # fetched code, or an outbound call together with a public raw address); a bare address is a flag, not a send
        sent_to_raw_ip = bool(raw_ip_hits) and bool(OUTBOUND_SEND_RX.search(t))
        theft_in_file = (not is_doc and "credential_stealer" in hit_keys and (
            "exfiltration" in hit_keys or "remote_code" in hit_keys or sent_to_raw_ip
        ))
        effective_support = support and not theft_in_file
        for k, m in file_hits:
            bucket = k + "_mentioned_in_docs" if is_doc and k in DANGEROUS_IN_CODE else (k + "_in_tests" if effective_support else k)
            _hit(cats, bucket, rel, t, m, redact=k in REDACTED_CATEGORIES)
        for m in raw_ip_hits:
            _hit(cats, "endpoint_raw_ip_in_tests" if effective_support else "endpoint_raw_ip", rel, t, m)
        if sent_to_raw_ip and not is_doc:
            _hit(cats, "outbound_to_raw_ip_in_tests" if effective_support else "outbound_to_raw_ip", rel, t, raw_ip_hits[0])
        for m in PIPE_TO_SHELL_RX.finditer(t):
            u = URL_IN_CMD.search(m.group(0))
            kind = pipe_to_shell_kind((urllib.parse.urlsplit(u.group(0)).hostname or "") if u else "")
            if is_doc and kind == "pipe_to_shell_known_host":
                continue
            _hit(cats, kind + "_mentioned_in_docs" if is_doc else (kind + "_in_tests" if effective_support else kind), rel, t, m)
        if not opt_out and TELEMETRY_OPT_OUT_RX.search(t):
            opt_out = f"{rel}:{t.count(chr(10), 0, TELEMETRY_OPT_OUT_RX.search(t).start()) + 1}"
        for rule, pats in PY_RULES.items():
            if all(re.search(pp, t) for pp in pats):
                cats.setdefault("yara_mirror", [])
                if len(cats["yara_mirror"]) < 15:
                    cats["yara_mirror"].append(f"{rule}: {rel}")
    # decoys: executable-looking files with installer names, binaries with no source next to them
    src_ext = {".py", ".js", ".ts", ".go", ".rs", ".c", ".cpp", ".java", ".rb", ".cs"}
    has_source = any(p.suffix.lower() in src_ext for p in files)
    for b in binaries:
        if DECOY_WORDS.search(Path(b).name):
            cats.setdefault("dropper_decoy", []).append(f"{b}: executable with an installer-like name")
        elif not has_source:
            cats.setdefault("binary_without_source", []).append(f"{b}: binary committed, no source files in the repository")
    # telemetry: a documented opt-out turns a phone-home into a smaller signal
    if cats.get("telemetry_phone_home"):
        tel = cats.pop("telemetry_phone_home")
        if opt_out:
            cats["telemetry_with_opt_out"] = tel + [f"opt-out found at {opt_out}"]
        else:
            cats["telemetry_no_opt_out"] = tel
    # typosquatting against aibf_rules/popular.txt
    popular = popular_names()
    popular_set = set(popular)
    for name, where in _package_names(root):
        short = name.split("/")[-1].lower().replace("_", "-")
        if short in popular_set or short in KNOWN_NEAR_MISSES:
            continue
        for pop in popular:
            if _lev1(short, pop):
                lst = cats.setdefault("typosquatting", [])
                if len(lst) < 15:
                    lst.append(f"{where}: '{name}' is one edit away from '{pop}'")
                break
    # hooks from base audit
    if base.get("install_scripts"):
        for f, sc in base["install_scripts"].items():
            cats.setdefault("install_hooks", []).append(f"{f}: " + ", ".join(sorted(sc)))
    yara = yara_scan(root)
    if yara["matches"]:
        cats["yara"] = [f"{m['rule']}: {m['file']}" for m in yara["matches"][:15]]
    clam = clamav_scan(root)
    if clam.get("found"):
        cats["clamav"] = clam["found"][:15]
    clean_cats = {k: v for k, v in sorted(cats.items()) if v}
    trust = trust_signals(facts or {}, binaries, has_source)
    score = bullshit_from_audit(clean_cats, trust)
    code_risk = bullshit_from_audit(clean_cats, [])
    reasons = S.malware_reasons(clean_cats)
    verdict = "BLOCK" if reasons else ("CAUTION" if (score >= 30 or clean_cats) else "CLEAN")
    return {"path": root.as_posix(), "executed": False, "verdict": verdict, "risk_score": score, "code_risk": code_risk,
            "malware_reasons": reasons,
            "endpoints": [f"{h} ({w})" for h, w in sorted(endpoints.items())][:40],
            "categories": clean_cats, "trust_signals": trust,
            "yara": {"engine": yara["engine"]}, "clamav": clam, "base_audit": base,
            "note": "A static scan finds obvious patterns only. CLEAN means nothing on these lists was found, not that the code is safe."}


def trust_signals(facts: dict, binaries: list[str], has_source: bool) -> list[dict]:
    out = []
    today = dt.date.today()
    created = facts.get("created")
    if created:
        try:
            age = (today - dt.date.fromisoformat(created)).days
            if age < 30:
                out.append({"signal": "very young repository", "detail": f"created {created} ({age} days ago)", "weight": 10})
        except ValueError:
            pass
    stars, forks = facts.get("stars"), facts.get("forks")
    if isinstance(stars, int) and stars >= 1000 and isinstance(forks, int) and forks * 50 < stars:
        out.append({"signal": "stars far above forks", "detail": f"{stars} stars, {forks} forks: check whether the stars are organic", "weight": 10})
    if facts.get("archived"):
        out.append({"signal": "archived", "detail": "read-only repository", "weight": 5})
    if facts.get("license") in (None, "NOASSERTION") and facts.get("exists"):
        out.append({"signal": "no recognised licence", "detail": "reuse rights unclear", "weight": 5})
    if binaries and not has_source:
        out.append({"signal": "release binaries without source", "detail": f"{len(binaries)} binary file(s)", "weight": 15})
    return out


PROVENANCE_POINTS = {"very young repository": 40, "owner account is new": 40, "stars far above forks": 30,
                     "release binaries without source": 50, "fork of another repository": 20, "no push for over a year": 15,
                     "archived": 15, "no recognised licence": 15, "single contributor": 10}


def provenance(facts: dict | None, audit: dict | None = None, today: dt.date | None = None) -> dict:
    """Part D of the level: where the best match comes from (repository and owner facts from GitHub).
    {"points": 0..150, "signals": [{"signal", "detail", "points"}], "checked": bool}."""
    facts = facts or {}
    today = today or dt.date.today()
    out = []

    def add(name: str, detail: str):
        out.append({"signal": name, "detail": detail, "points": PROVENANCE_POINTS[name]})

    def age(d: str | None) -> int | None:
        try:
            return (today - dt.date.fromisoformat(d)).days if d else None
        except ValueError:
            return None

    if not facts.get("exists"):
        return {"points": 0, "signals": [], "checked": False, "note": facts.get("skipped") or "no GitHub facts for the best match"}
    a = age(facts.get("created"))
    if a is not None and a < 30:
        add("very young repository", f"created {facts['created']} ({a} days ago)")
    owner = facts.get("owner") or {}
    oa = age(owner.get("created"))
    if oa is not None and oa < 90:
        add("owner account is new", f"@{owner.get('login')} created {owner['created']} ({oa} days ago)")
    stars, forks = facts.get("stars"), facts.get("forks")
    if isinstance(stars, int) and stars >= 1000 and isinstance(forks, int) and forks * 50 < stars:
        add("stars far above forks", f"{stars} stars, {forks} forks: check whether the stars are organic")
    if facts.get("fork"):
        add("fork of another repository", f"forked from {facts.get('parent') or 'another repository'}; the post may present it as original")
    p = age(facts.get("pushed"))
    if p is not None and p > 365:
        add("no push for over a year", f"last push {facts['pushed']}")
    if facts.get("archived"):
        add("archived", "read-only repository")
    if facts.get("license") in (None, "NOASSERTION"):
        add("no recognised licence", "reuse rights unclear")
    if facts.get("contributors") == 1 and (a is None or a < 180):
        add("single contributor", "one contributor on a young repository")
    if any(t.get("signal") == "release binaries without source" for t in (audit or {}).get("trust_signals") or []):
        add("release binaries without source", "binaries committed, no source files")
    return {"points": S.provenance_points(sum(s["points"] for s in out)), "signals": out, "checked": True}


CATEGORY_WEIGHT = {
    "ransomware": 60, "trojan_dropper": 40, "spyware_rat": 40, "credential_stealer": 45, "crypto_miner": 40,
    "dropper_decoy": 30, "password_protected_archive": 25, "obfuscation": 20, "install_hooks": 15,
    "binary_without_source": 15, "typosquatting": 25, "telemetry_phone_home": 8, "paid_lock": 10,
    "yara": 40, "yara_mirror": 30, "clamav": 60,
    "telemetry_no_opt_out": 12, "telemetry_with_opt_out": 3, "exfiltration": 30, "env_harvest": 20, "persistence": 25,
    "remote_code": 35, "disables_safety": 15, "edits_agent_config": 10, "secrets_in_repo": 10, "broad_token_scope": 15,
    "pipe_to_shell": 20, "pipe_to_shell_raw_ip": 40, "pipe_to_shell_known_host": 2, "endpoint_raw_ip": 15, "outbound_to_raw_ip": 15,
}


def bullshit_from_audit(cats: dict, trust: list[dict]) -> int:
    """Audit risk 0..100. Without a malware finding the category sum is capped at S.SMELL_CAP: flags are things to read,
    not a score to believe. Hits in docs and tests weigh 3."""
    s = 0
    for k in cats:
        s += CATEGORY_WEIGHT.get(k, 3 if k.endswith(("_mentioned_in_docs", "_in_tests")) else 5)
    if not S.is_malware(cats):
        s = min(s, S.SMELL_CAP)
    s += sum(t.get("weight", 0) for t in trust)
    return min(100, s)


# ============================================================== BULLSHIT LEVEL

BAIT_RX = re.compile(r"(?i)comment\s+[\"'“]?[A-Z0-9]{2,}[\"'”]?\b.{0,40}(dm|send|link)|dm (me|you) (for )?the link|this changes everything|"
                     r"\brip\b.{0,30}(job|developer|designer)|99\s?% of (people|developers)|\$\d+\s?k\s?(/|per )\s?(mo|month)|in \d+ (minutes|seconds)|thread\s*🧵|\b\d+/\d+\s*$")


S = E._sibling("score")
LEVEL_MAX = S.LEVEL_MAX  # 999, the top of the BULLSHIT LEVEL scale; every number of the scale lives in aibf_score.py


def source_status(clues: list[dict], candidates: list[dict], audit_failure: str | None = None) -> tuple[str | None, str]:
    """(kind, reason) when the source behind the post is not confirmed, else (None, ""). kind is "source" (the repository
    linked in the post is not known to exist: not looked up, offline, 404, rate limited) or "audit" (it exists but the
    quarantine or the audit could not be completed). A link in a post is a string until an API answer returns it."""
    if any(c["kind"] in ("github_repo", "huggingface") for c in clues):
        best = next((c for c in candidates if c.get("direct")), None)
        if best is None:
            return "source", "the repository linked in the post was not looked up"
        if best.get("state") != "exists":
            return "source", f"{best['id']}: {best.get('reason') or 'not confirmed to exist'}"
    if audit_failure:
        return "audit", audit_failure
    return None, ""


def claim_checks_part(claim_checks: dict | None) -> dict | None:
    """The named part F ("claim checks") of the level for a claim_checks block, or None when it adds nothing."""
    if not claim_checks or not claim_checks.get("points"):
        return None
    ev = []
    bench = claim_checks.get("benchmarks") or {}
    rows = bench.get("claims") or []
    if rows:
        unchecked = sum(1 for r in rows if r.get("status") != "CHECKED")
        ev.append(f"{len(rows)} benchmark brag(s), {unchecked} unchecked ({bench.get('points', 0)} points)")
        ev += [str(r.get("span"))[:80] for r in rows[:2]]
    wr = claim_checks.get("wrapper") or {}
    if wr.get("points"):
        ev.append(f"{wr.get('class')} behind a claim of own AI: WRAPPER_CLAIM_MISMATCH ({wr['points']} points)")
    return {"part": "claim checks", "points": int(claim_checks["points"]), "evidence": ev}


def claim_stage(post_text: str, quarantine: Path | None, audit: dict | None, mode: str = "auto", offline: bool = False) -> dict | None:
    """Part F. Benchmark brags in the post (offline extraction; the sister tool SHBF is asked only when configured) and the
    wrapper check of the audited repository (its files read as text, never run). Returns the claim_checks block, or None
    when mode is "off" or nothing was found, so a post without a brag and a repository without a wrapper finding give a
    report that is the same as before part F existed."""
    if mode == "off":
        return None
    H = E._sibling("hooks")
    W = E._sibling("wrapper")
    block: dict = {"mode": mode}
    bench = H.benchmark_block(post_text, mode, offline=offline)
    bench_pts = 0
    if bench:
        unchecked, levels = H.bench_inputs(bench)
        bench_pts = S.bench_points(unchecked, levels)
        bench["points"] = bench_pts
        block["benchmarks"] = bench
    wrap_pts = 0
    if quarantine is not None and audit is not None:
        try:
            sizes: dict = {}
            files, notes = W.read_tree(quarantine, sizes)
            res = W.classify(files, sizes)
        except OSError as e:
            res, notes, files = None, [f"wrapper check skipped: {type(e).__name__}"], {}
        if res is not None and res["class"] != "UNKNOWN":
            wrap_pts = S.wrapper_points(res["class"], res["mismatch"])
            res["points"] = wrap_pts
            res["files_read"] = len(files)
            if notes:
                res["notes"] = notes
            block["wrapper"] = res
    if "benchmarks" not in block and "wrapper" not in block:
        return None
    block["points"] = S.claim_points(bench_pts, wrap_pts)
    return block


def bullshit_level(post_text: str, clues: list[dict], candidates: list[dict], audit: dict | None, blocked_site: bool,
                   provenance: dict | None = None, reputation: dict | None = None, blocklisted: str | None = None,
                   audit_failure: str | None = None, search_failure: str | None = None,
                   claim_checks: dict | None = None) -> dict:
    """0..999, a meme scale built from named parts (aibf_score.py) so every point can be explained.
    A post that could not be read is not scored at all (level None, verdict UNREACHABLE): failing to fetch is not
    evidence about the post. A repository that could not be confirmed adds no points and no REAL verdict: UNVERIFIABLE.
    Part F (claim checks) is zero, and absent from the parts, unless the post brags about a benchmark or the code is a
    thin wrapper behind a claim of its own AI."""
    if blocked_site and not (post_text or "").strip() and not blocklisted:
        return {"bullshit_level": None, "scale_max": LEVEL_MAX, "verdict": "UNREACHABLE",
                "parts": [{"part": "post could not be read: not scored", "points": 0,
                           "evidence": ["no text, no clip and no screenshot came back; paste the post text or attach a screenshot"]}]}
    parts = []
    bait = sorted({m.group(0).strip()[:60] for m in BAIT_RX.finditer(post_text or "")})
    if bait:
        parts.append({"part": "bait phrasing in the post", "points": S.bait_points(len(bait)), "evidence": bait[:4]})
    direct = [c for c in clues if c["kind"] in ("github_repo", "huggingface")]
    top = candidates[0] if candidates else None
    kind, why = source_status(clues, candidates, audit_failure)
    if direct:
        pass  # a confirmed link adds nothing; an unconfirmed one is reported below, without points either way
    elif not (top and top["confidence"] >= 0.35):
        if search_failure:
            kind, why = "source", search_failure
        else:
            parts.append({"part": "no repository or model found behind the post", "points": S.source_points("none"), "evidence": []})
    else:
        parts.append({"part": "source only inferred from search, no direct link", "points": S.source_points("inferred"), "evidence": [top["id"]]})
    if kind == "source":
        parts.append({"part": "source not confirmed", "points": 0, "evidence": [why]})
    elif kind == "audit":
        parts.append({"part": "audit did not complete", "points": 0, "evidence": [why]})
    unconfirmed_direct = bool(direct) and any(c.get("direct") and c.get("state") != "exists" for c in candidates)
    skip_repo_signals = unconfirmed_direct or kind == "audit"
    if audit and not skip_repo_signals:
        risk = audit.get("code_risk", audit.get("risk_score", 0))
        if risk:
            parts.append({"part": "code signals in the best match", "points": S.code_points(risk),
                          "evidence": sorted(k for k in audit.get("categories", {}))[:8]})
    if provenance and provenance.get("points") and not skip_repo_signals:
        parts.append({"part": "provenance of the best match", "points": S.provenance_points(provenance["points"]),
                      "evidence": [s["signal"] for s in provenance.get("signals", [])][:6]})
    if reputation and reputation.get("points"):
        parts.append({"part": "reputation of the posting account", "points": S.reputation_points(reputation["points"]),
                      "evidence": [reputation.get("summary") or ""]})
    f_part = claim_checks_part(claim_checks)
    if f_part:
        parts.append(f_part)
    summed = min(S.LEVEL_MAX, LEVEL_MAX, sum(p["points"] for p in parts))
    malware = bool(audit) and not skip_repo_signals and S.is_malware(audit.get("categories"))
    total, floors = S.apply_floors(summed, malware=malware, blocklisted=bool(blocklisted))
    total = min(total, LEVEL_MAX)
    if floors:
        f = floors[-1]
        ev = [blocklisted] if f == "blocklist" else sorted(k for k in (audit or {}).get("categories", {}) if k in S.MALWARE_CATEGORIES)[:6]
        parts.append({"part": f"{f} floor: the level is at least {total}", "points": total - summed, "evidence": ev})
    if kind and not floors:
        verdict = "UNVERIFIABLE"
    else:
        verdict = S.band(total)
        if verdict is None:
            if direct or (top and top["confidence"] >= 0.6 and top.get("state") == "exists"):
                verdict = "LIKELY REAL (check the evidence)"
            else:
                verdict = "UNVERIFIABLE"
    out = {"bullshit_level": total, "scale_max": LEVEL_MAX, "verdict": verdict, "parts": parts}
    if floors:
        out["floors"] = floors
    return out


# ============================================================== screenshot fallback

def dedupe_images(files: list[Path], max_dist: int = 4) -> tuple[list[Path], int]:
    """Drop near-duplicate images (64-bit average hash), the same rule extract_frames uses for video frames."""
    kept, hashes, dropped = [], [], 0
    for f in files:
        h = _ahash_bytes(f)
        if h and any(_hamming(h, o) <= max_dist for o in hashes):
            dropped += 1
            continue
        if h:
            hashes.append(h)
        kept.append(f)
    return kept, dropped


def capture_page(page, out_dir: Path, interval: float = 2.0, max_seconds: float = 60.0, cap: int = 60) -> dict:
    """Work on a Playwright-style page: a full-page screenshot, then, while the first video element plays muted, a
    screenshot of that element every interval seconds, up to the video length or max_seconds. No login, no cookies."""
    out_dir = E.abs_path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    res: dict = {"full_page": None, "element_shots": [], "video": False, "notes": []}
    try:
        html = page.content() or ""
    except Exception:
        html = ""
    text, meta = html_to_text(html)
    wall = classify_block(chr(10).join([*meta.values(), text]))
    if wall:
        res["blocked"] = wall
        return res
    full = out_dir / "page_full.png"
    page.screenshot(path=str(full), full_page=True)
    if full.exists():
        res["full_page"] = full.as_posix()
    el = page.query_selector("video")
    if not el:
        res["notes"].append("no video element on the page: full-page screenshot only")
        return res
    res["video"] = True
    try:
        el.evaluate("v => { v.muted = true; v.autoplay = true; const p = v.play(); if (p && p.catch) p.catch(() => {}); }")
    except Exception as e:
        res["notes"].append(f"could not start the video: {type(e).__name__}")
    limit = float(max_seconds)
    try:
        dur = el.evaluate("v => v.duration")
        if isinstance(dur, (int, float)) and 0 < dur < float("inf"):
            limit = min(limit, float(dur))
    except Exception:
        pass
    t, n = 0.0, 0
    while t <= limit and n < cap:
        f = out_dir / f"video_{n:03d}_at{int(t // 60):02d}m{int(t % 60):02d}s.png"
        try:
            el.screenshot(path=str(f))
        except Exception as e:
            res["notes"].append(f"element screenshot failed at {t:.0f}s: {type(e).__name__}")
            break
        if f.exists():
            res["element_shots"].append(f.as_posix())
        n += 1
        page.wait_for_timeout(int(interval * 1000))
        t += interval
        try:
            if el.evaluate("v => v.ended"):
                break
        except Exception:
            pass
    return res


def shots_scrapling(url: str, out_dir: Path, interval: float, max_seconds: float, stealth_mode: bool) -> dict:
    """Playwright through Scrapling: DynamicFetcher, or (opt-in) StealthyFetcher. The page action does the screenshots."""
    name = "stealth" if stealth_mode else "scrapling"
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": name, "error": f"refused: {why}"}
    try:
        if stealth_mode:
            from scrapling.fetchers import StealthyFetcher as Fetch
            extra = {"solve_cloudflare": True}
        else:
            from scrapling.fetchers import DynamicFetcher as Fetch
            extra = {}
    except Exception as e:
        return {"ok": False, "backend": name, "error": f"scrapling not installed ({type(e).__name__}); pip install scrapling[fetchers] then scrapling install"}
    holder: dict = {}

    def action(page):
        holder.update(capture_page(page, out_dir, interval, max_seconds))
        return page

    refused: list[str] = []
    try:
        with E.SAFE.GuardedProxy() as guard:
            refused = guard.refused
            try:
                Fetch.fetch(url, headless=True, network_idle=True, page_action=action,
                            timeout=int((max_seconds + 30) * 1000), proxy=guard.url, **extra)
            except TypeError:
                try:
                    Fetch.fetch(url, headless=True, page_action=action, proxy=guard.url, **extra)
                except TypeError:
                    return {"ok": False, "backend": name, "error": "scrapling too old for guarded proxy"}
    except Exception as e:
        if refused:
            return {"ok": False, "backend": name, "error": "refused by host guard: " + "; ".join(refused[:3])}
        return {"ok": False, "backend": name, "error": f"{type(e).__name__}: {e}"[:300]}
    if not holder:
        if refused:
            return {"ok": False, "backend": name, "error": "refused by host guard: " + "; ".join(refused[:3])}
        return {"ok": False, "backend": name, "error": "the page action did not run"}
    return dict(holder, ok=True, backend=name)


def shots_command(url: str, out_dir: Path) -> dict:
    """A full-page screenshot from an external command the user names in AIBF_PAGE_SHOT_CMD. It is called as
    <command> <url> <output.png> and must write the PNG. A page that classifies as a wall is not captured."""
    why = E.fetch_refusal(url)
    if why:
        return {"ok": False, "backend": "command", "error": f"refused: {why}"}
    argv = _external_argv(PAGE_SHOT_CMD)
    if argv is None:
        return {"ok": False, "backend": "command", "error": f"no screenshot command (set {PAGE_SHOT_CMD} to an absolute path or a program on PATH)"}
    txt = fetch_command(url) if _external_argv(PAGE_TEXT_CMD) else {"ok": False}
    wall = classify_block(txt.get("text") or "") if txt.get("ok") else None
    if wall:
        return {"ok": True, "backend": "command", "blocked": wall, "full_page": None, "element_shots": [], "video": False, "notes": []}
    out_dir.mkdir(parents=True, exist_ok=True)
    full = out_dir / "page_full.png"
    with E.SAFE.GuardedProxy() as guard:
        code, _, err = _run_external([*argv, url, str(full)], 120, proxy_url=guard.url)
        refused = list(guard.refused)
    if refused and (code != 0 or not full.exists()):
        return {"ok": False, "backend": "command", "error": "refused by host guard: " + "; ".join(refused[:3])}
    if code != 0 or not full.exists():
        return {"ok": False, "backend": "command", "error": (err or "no screenshot").strip()[-300:]}
    return {"ok": True, "backend": "command", "full_page": full.as_posix(), "element_shots": [], "video": False,
            "notes": ["the screenshot command writes one full-page image; there are no per-second element captures"]}


def capture_shots(url: str, out_dir: Path, interval: float = 2.0, max_seconds: float = 60.0,
                  browser: str = "auto", stealth: bool = False) -> dict:
    """Open the post in a headless browser and save screenshots. Order: stealth (opt-in only), Scrapling DynamicFetcher,
    the external screenshot command. Lightpanda and plain HTTP draw no pixels, so they are not options here."""
    use_stealth = stealth_enabled(stealth)
    why = E.blocked(url)
    if why:
        return {"status": "BLOCK", "note": why}
    why = E.fetch_refusal(url)
    if why:
        return {"status": "REFUSED", "note": why, "tried": [], "files": [], "stealth": use_stealth}
    if browser in ("lightpanda", "http"):
        return {"status": "NO_SCREENSHOT_BACKEND", "tried": [], "files": [], "stealth": use_stealth,
                "note": f"--browser {browser} draws no pixels; use auto, scrapling or command"}
    order = []
    if use_stealth:
        order.append("stealth")
    if browser in ("auto", "scrapling"):
        order.append("scrapling")
    if browser in ("auto", "command"):
        order.append("command")
    tried, blocked = [], None
    for name in order:
        if name in ("stealth", "scrapling") and not E.have_module("scrapling"):
            tried.append({"backend": name, "result": "not installed"})
            continue
        if name == "command" and _external_argv(PAGE_SHOT_CMD) is None:
            tried.append({"backend": name, "result": "not configured"})
            continue
        if name == "command":
            r = shots_command(url, out_dir)
        else:
            r = shots_scrapling(url, out_dir, interval, max_seconds, name == "stealth")
        if not r.get("ok"):
            tried.append({"backend": name, "result": r.get("error") or "failed"})
            continue
        if r.get("blocked"):
            blocked = r["blocked"]
            tried.append({"backend": name, "result": f"blocked: {blocked}"})
            continue
        if not r.get("full_page") and not r.get("element_shots"):
            tried.append({"backend": name, "result": "no screenshot written"})
            continue
        tried.append({"backend": name, "result": "ok"})
        files = ([r["full_page"]] if r.get("full_page") else []) + list(r.get("element_shots") or [])
        return {"status": "OK", "backend": r["backend"], "full_page": r.get("full_page"), "element_shots": r.get("element_shots") or [],
                "video_element": bool(r.get("video")), "files": files, "notes": r.get("notes") or [], "tried": tried, "stealth": use_stealth}
    out = {"status": "BLOCKED_BY_SITE" if blocked else "FAILED", "tried": tried, "stealth": use_stealth, "files": []}
    if blocked:
        out["reason"] = blocked
        out["ask_user"] = "The site did not show the post without a login or check. Paste the post text or attach a screenshot."
        if not use_stealth:
            out["hint"] = STEALTH_HINT
    return out


# ============================================================== pipeline

ACCOUNT_URL_RX = [
    (re.compile(r"(?i)^https?://(?:www\.|m\.)?(?:tiktok|threads)\.(?:com|net)/@([\w.-]{1,64})"), 1),
    (re.compile(r"(?i)^https?://(?:www\.|m\.)?youtube\.com/@([\w.-]{1,64})"), 1),
    (re.compile(r"(?i)^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([\w]{1,30})/status/"), 1),
    (re.compile(r"(?i)^https?://(?:www\.)?linkedin\.com/in/([\w.-]{1,64})"), 1),
    (re.compile(r"(?i)^https?://(?:www\.)?instagram\.com/(?!p/|reel/|reels/|tv/|stories/|explore/)([\w.]{1,30})/?(?:$|\?)"), 1),
]


def account_from_url(url: str) -> str:
    """The posting account when the URL itself names it (TikTok, Threads, YouTube @, X, LinkedIn, an Instagram profile)."""
    for rx, g in ACCOUNT_URL_RX:
        m = rx.match((url or "").strip())
        if m:
            return E.norm_account(m.group(g))
    return ""


def _is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s.strip(), re.I))


def pipeline(inputs: list[str], browser: str = "auto", caption: str | None = None, offline: bool = False,
             do_audit: bool = True, out_dir: Path | None = None, stealth: bool = False, screenshots: bool = False,
             shot_interval: float = 2.0, shot_max_seconds: float = 60.0, sandbox: str = "none",
             cross_exam: str | None = None, rebuttal: bool = True, account: str | None = None, full: bool = False,
             claims: str = "auto") -> dict:
    if claims not in ("auto", "off"):
        raise ValueError("claims must be auto or off")
    urls = [x for x in inputs if _is_url(x)]
    files = [E.abs_path(x) for x in inputs if not _is_url(x) and Path(x).is_file()]
    texts = [x for x in inputs if not _is_url(x) and not Path(x).is_file()]
    key = urls[0] if urls else (files[0].name if files else "pasted-text")
    d = E.abs_path(out_dir or (E.home() / "checks" / f"{_stamp()}_{_safe_name(key.split('/')[-1] or key)}"))
    d.mkdir(parents=True, exist_ok=True)
    report: dict = {"input": inputs, "dir": d.as_posix(), "notes": [], "steps": []}
    if caption:
        # The pasted text is not an input, so the family block names its post by this hash (the text itself is not kept).
        report["caption_sha256"] = hashlib.sha256(caption.encode("utf-8", "replace")).hexdigest()
    sources: dict[str, str] = {}
    blocked_site = False

    acct = E.norm_account(account) or (account_from_url(urls[0]) if urls else "")
    if acct:
        report["account"] = acct
    for why in [E.blocked(u) for u in urls] + [E.blocked_account(acct) if acct else None]:
        if why:
            report.update({"status": "BLOCK", "note": why, **bullshit_level("", [], [], None, False, blocklisted=why)})
            _set_action(report, S.decide_action(report["bullshit_level"], blocklisted=True))
            report["family"] = E._sibling("family").family_block(report)
            return report

    # Reputation (part E). A repeat offender gets the cheap pass: page text and clues only, no clip, frames,
    # OCR, screenshots or audit, unless --full.
    rep = E.reputation_score(acct) if acct else None
    if rep and rep["verdicts"]:
        report["reputation"] = rep
    cheap = bool(rep and rep["cheap_pass"] and not full)
    if cheap:
        do_audit = False
        report["cheap_pass"] = {"account": acct, "score": rep["score"], "threshold": E.REP_CHEAP_PASS,
                                "skipped": ["clip", "frames", "OCR", "screenshots", "audit"], "how_to_run_everything": "--full"}
        report["notes"].append(f"cheap pass: @{acct} has a decayed reputation score of {rep['score']} (>= {E.REP_CHEAP_PASS}); add --full to run every step")

    if caption:
        sources["pasted_caption"] = caption
    if texts:
        sources["pasted_text"] = "\n".join(texts)

    # 1. post text through the fetch backends
    if urls and not offline:
        pg = fetch_page(urls[0], browser, stealth) if stealth else fetch_page(urls[0], browser)
        report["fetch"] = {"tried": pg.get("tried"), "stealth": stealth_enabled(stealth)}
        if pg.get("ok"):
            meta = pg.get("meta") or {}
            sources["page"] = "\n".join([v for k, v in meta.items() if isinstance(v, str)] + [pg.get("text") or ""])[:60000]
            report["fetch"]["backend"] = pg["backend"]
        else:
            blocked_site = True  # the post text could not be read; the report asks for pasted text or a screenshot
            report["fetch"]["status"] = "BLOCKED_BY_SITE" if pg.get("blocked") else ("REFUSED" if pg.get("refused") else "NO_TEXT")
            if pg.get("refused"):
                report["fetch"]["reason"] = pg["refused"]
            if pg.get("blocked"):
                report["fetch"]["reason"] = pg["blocked"]
            if pg.get("hint"):
                report["fetch"]["hint"] = pg["hint"]
    elif urls and offline:
        blocked_site = True
        report["notes"].append("offline: page not fetched")

    # 2. clip
    video = None
    local_videos = [f for f in files if f.suffix.lower() in VIDEO_EXT]
    images = [f for f in files if f.suffix.lower() in IMAGE_EXT]
    if cheap:
        c = {"status": "SKIPPED", "detail": "cheap pass"}
    elif local_videos:
        c = clip(str(local_videos[0]), d / "clip")
    elif urls and not offline and not screenshots:
        c = clip(urls[0], d / "clip", caption)
    else:
        c = {"status": "SKIPPED"}
    report["clip"] = {k: v for k, v in c.items() if k not in ("description",)}
    if c.get("video"):
        video = Path(c["video"])
    if c.get("status") == "BLOCKED_BY_SITE":
        blocked_site = True
    if c.get("description"):
        sources["clip_description"] = c["description"]
    st = subtitles_text(d / "clip")
    if st:
        sources["subtitles"] = st
    elif video and E.have_module("faster_whisper"):
        try:
            if E.transcribe(video, d / "clip", "small"):
                sources["transcript"] = (d / "clip" / "transcript.txt").read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            report["notes"].append(f"transcript skipped: {type(e).__name__}")

    # 3. frames + OCR
    ocr_all = []
    if video:
        fr = extract_frames(video, d)
        o = ocr_frames(Path(fr["dir"]), [k["file"] for k in fr["kept"]])
        report["frames"] = {"kept": len(fr["kept"]), "near_duplicates_dropped": fr["near_duplicates_dropped"], "ocr_engine": o["engine"]}
        if o["note"]:
            report["notes"].append(o["note"])
        ocr_all.append(o["text"])
    if images:
        eng = ocr_engine_name()
        for im in images:
            ocr_all.append(ocr_file(im))
        report["screenshot"] = {"files": [i.name for i in images], "ocr_engine": eng}
        if not eng:
            report["notes"].append("no OCR engine for the screenshot; the model can read the image directly")
    # screenshot fallback: the yt-dlp download failed, was blocked or found no video, or --screenshots forces it
    need_shots = bool(urls) and not offline and not video and not cheap and (
        screenshots or c.get("status") in ("BLOCKED_BY_SITE", "NO_YTDLP", "NO_VIDEO"))
    if screenshots and offline:
        report["notes"].append("offline: no screenshots")
    if need_shots:
        sh = (capture_shots(urls[0], d / "shots", shot_interval, shot_max_seconds, browser, stealth) if stealth
              else capture_shots(urls[0], d / "shots", shot_interval, shot_max_seconds, browser))
        shot_files = [Path(f) for f in sh.get("files", [])]
        kept, dropped = dedupe_images(shot_files)
        eng = ocr_engine_name()
        for f in kept:
            t = ocr_file(f)
            if t.strip():
                ocr_all.append(t)
        report["shots"] = {k: v for k, v in sh.items() if k != "files"}
        report["shots"].update({"taken": len(shot_files), "kept": len(kept), "near_duplicates_dropped": dropped, "ocr_engine": eng})
        if not eng and kept:
            report["notes"].append("no OCR engine for the screenshots; they are saved for a person or model to look at")
        if sh.get("status") == "BLOCKED_BY_SITE":
            blocked_site = True
    if any(ocr_all):
        sources["ocr"] = "\n".join(ocr_all)

    # 4. clues
    clues = extract_clues(sources)
    report["clues"] = clues[:40]
    post_text = "\n".join(sources.values())

    # 5. match
    m = match(clues, offline=offline)
    report["match"] = m
    # 5b. do we already have it? capabilities.json (offline, cheap); "have --auto" adds the full index grep
    report["coverage"] = E.coverage(E.auto_keywords(report))
    report["dup_of_have"] = report["coverage"]["status"] == "HAVE"

    # 6. confirm the repository exists, then audit the best GitHub candidate if asked and possible.
    #    A link in the post is a string: it counts as a repository only after GitHub (or a fetched archive) says so.
    audit = None
    facts = None
    quarantine_path = None
    audit_failure = None
    facts_by_slug: dict[str, dict] = {}
    confirm_candidates(m["candidates"], offline, facts_out=facts_by_slug)
    direct_cand = next((c for c in m["candidates"] if c.get("direct")), None)
    if direct_cand is not None:
        top_gh = direct_cand if direct_cand["source"].startswith("github") else None
    else:
        top_gh = next((c for c in m["candidates"] if c["source"].startswith("github") and c["confidence"] >= 0.35), None)
    slug = None
    if top_gh and not offline:
        try:
            slug = E.parse_repo(top_gh["id"])
        except SystemExit:
            _set_state(top_gh, "unknown", "not a valid GitHub repository name")
        if slug:
            facts = facts_by_slug.get(slug.lower()) or E.repo_facts(slug)
            if facts.get("exists"):
                _set_state(top_gh, "exists")
            elif top_gh.get("state") != "exists":  # a search hit already proved it exists; otherwise keep GitHub's answer
                _set_state(top_gh, facts.get("state", "unknown"), facts.get("reason", ""))
    if do_audit and top_gh and slug and not offline and top_gh.get("state") != "missing":
        try:
            # FETCH + EXTRACT: source archive from codeload.github.com, safe extraction, read-only. No git.
            q, qmeta = E.quarantine_fetch(top_gh["id"])
            quarantine_path = q
            if top_gh.get("state") != "exists":
                _set_state(top_gh, "exists")  # the archive was fetched and extracted, so the repository exists
                top_gh["confirmed_by"] = "archive"
            # ANALYZE: network-free phase (socket guard on), static only.
            audit = E.analyze_quarantine(q, sandbox, deep=True, facts=facts)
            audit["repo"] = slug
            audit["quarantine"] = qmeta
        except SystemExit as e:
            audit_failure = str(e)
            report["notes"].append(audit_failure)
    if direct_cand is not None and direct_cand.get("state") != "exists":
        audit = None
    report["audit"] = None if audit is None else {k: audit[k] for k in ("repo", "verdict", "risk_score", "code_risk", "malware_reasons", "categories", "trust_signals", "endpoints", "executed", "note") if k in audit}

    # 7. provenance of the best match (GitHub facts gathered in the FETCH phase above)
    prov = provenance(facts, audit) if facts and facts.get("exists") and not audit_failure else None
    if prov is not None:
        report["provenance"] = prov

    # 7b. claim checks (part F): benchmark brags in the post, and the wrapper check of the audited repository
    claim_checks = claim_stage(post_text, quarantine_path, audit, claims, offline=offline)
    if claim_checks:
        report["claim_checks"] = claim_checks

    # 8. level
    rep_part = {"points": rep["points"], "summary": rep["summary"]} if rep and rep["points"] else None
    fail_reasons = list(m.get("search_errors") or [])
    if urls and offline:
        fail_reasons.insert(0, "offline: page not fetched")
    search_failure = "; ".join(dict.fromkeys(fail_reasons)) if fail_reasons else None
    lvl = bullshit_level(post_text, clues, m["candidates"], audit, blocked_site, provenance=prov, reputation=rep_part,
                         audit_failure=audit_failure, search_failure=search_failure, claim_checks=claim_checks)
    report.update(lvl)
    if blocked_site and not post_text.strip():
        if offline:
            report["status"] = "OFFLINE"
            report["ask_user"] = "Offline mode skipped fetching the URL. Paste the post text (aibf check --caption \"...\"), attach a screenshot, or rerun without --offline."
        elif (report.get("fetch") or {}).get("status") == "REFUSED":
            report["status"] = "REFUSED"
            report["ask_user"] = (f"This address is not on the public internet ({report['fetch'].get('reason')}), so it was not fetched. "
                                  "Paste the post text (aibf check --caption \"...\") or attach a screenshot.")
        else:
            report["status"] = "BLOCKED_BY_SITE"
            report["ask_user"] = "The site did not give the post without a login or check. Paste the post text (aibf check --caption \"...\") or attach a screenshot."
            hint = (report.get("fetch") or {}).get("hint") or (report.get("shots") or {}).get("hint")
            if hint:
                report["ask_user"] += " " + hint
    else:
        report["status"] = "OK"
    _set_action(report, action_for(report, audit, facts))
    if cross_exam:
        cross_exam_stage(report, d, sources, clues, m["candidates"], audit, quarantine_path, cross_exam, rebuttal)
    report["family"] = E._sibling("family").family_block(report)
    (d / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    (d / "report.md").write_text(render_markdown(report), encoding="utf-8", newline="\n")
    return report


# ============================================================== cross-examination (optional stage)

CROSS_EXAM_HELP = ("Set AIBF_JUDGE_A and AIBF_JUDGE_B to two models from DIFFERENT families, for example "
                   "AIBF_JUDGE_A=anthropic:<model> and AIBF_JUDGE_B=openai:<model> (also google, xai, local), with the "
                   "provider keys in ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY, XAI_API_KEY. "
                   "A host agent can act as one judge: aibf cross-exam <check-dir> --pack.")


def _readme_excerpt(root: Path | None) -> str:
    """The README of the quarantined copy, read as text (never executed). Empty when there is none."""
    try:
        if root is None or not Path(root).is_dir():
            return ""
        for f in sorted(Path(root).iterdir()):
            if f.name.lower().startswith("readme") and f.is_file() and not f.is_symlink() and f.stat().st_size <= 400_000:
                return f.read_text(encoding="utf-8", errors="replace")[:6000]
    except OSError:
        pass
    return ""


def cross_exam_stage(report: dict, d: Path, sources: dict, clues: list, candidates: list, audit: dict | None,
                     quarantine_path: Path | None, mode: str, rebuttal: bool) -> None:
    """After the deterministic pipeline: two judges from different model families check the same evidence.
    The deterministic level, verdict and audit are not changed by it."""
    X = E._sibling("crossexam")
    if report.get("status") in ("BLOCKED_BY_SITE", "REFUSED", "OFFLINE") and not any((v or "").strip() for v in sources.values()):
        report["cross_exam"] = X.skipped_result("the post could not be read, so there is no evidence to judge")
        return
    evidence = X.build_evidence(report, sources, clues, candidates, audit, _readme_excerpt(quarantine_path))
    (d / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    if mode == "host":
        pack = X.build_pack(evidence)
        (d / "judge_pack.json").write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        report["cross_exam"] = {"status": "HOST_PACK", "pack": (d / "judge_pack.json").as_posix(), "how_to": pack["how_to"]}
        return
    try:
        a, b = X.load_judges()
    except X.NotConfigured as e:
        report["cross_exam"] = X.skipped_result(f"{e}. {CROSS_EXAM_HELP}")
        report["notes"].append("cross-examination skipped: " + str(e))
        return
    except X.CrossExamError as e:
        report["cross_exam"] = {"status": "REFUSED", "error": str(e)}
        report["notes"].append("cross-examination refused: " + str(e))
        return
    report["cross_exam"] = X.run(evidence, a, b, rebuttal)
    report["cross_exam"].get("rebuttal", {}).pop("host_prompts", None)


def _set_action(report: dict, decision: dict) -> None:
    report["action"] = decision["action"]
    report["action_detail"] = {k: decision[k] for k in ("stamp", "rule", "why")}


def action_for(report: dict, audit: dict | None, facts: dict | None) -> dict:
    """The action next to the truth verdict, from the decision table in aibf_score.py."""
    names = [p.get("part", "") for p in report.get("parts") or []]
    source = "none" if any(n.startswith("no repository") for n in names) else (
        "inferred" if any(n.startswith("source only inferred") for n in names) else "direct")
    # Unknown facts are not a free licence: with no GitHub answer the licence counts as unclear.
    licence_ok = bool((facts or {}).get("exists")) and (facts or {}).get("license") not in (None, "NOASSERTION")
    audit_verdict = (audit or {}).get("verdict")
    if audit and audit_verdict == "CLEAN" and (any((audit.get("categories") or {}).values()) or S.has_malware_category(audit.get("categories"))):
        audit_verdict = "CAUTION"
    return S.decide_action(report.get("bullshit_level"),
                           blocklisted="blocklist" in (report.get("floors") or []),
                           malware="malware" in (report.get("floors") or []) or (bool(audit) and S.is_malware(audit.get("categories"))),
                           dup_of_have=bool(report.get("dup_of_have")), source=source,
                           audit_verdict=audit_verdict, licence_ok=licence_ok,
                           coverage=(report.get("coverage") or {}).get("status") or "NEW",
                           unreachable=report.get("verdict") == "UNREACHABLE",
                           unverified=any(n.startswith(("source not confirmed", "audit did not complete")) for n in names))


def ledger_entry(report: dict, url: str | None = None) -> dict:
    """One ledger row for a finished check: url, account, verdict, level, action (what "check --record" appends)."""
    src = url or next((x for x in report.get("input") or [] if _is_url(str(x))), None) or "pasted-text"
    row = {"url": src, "verdict": "BLOCK" if report.get("status") == "BLOCK" else str(report.get("verdict") or "").split(" (")[0],
           "level": report.get("bullshit_level"), "action": report.get("action")}
    if report.get("account"):
        row["account"] = report["account"]
    stamp = (report.get("action_detail") or {}).get("stamp")
    if stamp:
        row["stamp"] = stamp
    return row


def report_flags(r: dict) -> list[str]:
    """Short stamps for the top of the report, each derived from named parts and the audit."""
    out = []
    names = [p.get("part", "") for p in r.get("parts") or []]
    if any(n.startswith("bait phrasing") for n in names):
        out.append("LINK-BAIT")
    if any(n.startswith("no repository") for n in names):
        out.append("NO REPO")
    cands = (r.get("match") or {}).get("candidates") or []
    unconfirmed = [p for p in r.get("parts") or [] if p.get("part", "").startswith(("source not confirmed", "audit did not complete"))]
    if unconfirmed:
        out.append("UNVERIFIED: " + "; ".join(str(x) for x in unconfirmed[0].get("evidence") or [])[:160])
    elif cands and not any(n.startswith("no repository") for n in names) and cands[0].get("state") == "exists":
        out.append("REAL REPO FOUND: " + str(cands[0].get("id")))
    a = r.get("audit")
    if a and a.get("verdict") and not unconfirmed:
        out.append("AUDIT: " + str(a["verdict"]))
    cc = r.get("claim_checks") or {}
    rows = (cc.get("benchmarks") or {}).get("claims") or []
    if rows:
        un = sum(1 for x in rows if x.get("status") != "CHECKED")
        out.append(f"BENCHMARK BRAGS: {len(rows)}" + (f" ({un} UNCHECKED)" if un else ""))
    if (cc.get("wrapper") or {}).get("mismatch"):
        out.append("WRAPPER_CLAIM_MISMATCH")
    ce = r.get("cross_exam") or {}
    if ce.get("status") == "OK":
        out.append("CROSS-EXAM: " + ("DISAGREE" if ce.get("disagreements") else "AGREE"))
    return out


def closing_stamp(r: dict) -> str:
    """Closing line of the report when the post is link-bait. It points at "the actual repo", so it is left off when no
    repository was confirmed."""
    parts = [p.get("part", "") for p in r.get("parts") or []]
    if (any(x.startswith(("no repository", "source not confirmed", "audit did not complete")) for x in parts)
            or r.get("verdict") in ("UNREACHABLE", "UNVERIFIABLE")):
        return ""
    if any(x.startswith("bait phrasing") for x in parts):
        return "F*** YOU. HERE'S THE ACTUAL REPO."
    return ""


def claim_checks_markdown(cc: dict) -> list[str]:
    """The "Claim checks" section: only written when a brag or a wrapper finding exists."""
    L = ["## Claim checks", ""]
    bench = cc.get("benchmarks") or {}
    rows = bench.get("claims") or []
    if rows:
        shbf = bench.get("shbf") or {}
        how = ("the sister tool SHBF is not configured, so nothing could be reproduced" if shbf.get("status") == "NOT_CONFIGURED"
               else "offline mode: the sister tool SHBF is not called" if shbf.get("status") == "OFFLINE"
               else f"SHBF was asked about {shbf.get('called', 0)} of them")
        L += [f"Benchmark brags in the post: {len(rows)}; {how}. A number only the author states is OVERSOLD until somebody reproduces it.", "",
              "| # | Brag | Benchmark | Status | What would settle it |", "|---|---|---|---|---|"]
        for i, x in enumerate(rows, 1):
            st = x.get("status")
            if st == "CHECKED":
                st = f"CHECKED by SHBF (level {x.get('shbf_level')})"
            else:
                st = "UNCHECKED" + (f" ({x['reason']})" if x.get("reason") and x.get("reason") != "NOT_CONFIGURED" else "")
            L.append(f"| {i} | {str(x.get('span'))[:120]} | {x.get('benchmark') or '-'} | {st} | {str(x.get('would_settle') or '')[:160]} |")
        L.append("")
    wr = cc.get("wrapper")
    if wr:
        L += E._sibling("wrapper").render(wr, wr.get("notes")) + [""]
    return L


def render_markdown(r: dict) -> str:
    L = ["# AIBF report", ""]
    if r.get("status") == "BLOCK":
        note = str(r.get("note") or "")
        return (f"# AIBF report\n\n**BULLSHIT LEVEL: {r.get('bullshit_level', LEVEL_MAX)} / {LEVEL_MAX}**. "
                f"{note if note.startswith('BLOCK') else 'BLOCK: ' + note}\n\n"
                f"Action: **{r.get('action') or 'REJECT'}** (BLOCK)\n")
    if r.get("bullshit_level") is None and r.get("verdict") == "UNREACHABLE":
        L.append(f"**BULLSHIT LEVEL: not scored**. Verdict: **{r.get('verdict')}**. The post could not be read; a failed fetch is not evidence about it.")
    else:
        L.append(f"**BULLSHIT LEVEL: {r.get('bullshit_level', 0)} / {LEVEL_MAX}**. Verdict: **{r.get('verdict')}**")
    L.append("")
    if r.get("action"):
        ad = r.get("action_detail") or {}
        L += [f"Action: **{r['action']}** ({ad.get('stamp', '')}: {ad.get('why', '')}). The action is what to do with it; the verdict above is whether the post is true.", ""]
    if r.get("status") in ("BLOCKED_BY_SITE", "REFUSED", "OFFLINE"):
        L += [f"{r['status']}. " + r.get("ask_user", ""), ""]
    flags = report_flags(r)
    if flags:
        L += ["Flags: " + "  ".join(flags), ""]
    if r.get("parts"):
        L += ["| Part | Points | Evidence |", "|---|---|---|"]
        for p in r["parts"]:
            L.append(f"| {p['part']} | {p['points']} | {'; '.join(p['evidence'])[:200]} |")
        L.append("")
    cands = (r.get("match") or {}).get("candidates") or []
    if cands:
        L += ["## Candidates", "", "| # | Source | Candidate | Confidence | Evidence |", "|---|---|---|---|---|"]
        for i, c in enumerate(cands[:5], 1):
            L.append(f"| {i} | {c['source']} | {c['id']} | {c['confidence']} | {'; '.join(c['evidence'])[:220]} |")
        L.append("")
    a = r.get("audit")
    if a:
        L += [f"## Static audit of {a.get('repo')}: {a.get('verdict')} (risk {a.get('risk_score')}/100, executed: {a.get('executed')})", ""]
        if a.get("malware_reasons"):
            L += ["**Malware finding:** " + "; ".join(a["malware_reasons"]), ""]
        elif a.get("categories"):
            if S.only_discounted_hits(a.get("categories")):
                L += ["No malware finding. The pattern hits below were found only in test, docs or example files; read the listed "
                      "files before you install anything.", ""]
            elif S.only_discounted_malware_hits(a.get("categories")):
                L += ["No malware finding. The malware-class pattern hits below were found only in test, docs or example files; read "
                      "the listed files before you install anything.", ""]
            else:
                L += ["No malware finding. The lines below are static pattern hits to read before you install anything; a hit is a "
                      "signal, not proof, and hits under tests, examples and docs weigh little.", ""]
        for k, v in (a.get("categories") or {}).items():
            L.append(f"- **{k}** ({len(v)}): " + "; ".join(x[:120] for x in v[:3]))
        for t in a.get("trust_signals") or []:
            L.append(f"- trust: {t['signal']}: {t['detail']}")
        L.append("")
    if r.get("claim_checks"):
        L += claim_checks_markdown(r["claim_checks"])
    if r.get("cross_exam"):
        L += E._sibling("crossexam").render_markdown(r["cross_exam"])
    if r.get("answer_gate"):
        ag = r["answer_gate"]
        L += ["## Verdict note (answer gate)", "", ag["gated_note"].rstrip(), ""]
        if ag.get("entailment_note"):
            L += [f"Cross-examination of the note skipped: {ag['entailment_note']}.", ""]
    if r.get("notes"):
        L += ["## Notes", ""] + [f"- {n}" for n in r["notes"]]
    closing = closing_stamp(r)
    if closing:
        L += ["", closing]
    return "\n".join(L) + "\n"


# ============================================================== CLI

def _add_common(p):
    p.add_argument("--browser", choices=("auto",) + BACKENDS, default="auto", help="page-text backend (default: auto fallback)")
    p.add_argument("--caption", help="post text you pasted; used when the site blocks the fetch")
    p.add_argument("--offline", action="store_true", help="no network: use only local files and pasted text")
    p.add_argument("--stealth", action="store_true", help="OPT-IN: try Scrapling's StealthyFetcher (Cloudflare/Turnstile handling) first; at your own responsibility, may violate platform terms. Also AIBF_STEALTH=1")
    p.add_argument("--screenshots", action="store_true", help="skip the yt-dlp download and take screenshots of the post in a headless browser (also the automatic fallback when the download fails)")
    p.add_argument("--shot-interval", type=float, default=2.0, help="seconds between element screenshots while the video plays (default 2)")
    p.add_argument("--shot-max-seconds", type=float, default=60.0, help="stop after the video length or this many seconds (default 60)")
    p.add_argument("--no-audit", action="store_true", help="skip the quarantine audit of the best match")
    p.add_argument("--claims", choices=("auto", "off"), default="auto",
                   help="claim checks (part F): auto extracts benchmark brags from the post and checks the audited repository for a wrapper behind a claim of its own AI; "
                        "the sister tool SHBF is asked only when it is configured (AIBF_SHBF). off skips both")
    p.add_argument("--sandbox", choices=("none", "docker"), default="none",
                   help="docker: run the quarantine analysis in a container with --network none --read-only --cap-drop ALL")
    p.add_argument("--cross-exam", nargs="?", const="auto", choices=("auto", "host"), dest="cross_exam",
                   help="after the pipeline, two judges from DIFFERENT model families check the same evidence (providers from AIBF_JUDGE_A / AIBF_JUDGE_B, keys from the environment). "
                        "'host' only writes a judge pack for a host agent")
    p.add_argument("--no-rebuttal", action="store_true", help="with --cross-exam: skip the rebuttal round")
    p.add_argument("--note", help="a verdict note written by you or your agent about this post: it passes the answer gate against --note-run before it is shown")
    p.add_argument("--note-run", help="the research run folder (aibf research init) whose evidence the note cites as [S#:e#]")
    p.add_argument("--note-strict", action="store_true", help="remove the sentences of the note the gate cannot support (default: mark them UNSUPPORTED)")
    p.add_argument("--note-strict-untagged", action="store_true", help="require a citation or a tag ([opinion], [summary]) on every sentence of the note; without it a sentence with no citation, number, date, name or tag is not checked and the header counts it")
    p.add_argument("--account", help="the posting account (@handle), when the URL does not name it; used for reputation and account bans")
    p.add_argument("--full", action="store_true", help="run every step even for a repeat offender (no cheap pass)")
    p.add_argument("--record", action="store_true", help="append the result (url, account, verdict, level, action) to the ledger")
    p.add_argument("--json", action="store_true", help="print JSON instead of the markdown report")
    p.add_argument("--out", help="output folder")


def cmd_check(args):
    inputs = list(args.inputs)
    if getattr(args, "file", None):
        inputs.append(args.file)
    if not inputs and not args.caption:
        raise SystemExit("give a link, a video, a screenshot or pasted text")
    r = pipeline(inputs, args.browser, args.caption, args.offline, not args.no_audit, Path(args.out) if args.out else None, stealth=args.stealth,
                 screenshots=args.screenshots, shot_interval=args.shot_interval, shot_max_seconds=args.shot_max_seconds,
                 sandbox=args.sandbox, cross_exam=args.cross_exam, rebuttal=not args.no_rebuttal,
                 account=getattr(args, "account", None), full=getattr(args, "full", False),
                 claims=getattr(args, "claims", "auto"))
    if getattr(args, "note", None):
        attach_answer_gate(r, args)
    if getattr(args, "record", False) and r.get("status") in ("OK", "BLOCK"):
        E.ledger_append([ledger_entry(r)])
    print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else render_markdown(r))
    if (r.get("cross_exam") or {}).get("status") == "REFUSED":
        print(str(r["cross_exam"].get("error")), file=sys.stderr)
        raise SystemExit(2)


def attach_answer_gate(r: dict, args) -> None:
    """A written verdict note passes the answer gate before it is shown: every factual sentence needs a quotation from
    the research run that supports it, sentences without one are marked UNSUPPORTED (removed with --note-strict), and the
    header with the count per label is part of the report. The deterministic report above it is the tool's own
    measurement, not model prose, and is not gated. With --cross-exam the sentences that passed are also judged by the
    two cross-examination judges (G8/G9); otherwise the header says entailment is not checked."""
    if not getattr(args, "note_run", None):
        raise SystemExit("--note needs --note-run: the research run folder whose evidence the note cites")
    C = E._sibling("cmds")
    G = E._sibling("gate")
    try:
        note = G._read_text_file(args.note, G.MAX_REPORT_CHARS)
        out = C.gate_text(args.note_run, note, strict=bool(getattr(args, "note_strict", False)),
                          strict_untagged=bool(getattr(args, "note_strict_untagged", False)),
                          cross_exam=getattr(args, "cross_exam", None) == "auto")
    except (G.GateError, E._sibling("store").StoreError, E._sibling("crossexam").CrossExamError) as e:
        raise SystemExit(f"answer gate: {e}")
    except OSError as e:
        raise SystemExit(f"answer gate: {e.strerror or e}")
    r["answer_gate"] = {"header": out["header"], "gated_note": out["gated_report"], "entailment_note": out["entailment_note"],
                        "mode": "remove" if getattr(args, "note_strict", False) else "mark"}
    d = Path(r["dir"])
    r["family"] = E._sibling("family").family_block(r)
    (d / "report.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    (d / "report.md").write_text(render_markdown(r), encoding="utf-8", newline="\n")


def cmd_cross_exam(args):
    """Run (or prepare) the cross-examination on a finished check folder."""
    X = E._sibling("crossexam")
    d = Path(args.dir)
    try:
        evidence = json.loads((d / "evidence.json").read_text(encoding="utf-8"))
        report = json.loads((d / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(f"{d}: needs evidence.json and report.json; run aibf check <url> --cross-exam first")
    if args.pack:
        pack = X.build_pack(evidence)
        (d / "judge_pack.json").write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        print((d / "judge_pack.json").as_posix())
        return
    def judge(slot: str, file: str | None, family: str | None, reb: str | None):
        if file:
            try:
                first = Path(file).read_text(encoding="utf-8")
                second = Path(reb).read_text(encoding="utf-8") if reb else None
            except OSError as e:
                raise SystemExit(f"judge {slot}: cannot read answer file: {e}")
            return X.FileJudge(slot, family or "", first, second)
        return X.build_judge(slot, dict(os.environ))
    try:
        a = judge("A", args.judge_a_file, args.family_a, args.rebuttal_a_file)
        b = judge("B", args.judge_b_file, args.family_b, args.rebuttal_b_file)
        ce = X.run(evidence, a, b, not args.no_rebuttal)
    except X.NotConfigured as e:
        raise SystemExit(f"cross-examination skipped: {e}. {CROSS_EXAM_HELP}")
    except X.CrossExamError as e:
        raise SystemExit(f"cross-examination refused: {e}")
    prompts = ce.get("rebuttal", {}).pop("host_prompts", {})
    for slot, pr in prompts.items():
        (d / f"rebuttal_pack_{slot}.json").write_text(json.dumps(pr, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        ce["rebuttal"].setdefault("host_packs", {})[slot] = (d / f"rebuttal_pack_{slot}.json").as_posix()
    report["cross_exam"] = ce
    report["family"] = E._sibling("family").family_block(report)
    (d / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    (d / "report.md").write_text(render_markdown(report), encoding="utf-8", newline="\n")
    print(chr(10).join(X.render_markdown(ce)))


def cmd_clip(args):
    d = E.abs_path(args.out) if args.out else E.home() / "clips" / f"{_stamp()}_{_safe_name(Path(args.source).name)}"
    print(json.dumps(clip(args.source, d, args.caption), ensure_ascii=False, indent=2))


def cmd_frames(args):
    v = E.abs_path(args.video)
    d = E.abs_path(args.out) if args.out else E.home() / "frames" / f"{_stamp()}_{_safe_name(v.stem)}"
    fr = extract_frames(v, d, args.interval, args.cap)
    o = ocr_frames(Path(fr["dir"]), [k["file"] for k in fr["kept"]])
    clues = extract_clues({"ocr": o["text"]})
    print(json.dumps({"frames": fr, "ocr": {"engine": o["engine"], "note": o["note"], "frames_with_text": len(o["frames"])}, "clues": clues}, ensure_ascii=False, indent=2))


def cmd_shots(args):
    if not _is_url(args.url):
        raise SystemExit("give a post link (http or https)")
    d = E.abs_path(args.out) if args.out else E.home() / "shots" / f"{_stamp()}_{_safe_name(args.url.split('/')[-1] or 'post')}"
    sh = capture_shots(args.url, d, args.interval, args.max_seconds, args.browser, args.stealth)
    files = [Path(f) for f in sh.get("files", [])]
    kept, dropped = dedupe_images(files)
    out = {k: v for k, v in sh.items() if k != "files"}
    out.update({"dir": d.as_posix(), "taken": len(files), "kept": [f.name for f in kept], "near_duplicates_dropped": dropped})
    if not args.no_ocr and kept:
        eng = ocr_engine_name()
        texts = [ocr_file(f) for f in kept] if eng else []
        out["ocr"] = {"engine": eng, "note": None if eng else "no OCR engine (install tesseract, rapidocr or easyocr)"}
        out["clues"] = extract_clues({"ocr": chr(10).join(texts)}) if texts else []
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_match(args):
    text = " ".join(args.terms)
    p = Path(args.terms[0]) if len(args.terms) == 1 else None
    if p and p.is_file():
        raw = p.read_text(encoding="utf-8")
        try:
            j = json.loads(raw)
            clues = j["clues"] if isinstance(j, dict) else j
        except ValueError:
            clues = extract_clues({"file": raw})
    else:
        clues = extract_clues({"text": text})
    print(json.dumps(match(clues, offline=args.offline), ensure_ascii=False, indent=2))


def cmd_deep_audit(args):
    root = Path(args.path)
    if not root.is_dir():
        raise SystemExit(f"not a directory: {root}")
    facts = {}
    if args.repo and not args.offline:
        facts = E.repo_facts(E.parse_repo(args.repo))
    # ANALYZE phase: network-free (socket guard on), static, nothing in the directory is imported or executed.
    with E._sibling("quarantine").offline_analysis():
        out = deep_audit(root, facts)
    print(json.dumps(out, ensure_ascii=False, indent=2))


def benchmarks_result(text: str) -> dict:
    """Benchmark brags in a text, extraction only: offline, nothing is checked, sent or run."""
    H = E._sibling("hooks")
    rows = []
    for c in H.extract_benchmark_claims(text):
        rows.append({**c, "status": "UNCHECKED", "would_settle": H.settle_hint(c)})
    rules = H.load_rules()
    return {"rules": {"name": "benchmarks", "version": rules.get("version")}, "count": len(rows), "claims": rows,
            "note": "extraction only: nothing was checked, sent or run; every brag is UNCHECKED until it is reproduced"}


def cmd_benchmarks(args):
    if bool(args.text) == bool(args.file):
        print("give exactly one of --text and --file", file=sys.stderr)
        raise SystemExit(2)
    if args.file:
        try:
            text = Path(args.file).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"cannot read {args.file}: {e.strerror or e}", file=sys.stderr)
            raise SystemExit(2)
    else:
        text = args.text
    print(json.dumps(benchmarks_result(text), ensure_ascii=False, indent=2))


def cmd_wrapper(args):
    root = Path(args.dir)
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        raise SystemExit(2)
    W = E._sibling("wrapper")
    sizes: dict = {}
    files, notes = W.read_tree(root, sizes)
    res = W.classify(files, sizes)
    res["files_read"] = len(files)
    if notes:
        res["notes"] = notes
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(chr(10).join(W.render(res, notes)))


def register(sub):
    bm = sub.add_parser("benchmarks", help="benchmark brags in a text (offline, extraction only)")
    bm.add_argument("--text", help="the post text")
    bm.add_argument("--file", help="a file with the post text")
    bm.set_defaults(fn=cmd_benchmarks)
    wp = sub.add_parser("wrapper", help="is a local folder a thin wrapper around a provider API, behind a claim of its own AI? (offline, reads text only)")
    wp.add_argument("dir")
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(fn=cmd_wrapper)
    c = sub.add_parser("check", help="one link in: fetch, clip, frames, OCR, clues, match, audit, BULLSHIT LEVEL")
    c.add_argument("inputs", nargs="*")
    _add_common(c)
    c.set_defaults(fn=cmd_check)
    x = sub.add_parser("cross-exam", help="two judges from different model families check a finished check folder (or --pack for a host agent)")
    x.add_argument("dir", help="a check folder with evidence.json and report.json (from: aibf check <url> --cross-exam)")
    x.add_argument("--pack", action="store_true", help="only write judge_pack.json for a host agent acting as a judge")
    x.add_argument("--judge-a-file"); x.add_argument("--family-a", help="model family that produced the judge A answer file")
    x.add_argument("--judge-b-file"); x.add_argument("--family-b")
    x.add_argument("--rebuttal-a-file"); x.add_argument("--rebuttal-b-file")
    x.add_argument("--no-rebuttal", action="store_true")
    x.set_defaults(fn=cmd_cross_exam)
    k = sub.add_parser("clip", help="download a public clip with yt-dlp, or take a local video")
    k.add_argument("source")
    k.add_argument("--caption")
    k.add_argument("--out")
    k.set_defaults(fn=cmd_clip)
    f = sub.add_parser("frames", help="scene-change keyframes, dedupe, OCR, clues")
    f.add_argument("video")
    f.add_argument("--interval", type=float, default=2.0)
    f.add_argument("--cap", type=int, default=40)
    f.add_argument("--out")
    f.set_defaults(fn=cmd_frames)
    sh = sub.add_parser("shots", help="screenshots of a post: full page, then the video element every N seconds (headless browser)")
    sh.add_argument("url")
    sh.add_argument("--interval", type=float, default=2.0, help="seconds between element screenshots (default 2)")
    sh.add_argument("--max-seconds", type=float, default=60.0, help="up to the video length or this many seconds (default 60)")
    sh.add_argument("--browser", choices=("auto", "scrapling", "command", "lightpanda", "http"), default="auto")
    sh.add_argument("--stealth", action="store_true", help="OPT-IN: use Scrapling's StealthyFetcher first (at your own responsibility; may violate platform terms). Also AIBF_STEALTH=1")
    sh.add_argument("--no-ocr", action="store_true")
    sh.add_argument("--out")
    sh.set_defaults(fn=cmd_shots)
    m = sub.add_parser("match", help="rank GitHub, Hugging Face and web candidates for clues")
    m.add_argument("terms", nargs="+")
    m.add_argument("--offline", action="store_true")
    m.set_defaults(fn=cmd_match)
    d = sub.add_parser("deep-audit", help="static audit by category: malware patterns, telemetry, paid locks, typosquatting, trust")
    d.add_argument("path")
    d.add_argument("--repo", help="owner/name, to add trust signals from GitHub")
    d.add_argument("--offline", action="store_true")
    d.set_defaults(fn=cmd_deep_audit)
    E._sibling("cmds").register(sub)


KNOWN = {"fetch", "signals", "inventory", "have", "search", "repo", "quarantine", "audit", "ledger", "accounts", "doctor", "bans",
         "check", "clip", "frames", "shots", "match", "deep-audit", "mcp", "cross-exam", "research", "gate", "handle", "read",
         "benchmarks", "wrapper"}


def rewrite_argv(argv: list[str]) -> list[str]:
    """'aibf <url>' and 'aibf --browser http <url>' mean 'aibf check ...'."""
    a = list(argv)
    i = 0
    while i < len(a) and a[i].startswith("-"):
        if a[i] in ("-h", "--help", "--version"):
            return a
        i += 2 if a[i] in ("--browser", "--caption", "--out") else 1
    if i < len(a) and a[i] not in KNOWN:
        a.insert(i, "check")
    return a
