"""aibf_netfetch - a small reference fetcher for aibf_handles and aibf_reach (stdlib only).

The two modules never open a socket themselves: they call an injected
``http_get(url, method="GET", headers=None) -> response``. Each repo passes its own
SSRF-guarded fetcher. This file is the reference implementation of that contract, used by the
command lines when the caller injects nothing, and by the hand-run rule checks. A repo that already
has a guarded fetcher should keep using its own and ignore this file.

The contract of a fetcher
    http_get(url, method="GET", headers=None) -> object with
        .status     int, final HTTP status
        .headers    mapping of response headers (names case-insensitive)
        .body       bytes (at most the fetcher's own cap)
        .url        final URL after redirects
        .truncated  bool, True when the body was cut at the cap
    It raises FetchError (or a subclass) on a transport failure and Refused when its address guard
    refuses a destination (a private address, a refused redirect hop). Refused is final.

What this reference fetcher guarantees
  * http and https only, ports 80 and 443 only, no credentials in the URL;
  * every resolved address must be globally routable (loopback, private, link-local, carrier-grade
    NAT 100.64/10, multicast, reserved, and IPv4 embedded in IPv4-mapped, NAT64 and 6to4 IPv6 are
    judged by the embedded IPv4); the socket connects to the address that was checked, so DNS cannot
    change between check and connect; every redirect hop goes through the same check;
  * proxy environment variables are ignored, no cookie jar, caller-supplied Cookie, Authorization and
    Proxy-Authorization headers are dropped;
  * response size is capped (compressed and decompressed), redirects are capped, timeouts apply;
  * only GET and HEAD.
"""
from __future__ import annotations

import http.client
import importlib.util
import ipaddress
import socket
import ssl
import sys
import time
import urllib.parse
import zlib
from pathlib import Path
from dataclasses import dataclass, field

__all__ = ["FetchError", "Refused", "Response", "make_fetcher", "address_problem", "url_problem"]

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_BYTES = 2_000_000
DEFAULT_MAX_REDIRECTS = 5
ALLOWED_METHODS = ("GET", "HEAD")
DEFAULT_USER_AGENT = "aibf-netfetch (read-only fetcher of public pages; AIBF, ai-influencer-bullshit-firewall)"
DROPPED_HEADERS = ("cookie", "authorization", "proxy-authorization", "host", "content-length")



class FetchError(Exception):
    """A transport failure. ``code`` is one of TIMEOUT, DNS, CONNECT, TLS, TOO_MANY_REDIRECTS, BAD_RESPONSE."""

    def __init__(self, message: str, code: str = "CONNECT"):
        super().__init__(message)
        self.code = code


class Refused(FetchError):
    """The address guard refused the destination. Final: never read it as 'no answer'."""

    def __init__(self, message: str):
        super().__init__(message, "REFUSED_BY_GUARD")


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes
    url: str
    truncated: bool = False
    redirects: list = field(default_factory=list)


def _safety():
    """The address policy lives in aibf_safety.py, once. This module adds only the contract (the response object,
    GET and HEAD, dropped headers, body caps) around it."""
    mod = sys.modules.get("aibf_safety")
    if mod is None:
        path = Path(__file__).with_name("aibf_safety.py")
        spec = importlib.util.spec_from_file_location("aibf_safety", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["aibf_safety"] = mod
        spec.loader.exec_module(mod)
    return mod


def address_problem(addr: str) -> str | None:
    """Why an address must not be contacted, or None when it is globally routable (aibf_safety.address_problem)."""
    return _safety().address_problem(addr)


def url_problem(url: str) -> str | None:
    """String-level checks only (no DNS), as aibf_safety.url_syntax_problem."""
    return _safety().url_syntax_problem(url)


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(f"DNS failure for {host}: {exc}", "DNS") from None
    except UnicodeError:
        raise FetchError("host name cannot be encoded", "DNS") from None
    out: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in out:
            out.append(addr)
    return out


def _open(scheme: str, host: str, ip: str, port: int, timeout: float):
    """One connection to an already-checked address. SNI and Host stay the original host name."""
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())

        def connect(conn=conn):
            sock = socket.create_connection((ip, port), conn.timeout)
            conn.sock = conn._context.wrap_socket(sock, server_hostname=host)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

        def connect(conn=conn):
            conn.sock = socket.create_connection((ip, port), conn.timeout)
    conn.connect = connect
    return conn


