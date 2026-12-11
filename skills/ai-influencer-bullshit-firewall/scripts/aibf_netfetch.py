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
  * response size is capped (compressed and decompressed), redirects are capped, timeouts apply: the connect and read
    timeouts of one socket, and ONE overall deadline for the whole call that also covers the name lookup, every connect
    and every redirect hop, and ends a status line, headers or a body that are sent a few bytes at a time (a caller that
    has already spent part of a larger deadline passes ``deadline=`` with what is left; it can only shorten the call), and
    at most 8 name lookups may wait at once (a lookup cannot be stopped, only abandoned);
  * only GET and HEAD.
``make_fetcher(...)`` returns the fetcher; ``fetcher.nofollow`` is a sibling that applies the same guards but returns a
redirect answer as it is instead of following it, for a caller that decides about every hop itself (robots.txt per hop).
"""
from __future__ import annotations

import http.client
import importlib.util
import ipaddress
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import zlib
from pathlib import Path
from dataclasses import dataclass, field

__all__ = ["FetchError", "Refused", "BadUrl", "Response", "make_fetcher", "address_problem", "url_problem"]

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_BYTES = 2_000_000
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_DEADLINE = 60.0
MAX_ADDRESSES_TRIED = 3          # of the checked addresses of one host, so many black-holed records cannot stretch one hop
MAX_LOOKUPS_IN_FLIGHT = 8        # name lookups that may be waiting at once (a lookup cannot be stopped, only abandoned)
_LOOKUPS = threading.BoundedSemaphore(MAX_LOOKUPS_IN_FLIGHT)
CHUNK = 65536
ALLOWED_METHODS = ("GET", "HEAD")
_DESTINATION_REASONS = ("non-public ", "port ")   # the url_problem texts about where a URL points; every other text is about its syntax
DEFAULT_USER_AGENT = "aibf-netfetch (read-only fetcher of public pages; AIBF, ai-influencer-bullshit-firewall)"
DROPPED_HEADERS = ("cookie", "authorization", "proxy-authorization", "host", "content-length")



class FetchError(Exception):
    """A transport failure. ``code`` is one of TIMEOUT, DNS, CONNECT, TLS, TOO_MANY_REDIRECTS, BAD_RESPONSE, BAD_INPUT.
    ``nxdomain`` is True only for a DNS answer that says the name does not exist (not for a timeout or a temporary failure)."""

    nxdomain = False

    def __init__(self, message: str, code: str = "CONNECT"):
        super().__init__(message)
        self.code = code


class Refused(FetchError):
    """The address guard refused the destination. Final: never read it as 'no answer'."""

    def __init__(self, message: str):
        super().__init__(message, "REFUSED_BY_GUARD")


class BadUrl(FetchError):
    """The address is not a usable http or https URL (syntax, scheme, credentials, a host name that cannot be encoded). The caller's
    input is wrong; it is not a refusal of a destination."""

    def __init__(self, message: str):
        super().__init__(message, "BAD_INPUT")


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


def _ascii_host(host: str) -> str:
    """The IDNA form of a host name; a name that cannot be encoded is a bad URL."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        raise BadUrl("the host name cannot be encoded") from None


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        err = FetchError(f"DNS failure for {host}: {exc}", "DNS")
        err.nxdomain = exc.errno == socket.EAI_NONAME          # only "this name does not exist"; a temporary failure is not that
        raise err from None
    except UnicodeError:
        raise BadUrl("the host name cannot be encoded") from None
    out: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in out:
            out.append(addr)
    return out


def _resolve_within(resolve, host: str, port: int, seconds: float) -> list[str]:
    """Run the name lookup with a time limit: getaddrinfo itself has none. A lookup that does not answer in time is
    abandoned (its helper thread ends whenever the system call returns) and reported as a timeout."""
    box: dict = {}
    if not _LOOKUPS.acquire(blocking=False):          # too many abandoned lookups are still waiting: refuse instead of piling up threads
        raise FetchError(f"too many name lookups are waiting for an answer; the lookup for {host} was not started", "TIMEOUT")

    def work():
        try:
            box["ok"] = resolve(host, port)
        except BaseException as exc:        # noqa: BLE001 - handed to the caller below
            box["err"] = exc
        finally:
            _LOOKUPS.release()
    try:
        t = threading.Thread(target=work, daemon=True)
        t.start()
    except BaseException:
        _LOOKUPS.release()
        raise
    t.join(max(0.05, seconds))
    if t.is_alive():
        raise FetchError(f"the name lookup for {host} did not answer within the overall deadline", "TIMEOUT")
    if "err" in box:
        raise box["err"]
    return box["ok"]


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


