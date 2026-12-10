"""Safety helpers shared by the engine and its sibling scripts. Standard library only.

* Public-address guard. Every outgoing fetch of an untrusted URL goes through it: the host is resolved,
  every address must be globally routable, and the connection is made to the address that was checked.
  That closes the DNS-rebinding window (there is no second lookup between the check and the connect)
  and re-checks every redirect hop, because each hop opens a new guarded connection.
* Tool lookup that never picks up a program from the current directory. On Windows both
  shutil.which and CreateProcess look in the current directory first, so a hostile folder could plant
  ffmpeg.exe or gh.exe next to the files being checked.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Not everything below is covered by ipaddress.is_global on every Python version, so the list is explicit.
_BLOCKED_V4 = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4"))
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_SIXTOFOUR = ipaddress.ip_network("2002::/16")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")


# Tests flip this to reach a server on 127.0.0.1. Nothing in the product sets it: there is no environment variable or
# option that switches the guard off.
ALLOW_NON_PUBLIC = False


class RefusedAddress(OSError):
    """The host resolves to an address that is not on the public internet."""


def _embedded_v4(ip6: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address that an IPv6 form wraps: IPv4-mapped, NAT64, 6to4, IPv4-compatible."""
    if ip6.ipv4_mapped is not None:
        return ip6.ipv4_mapped
    n = int(ip6)
    if ip6 in _NAT64 or ip6 in _NAT64_LOCAL or ip6 in _V4_COMPATIBLE:
        return ipaddress.IPv4Address(n & 0xFFFFFFFF)
    if ip6 in _SIXTOFOUR:
        return ipaddress.IPv4Address((n >> 80) & 0xFFFFFFFF)
    return None


def address_problem(text: str) -> str | None:
    """None when the address is globally routable, else the reason it is refused."""
    try:
        ip = ipaddress.ip_address(str(text).split("%")[0].strip("[]"))
    except ValueError:
        return f"{text!r} is not an IP address"
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_v4(ip)
        if inner is not None:
            if ip in _V4_COMPATIBLE or ip in _NAT64_LOCAL:
                return f"{ip} is not a public address"
            why = address_problem(str(inner))  # mapped, NAT64 and 6to4 forms are as public as the IPv4 address inside
            return f"{ip} wraps {inner}: {why}" if why else None
        if ip not in _GLOBAL_UNICAST_V6:
            return f"{ip} is outside the global unicast range"
    else:
        if any(ip in net for net in _BLOCKED_V4):
            if ip in _CGNAT:
                return f"{ip} is a carrier-grade NAT (shared, 100.64.0.0/10) address"
            return f"{ip} is a private, loopback, link-local, reserved or documentation address"
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback
            or ip.is_link_local or ip.is_private):
        return f"{ip} is not a globally routable address"
    return None


def resolve_public(host: str, port: int = 0) -> list[tuple]:
    """getaddrinfo results for host, only when EVERY address is public. Raises RefusedAddress or OSError."""
    host = host.strip("[]")
    if not host:
        raise RefusedAddress("empty host")
    infos = socket.getaddrinfo(host, port or 0, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"{host}: no address")
    for info in infos:
        why = None if ALLOW_NON_PUBLIC else address_problem(info[4][0])
        if why:
            raise RefusedAddress(f"{host} resolves to a non-public address ({why})")
    return infos


def guarded_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None) -> socket.socket:
    """socket.create_connection that connects only to addresses that passed address_problem.
    It resolves once and connects to those same addresses, so a DNS answer cannot change in between."""
    host, port = address
    if port not in ALLOWED_PORTS and not ALLOW_NON_PUBLIC:
        raise RefusedAddress(f"port {port} is not allowed (80 and 443 only)")
    infos = resolve_public(host, port)
    last: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            last = e
            sock.close()
    raise last or OSError(f"{host}: could not connect")


ALLOWED_PORTS = (80, 443)
_PRIVATE_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home", ".corp", ".intranet")