def _decode_body(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
    enc = (encoding or "").lower().strip()
    if enc in ("", "identity"):
        return raw[:max_bytes], len(raw) > max_bytes
    if enc in ("gzip", "x-gzip", "deflate"):
        wbits = 16 + zlib.MAX_WBITS if "gzip" in enc else zlib.MAX_WBITS
        try:
            d = zlib.decompressobj(wbits)
            out = d.decompress(raw, max_bytes + 1)
        except zlib.error:
            raise FetchError("undecodable compressed body", "BAD_RESPONSE") from None
        return out[:max_bytes], len(out) > max_bytes or bool(d.unconsumed_tail)
    raise FetchError(f"unsupported content-encoding {enc!r}", "BAD_RESPONSE")


def make_fetcher(*, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES,
                 max_redirects: int = DEFAULT_MAX_REDIRECTS, resolver=None, opener=None):
    """Build an ``http_get`` function. ``resolver`` and ``opener`` exist for tests."""
    resolve = resolver or _resolve
    open_conn = opener or _open

    def http_get(url: str, method: str = "GET", headers: dict | None = None) -> Response:
        method = (method or "GET").upper()
        if method not in ALLOWED_METHODS:
            raise Refused(f"method {method} is not allowed (GET and HEAD only)")
        hdrs = {k: str(v) for k, v in (headers or {}).items() if k.lower() not in DROPPED_HEADERS}
        if not any(k.lower() == "user-agent" for k in hdrs):
            hdrs["User-Agent"] = DEFAULT_USER_AGENT          # no caller can forget it: some sites refuse a request without one
        hdrs.setdefault("Accept-Encoding", "gzip")
        hdrs.setdefault("Connection", "close")
        current, chain = url, []
        for _hop in range(max_redirects + 1):
            why = url_problem(current)
            if why:
                raise Refused(why)
            p = urllib.parse.urlsplit(current)
            host = p.hostname.encode("idna").decode("ascii") if not p.hostname.isascii() else p.hostname
            port = p.port or (443 if p.scheme == "https" else 80)
            try:                                  # an IP literal is judged as written, without asking DNS
                addrs = [str(ipaddress.ip_address(host))]
            except ValueError:
                addrs = resolve(host, port)
            if not addrs:
                raise FetchError(f"no address for {host}", "DNS")
            for a in addrs:                       # every resolved address must be public
                bad = address_problem(a)
                if bad:
                    raise Refused(f"{host}: {bad}")
            path = urllib.parse.quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")   # non-ASCII must not reach http.client raw
            if p.query:
                path += "?" + urllib.parse.quote(p.query, safe="%:@!$&'()*+,;=-._~/?")
            conn, last_err = None, None
            for a in addrs:
                try:
                    conn = open_conn(p.scheme, host, a, port, timeout)
                    conn.request(method, path, headers=hdrs)
                    resp = conn.getresponse()
                    break
                except socket.timeout:
                    last_err = FetchError(f"timeout contacting {host}", "TIMEOUT")
                except ssl.SSLError as exc:
                    last_err = FetchError(f"TLS failure for {host}: {str(exc)[:80]}", "TLS")
                except (OSError, http.client.HTTPException) as exc:
                    last_err = FetchError(f"{type(exc).__name__} contacting {host}: {str(exc)[:80]}", "CONNECT")
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
            else:
                raise last_err or FetchError(f"could not connect to {host}", "CONNECT")
            try:
                status = resp.status
                rh = {}
                for k, v in resp.getheaders():
                    k = k.lower()
                    rh[k] = f"{rh[k]}, {v}" if k in rh else v
                if status in (301, 302, 303, 307, 308) and rh.get("location"):
                    nxt = urllib.parse.urljoin(current, rh["location"])
                    if p.scheme == "https" and urllib.parse.urlsplit(nxt).scheme.lower() == "http":
                        raise Refused("refusing https-to-http redirect downgrade")
                    chain.append(current)
                    current = nxt
                    continue
                raw = b"" if method == "HEAD" else resp.read(max_bytes + 1)
            except FetchError:
                raise                                 # a refusal (for example the https-to-http downgrade) keeps its type and message
            except socket.timeout:
                raise FetchError(f"timeout reading {host}", "TIMEOUT") from None
            except (OSError, http.client.HTTPException) as exc:
                raise FetchError(f"{type(exc).__name__} reading {host}: {str(exc)[:80]}", "CONNECT") from None
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            body, cut = _decode_body(raw[:max_bytes + 1], rh.get("content-encoding", ""), max_bytes)
            return Response(status, rh, body, current, cut or len(raw) > max_bytes, chain)
        raise FetchError("too many redirects", "TOO_MANY_REDIRECTS")

    return http_get