def _socket_of(conn):
    """The socket of a connection. http.client forgets it (``conn.sock`` is None) as soon as it has read the headers of an answer that
    ends with the connection, but the answer's file still reads from it; ``_aibf_sock`` is the one noted after the request was sent."""
    return getattr(conn, "sock", None) or getattr(conn, "_aibf_sock", None)


def _arm(conn, seconds: float):
    """A timer that cuts the connection when the overall deadline is reached. The socket timeouts bound each single read, but a
    peer that sends one byte just inside them keeps the status line or the headers coming for as long as it likes; closing the
    socket from here ends that read at the deadline whatever the peer does. ``timer.fired`` tells the reader afterwards that the
    end of the data it saw was this cut and not the peer's."""
    fired = threading.Event()

    def fire():
        fired.set()
        sock = _socket_of(conn)
        if sock is None:
            return
        for cut in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                cut()
            except OSError:
                pass
    t = threading.Timer(max(0.001, seconds), fire)
    t.daemon = True
    t.fired = fired
    t.start()
    return t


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


def _read_body(resp, conn, max_bytes: int, deadline_at: float, clock, timeout: float, host: str, timer=None) -> bytes:
    """Read at most max_bytes + 1 bytes, one socket read at a time, each limited by what is left of the overall deadline. An end of
    data that the deadline cut (the timer closed the socket) is a timeout, never a complete body."""
    step = getattr(resp, "read1", None) or resp.read
    chunks, total = [], 0
    while total <= max_bytes:
        left = deadline_at - clock()
        if left <= 0:
            raise FetchError(f"overall deadline reached while reading {host}", "TIMEOUT")
        sock = _socket_of(conn)
        if sock is not None:
            try:
                sock.settimeout(max(0.001, min(timeout, left)))
            except OSError:
                pass
        chunk = step(min(CHUNK, max_bytes + 1 - total))
        if not chunk:
            if timer is not None and timer.fired.is_set():
                raise FetchError(f"overall deadline reached while reading {host}", "TIMEOUT")
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def make_fetcher(*, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES,
                 max_redirects: int = DEFAULT_MAX_REDIRECTS, follow_redirects: bool = True,
                 deadline: float = DEFAULT_DEADLINE, clock=time.monotonic, resolver=None, opener=None):
    """Build an ``http_get`` function. ``resolver``, ``opener`` and ``clock`` exist for tests. ``deadline`` is the one
    limit for a whole call (lookup, connects, redirect hops, body). With ``follow_redirects=False`` a 3xx answer is returned
    as it is and the caller walks the chain and checks every hop itself. The returned function carries ``.nofollow``, the
    same fetcher without redirect following."""
    resolve = resolver or _resolve
    open_conn = opener or _open
    deadline_default = deadline

    def http_get(url: str, method: str = "GET", headers: dict | None = None, deadline: float | None = None) -> Response:
        """``deadline`` (seconds) is what the caller has left for this call; it can only shorten the fetcher's own limit."""
        method = (method or "GET").upper()
        if method not in ALLOWED_METHODS:
            raise Refused(f"method {method} is not allowed (GET and HEAD only)")
        hdrs = {k: str(v) for k, v in (headers or {}).items() if k.lower() not in DROPPED_HEADERS}
        if not any(k.lower() == "user-agent" for k in hdrs):
            hdrs["User-Agent"] = DEFAULT_USER_AGENT          # no caller can forget it: some sites refuse a request without one
        hdrs.setdefault("Accept-Encoding", "gzip")
        hdrs.setdefault("Connection", "close")
        limit_s = deadline_default if deadline is None else max(0.0, min(float(deadline), deadline_default))
        deadline_at = clock() + limit_s
        current, chain = url, []
        for _hop in range(max_redirects + 1):
            if clock() >= deadline_at:
                raise FetchError("overall deadline reached before the next request", "TIMEOUT")
            why = url_problem(current)
            if why:
                raise (Refused if why.startswith(_DESTINATION_REASONS) else BadUrl)(why)
            p = urllib.parse.urlsplit(current)
            host = _ascii_host(p.hostname)
            port = p.port or (443 if p.scheme == "https" else 80)
            try:                                  # an IP literal is judged as written, without asking DNS
                addrs = [str(ipaddress.ip_address(host))]
            except ValueError:
                addrs = _resolve_within(resolve, host, port, deadline_at - clock())
            if not addrs:
                raise FetchError(f"no address for {host}", "DNS")
            for a in addrs:                       # every resolved address must be public
                bad = address_problem(a)
                if bad:
                    raise Refused(f"{host}: {bad}")
            path = urllib.parse.quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")   # non-ASCII must not reach http.client raw
            if p.query:
                path += "?" + urllib.parse.quote(p.query, safe="%:@!$&'()*+,;=-._~/?")
            conn, last_err, timer = None, None, None
            for a in addrs[:MAX_ADDRESSES_TRIED]:
                if clock() >= deadline_at:
                    raise FetchError(f"overall deadline reached while connecting to {host}", "TIMEOUT")
                try:
                    conn = open_conn(p.scheme, host, a, port, min(timeout, max(0.001, deadline_at - clock())))
                    timer = _arm(conn, deadline_at - clock())
                    conn.request(method, path, headers=hdrs)
                    conn._aibf_sock = getattr(conn, "sock", None)
                    resp = conn.getresponse()
                    break
                except socket.timeout:
                    last_err = FetchError(f"timeout contacting {host}", "TIMEOUT")
                except ssl.SSLError as exc:
                    last_err = FetchError(f"TLS failure for {host}: {str(exc)[:80]}", "TLS")
                except (OSError, http.client.HTTPException) as exc:
                    last_err = FetchError(f"{type(exc).__name__} contacting {host}: {str(exc)[:80]}",
                                          "TIMEOUT" if clock() >= deadline_at else "CONNECT")
                if timer is not None:
                    timer.cancel()
                    timer = None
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
                if follow_redirects and status in (301, 302, 303, 307, 308) and rh.get("location"):
                    try:
                        nxt = urllib.parse.urljoin(current, rh["location"])
                        nxt_scheme = urllib.parse.urlsplit(nxt).scheme.lower()
                    except ValueError:
                        raise BadUrl("the redirect target is not a valid URL") from None
                    if p.scheme.lower() == "https" and nxt_scheme == "http":
                        raise Refused("refusing https-to-http redirect downgrade")
                    chain.append(current)
                    current = nxt
                    continue
                raw = b"" if method == "HEAD" else _read_body(resp, conn, max_bytes, deadline_at, clock, timeout, host, timer)
            except FetchError:
                raise                                 # a refusal (for example the https-to-http downgrade) keeps its type and message
            except socket.timeout:
                raise FetchError(f"timeout reading {host}", "TIMEOUT") from None
            except (OSError, http.client.HTTPException) as exc:
                raise FetchError(f"{type(exc).__name__} reading {host}: {str(exc)[:80]}",
                                 "TIMEOUT" if clock() >= deadline_at else "CONNECT") from None
            finally:
                if timer is not None:
                    timer.cancel()
                try:
                    conn.close()
                except Exception:
                    pass
            body, cut = _decode_body(raw[:max_bytes + 1], rh.get("content-encoding", ""), max_bytes)
            return Response(status, rh, body, current, cut or len(raw) > max_bytes, chain)
        raise FetchError("too many redirects", "TOO_MANY_REDIRECTS")

    def host_problem(host: str) -> str | None:
        """Why a host must not be handed to a third party that would fetch it for us (an archive, a reading proxy): its name is
        resolved here once, with the same lookup, limits and address policy as a request, and any address that is not public is a
        reason. The guard fails closed: a lookup that could not be completed (a timeout, the cap on waiting lookups, a temporary
        failure, no address at all) is a reason too. The one exception is a definite "this name does not exist" (the page may be
        gone, which is what an archive is for): that is not judged here, and it is never fetched directly. A host name that cannot
        be encoded raises BadUrl (the input is malformed)."""
        try:
            addrs = [str(ipaddress.ip_address(host))]
        except ValueError:
            try:
                addrs = _resolve_within(resolve, _ascii_host(host), 443, deadline_default)
            except BadUrl:
                raise
            except socket.gaierror as exc:               # an injected resolver may raise the raw error
                if exc.errno == socket.EAI_NONAME:
                    return None
                return f"{host}: the name lookup failed ({exc}); it was not handed to a third party"
            except FetchError as exc:
                if exc.nxdomain:
                    return None
                return f"{host}: the name lookup could not be completed ({exc.code}: {str(exc)[:80]}); it was not handed to a third party"
            except Exception as exc:                     # noqa: BLE001 - a guard that cannot decide refuses
                return f"{host}: the name lookup failed ({type(exc).__name__}); it was not handed to a third party"
        if not addrs:
            return f"{host}: the name lookup returned no address; it was not handed to a third party"
        for a in addrs:
            bad = address_problem(a)
            if bad:
                return f"{host}: {bad}"
        return None

    http_get.host_problem = host_problem
    if follow_redirects:
        http_get.nofollow = make_fetcher(timeout=timeout, max_bytes=max_bytes, max_redirects=max_redirects, follow_redirects=False,
                                         deadline=deadline, clock=clock, resolver=resolver, opener=opener)
    return http_get