def url_syntax_problem(url) -> str | None:
    """String-level checks of a URL, no DNS: http(s) only, no credentials, a host, no control characters, only ports
    80 and 443. The one place that decides what a fetchable URL looks like (the contract fetcher of the research
    and reader modules uses it too)."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        return "empty or over-long URL"
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        return "control characters or spaces in the URL"
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return "malformed URL"
    if u.scheme not in ("http", "https"):
        return f"scheme {u.scheme or '(none)'!r} is not allowed"
    if not u.hostname:
        return "no host in the URL"
    if u.username is not None or u.password is not None:
        return "credentials in the URL are not allowed"
    if port is not None and port not in ALLOWED_PORTS and not ALLOW_NON_PUBLIC:
        return f"port {port} is not allowed"
    host = (u.hostname or "").lower().rstrip(".")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if not ALLOW_NON_PUBLIC and ("." not in host or host == "localhost" or host.endswith(_PRIVATE_SUFFIXES)):
            return f"non-public host {host!r}"
    else:
        why = address_problem(str(literal))
        if why:
            return f"non-public address {host}: {why}"
    return None


def url_problem(url: str) -> str | None:
    """None when a URL may be fetched, else why not: http(s) only, no credentials, ports 80 and 443, public addresses
    only. For fetchers that resolve the host themselves (yt-dlp, a browser, an external command); the check has a
    small window against rebinding there, which the guarded opener below does not have."""
    why = url_syntax_problem(str(url).strip())
    if why:
        return why
    try:
        u = urllib.parse.urlsplit(str(url).strip())
        port = u.port
    except ValueError:
        return "not a valid URL"
    host = u.hostname or ""
    try:
        resolve_public(host, port or (443 if u.scheme.lower() == "https" else 80))
    except RefusedAddress as e:
        return str(e)
    except OSError as e:
        return f"{host} could not be resolved: {e}"
    return None


class _GuardedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = guarded_create_connection


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = guarded_create_connection


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_GuardedHTTPConnection, req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPSConnection, req, context=self._context)


def guarded_opener(*handlers) -> urllib.request.OpenerDirector:
    """A urllib opener whose every connection, redirect hops included, goes only to public addresses.
    Proxy variables are ignored on purpose: through a proxy the address that is dialled is the proxy's,
    so the guard could not see where the request really goes."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _GuardedHTTPHandler(), _GuardedHTTPSHandler(), *handlers)


# ------------------------------------------------------------------ tools and links

_WIN_EXEC_EXT = (".exe", ".com", ".bat", ".cmd")


def which(name: str, path: str | None = None) -> str | None:
    """Absolute path of an executable found on PATH, or None. The current directory is never searched, and
    neither is a relative PATH entry (a relative entry is the current directory in disguise). A name that
    already holds a directory part is accepted only when it is an absolute path to a file."""
    if not name:
        return None
    if os.path.dirname(name) or (os.altsep and os.altsep in name):
        p = Path(name)
        return str(p) if p.is_absolute() and p.is_file() and os.access(p, os.X_OK) else None
    names = [name]
    if os.name == "nt":
        stem_ext = os.path.splitext(name)[1].lower()
        names = [name] if stem_ext in _WIN_EXEC_EXT else [name + e for e in _WIN_EXEC_EXT]
    for d in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep):
        d = d.strip().strip('"')
        if not d or not os.path.isabs(d):
            continue
        for n in names:
            f = os.path.join(d, n)
            if os.path.isfile(f) and os.access(f, os.X_OK):
                return f
    return None


def is_link(p) -> bool:
    """True for a symlink and, on Windows, a junction or mount point (os.path.islink is False for those).
    Cloud-file placeholders and other reparse points are ordinary files here."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) and tag in (0xA0000003, 0xA000000C)


def walk_files(root, skip_dirs: tuple[str, ...] = (".git",)) -> tuple[list[Path], list[str]]:
    """(files, links) under root. A symlink or junction is never entered or read: it is listed in links
    (relative POSIX paths) instead, so a checkout cannot point the scanner at files outside it."""
    root = Path(root)
    files: list[Path] = []
    links: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        keep = []
        for x in dirnames:
            if x in skip_dirs:
                continue
            if is_link(dp / x):
                links.append((dp / x).relative_to(root).as_posix())
            else:
                keep.append(x)
        dirnames[:] = sorted(keep)
        for name in sorted(filenames):
            f = dp / name
            if is_link(f):
                links.append(f.relative_to(root).as_posix())
            else:
                files.append(f)
    return files, links
