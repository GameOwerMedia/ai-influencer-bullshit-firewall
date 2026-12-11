"""Offline tests for the reference fetcher aibf_netfetch: address guard, redirects, size caps, headers. No socket is opened:
a fake resolver and a fake connection stand in for DNS and TCP."""
from __future__ import annotations

import gzip
import socket

import pytest

import reach_helpers  # noqa: F401  (puts the scripts folder on sys.path)
import aibf_netfetch as nf


@pytest.mark.parametrize("addr", [
    "127.0.0.1", "127.255.255.254", "10.0.0.5", "172.16.0.1", "172.31.255.255", "192.168.1.1", "169.254.169.254", "100.64.0.1", "100.127.255.255", "0.0.0.0",
    "224.0.0.1", "255.255.255.255", "240.0.0.1", "192.0.0.1", "198.18.0.1", "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:7f00:1::", "2002:a9fe:a9fe::", "not-an-ip", "",
])
def test_non_public_addresses_are_refused(addr):
    assert nf.address_problem(addr), addr


def test_shared_address_space_has_its_own_reason():
    assert "carrier-grade" in nf.address_problem("100.64.0.1") and "carrier-grade" in nf.address_problem("100.127.255.254")
    assert nf.address_problem("100.128.0.1") is None and nf.address_problem("100.63.255.255") is None


@pytest.mark.parametrize("addr", ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111", "2001:4860:4860::8888", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public_addresses_are_allowed(addr):
    assert nf.address_problem(addr) is None, addr


@pytest.mark.parametrize("url,bad", [
    ("https://example.com/x", False), ("http://example.com:80/", False), ("https://example.com:443/", False),
    ("ftp://example.com/", True), ("file:///etc/passwd", True), ("gopher://x/", True), ("https://u:p@example.com/", True), ("https://u@example.com/", True),
    ("https://example.com:6379/", True), ("https://example.com:22/", True), ("https:///x", True), ("", True), (None, True), ("https://exa mple.com/", True),
    ("https://example.com/\n", True), ("https://example.com/" + "a" * 3000, True), ("https://[::1]:99999/", True),
])
def test_url_problem(url, bad):
    assert bool(nf.url_problem(url)) is bad, url


class FakeResponse:
    def __init__(self, status, headers, body):
        self.status, self._h, self._b = status, headers, body
        self._pos = 0

    def getheaders(self):
        return list(self._h)

    def read(self, n=-1):                       # a stream: what was read is gone, and the end is an empty answer
        chunk = self._b[self._pos:] if n is None or n < 0 else self._b[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class FakeConn:
    def __init__(self, script, log, ip, host):
        self.script, self.log, self.ip, self.host = script, log, ip, host
        self.closed = False

    def request(self, method, path, headers=None):
        self.log.append({"method": method, "path": path, "headers": dict(headers or {}), "ip": self.ip, "host": self.host})

    def getresponse(self):
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True


def fetcher(script, hosts=None, **kw):
    log = []
    table = hosts or {}

    def resolver(host, port):
        return table.get(host, ["93.184.216.34"])

    def opener(scheme, host, ip, port, timeout):
        return FakeConn(script, log, ip, host)
    return nf.make_fetcher(resolver=resolver, opener=opener, **kw), log


def test_plain_get_returns_the_final_response():
    f, log = fetcher([FakeResponse(200, [("Content-Type", "text/html"), ("X-A", "1"), ("x-a", "2")], b"hello")])
    r = f("https://example.com/a?b=1", "GET", {"User-Agent": "t/1"})
    assert r.status == 200 and r.body == b"hello" and r.url == "https://example.com/a?b=1" and r.headers["content-type"] == "text/html" and r.headers["x-a"] == "1, 2"
    assert log[0]["path"] == "/a?b=1" and log[0]["ip"] == "93.184.216.34" and log[0]["headers"]["User-Agent"] == "t/1" and r.truncated is False


def test_only_get_and_head():
    f, log = fetcher([])
    for m in ("POST", "PUT", "DELETE", "CONNECT"):
        with pytest.raises(nf.Refused):
            f("https://example.com/", m, {})
    assert log == []


def test_credentials_and_host_headers_from_the_caller_are_dropped():
    f, log = fetcher([FakeResponse(200, [], b"x")])
    f("https://example.com/", "GET", {"Cookie": "a=b", "Authorization": "Bearer x", "Proxy-Authorization": "y", "Host": "evil", "Content-Length": "9", "User-Agent": "t"})
    assert set(log[0]["headers"]) == {"User-Agent", "Accept-Encoding", "Connection"}


def test_private_resolution_is_refused_before_any_connection():
    for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.1.1", "::1", "::ffff:192.168.0.1"):
        f, log = fetcher([FakeResponse(200, [], b"x")], hosts={"example.com": [ip]})
        with pytest.raises(nf.Refused):
            f("https://example.com/", "GET", {})
        assert log == []


def test_one_private_address_among_public_ones_refuses_the_host():
    f, log = fetcher([FakeResponse(200, [], b"x")], hosts={"example.com": ["93.184.216.34", "10.0.0.1"]})
    with pytest.raises(nf.Refused):
        f("https://example.com/", "GET", {})


def test_redirect_to_a_private_address_is_refused_at_the_hop():
    f, log = fetcher([FakeResponse(302, [("Location", "http://internal.example.net/admin")], b"")], hosts={"internal.example.net": ["192.168.0.10"]})
    with pytest.raises(nf.Refused):
        f("https://example.com/", "GET", {})
    assert len(log) == 1


@pytest.mark.parametrize("location", ["http://127.0.0.1/", "http://[::1]/", "http://2130706433/", "http://0x7f.1/", "http://017700000001/", "http://localhost:80/",
                                      "http://example.com:6379/"])
def test_redirect_targets_are_checked(location):
    hosts = {"127.0.0.1": ["127.0.0.1"], "2130706433": ["127.0.0.1"], "0x7f.1": ["127.0.0.1"], "017700000001": ["127.0.0.1"], "localhost": ["127.0.0.1"]}
    f, log = fetcher([FakeResponse(301, [("Location", location)], b""), FakeResponse(200, [], b"leak")], hosts=hosts)
    with pytest.raises(nf.Refused):
        f("https://example.com/", "GET", {})
    assert len(log) == 1


@pytest.mark.parametrize("location", ["file:///etc/passwd", "ftp://example.com/x", "FTP://example.com/x", "https://u:p@example.com/", "http://["])
def test_a_redirect_to_an_unsupported_scheme_or_credentials_or_a_malformed_address_is_bad_input_not_a_guard_refusal(location):
    f, log = fetcher([FakeResponse(301, [("Location", location)], b""), FakeResponse(200, [], b"leak")])
    with pytest.raises(nf.BadUrl) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "BAD_INPUT" and not isinstance(e.value, nf.Refused) and len(log) == 1


def test_a_start_address_with_a_host_name_that_cannot_be_encoded_is_bad_input_not_a_crash():
    f, log = fetcher([FakeResponse(200, [], b"x")])
    for url in ("https://" + "ż" * 70 + ".example.com/", "https://a..ż.example.com/"):
        with pytest.raises(nf.BadUrl):
            f(url, "GET", {})
    assert log == []


def test_the_scheme_of_a_redirect_is_compared_case_insensitively_for_the_downgrade():
    f, log = fetcher([FakeResponse(302, [("Location", "HTTP://example.com/x")], b""), FakeResponse(200, [], b"forged")])
    with pytest.raises(nf.Refused):
        f("HTTPS://example.com/x", "GET", {})
    assert len(log) == 1


def test_https_to_http_redirect_downgrade_is_refused():
    f, log = fetcher([FakeResponse(302, [("Location", "http://example.com/x")], b""), FakeResponse(200, [], b"forged")])
    with pytest.raises(nf.Refused):
        f("https://example.com/x", "GET", {})
    assert len(log) == 1


def test_the_downgrade_refusal_keeps_its_type_and_message():
    f, log = fetcher([FakeResponse(302, [("Location", "http://example.com/x")], b"")])
    with pytest.raises(nf.Refused) as ei:
        f("https://example.com/x", "GET", {})
    assert type(ei.value) is nf.Refused and ei.value.code == "REFUSED_BY_GUARD"
    assert str(ei.value) == "refusing https-to-http redirect downgrade"


def test_a_default_user_agent_is_sent_when_the_caller_passes_none():
    for hdrs in (None, {}, {"Accept": "x"}):
        f, log = fetcher([FakeResponse(200, [], b"x")])
        f("https://example.com/", "GET", hdrs)
        assert log[0]["headers"]["User-Agent"] == nf.DEFAULT_USER_AGENT and "aibf" in nf.DEFAULT_USER_AGENT.lower()
    f, log = fetcher([FakeResponse(200, [], b"x")])
    f("https://example.com/", "GET", {"user-agent": "mine/1"})
    assert [v for k, v in log[0]["headers"].items() if k.lower() == "user-agent"] == ["mine/1"]


def test_redirect_chain_is_followed_and_reported():
    f, log = fetcher([FakeResponse(301, [("Location", "/b")], b""), FakeResponse(302, [("Location", "https://other.example.org/c")], b""), FakeResponse(200, [], b"end")])
    r = f("https://example.com/a", "GET", {})
    assert r.url == "https://other.example.org/c" and r.body == b"end" and r.redirects == ["https://example.com/a", "https://example.com/b"]
    assert [e["host"] for e in log] == ["example.com", "example.com", "other.example.org"]


def test_redirect_loop_and_cap():
    f, _ = fetcher([FakeResponse(302, [("Location", "/again")], b"")] * 20)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "TOO_MANY_REDIRECTS"


def test_body_cap_truncates_and_flags():
    f, _ = fetcher([FakeResponse(200, [], b"x" * 5000)], max_bytes=1000)
    r = f("https://example.com/", "GET", {})
    assert len(r.body) == 1000 and r.truncated is True


def test_compressed_bomb_is_capped():
    bomb = gzip.compress(b"\x00" * 50_000_000)
    f, _ = fetcher([FakeResponse(200, [("Content-Encoding", "gzip")], bomb)], max_bytes=100_000)
    r = f("https://example.com/", "GET", {})
    assert len(r.body) == 100_000 and r.truncated is True


def test_bad_compressed_data_and_unknown_encoding():
    f, _ = fetcher([FakeResponse(200, [("Content-Encoding", "gzip")], b"not gzip")])
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "BAD_RESPONSE"
    f, _ = fetcher([FakeResponse(200, [("Content-Encoding", "br")], b"x")])
    with pytest.raises(nf.FetchError):
        f("https://example.com/", "GET", {})


def test_head_has_no_body():
    f, log = fetcher([FakeResponse(200, [("X-Y", "z")], b"ignored")])
    r = f("https://example.com/", "HEAD", {})
    assert r.body == b"" and log[0]["method"] == "HEAD"


def test_transport_errors_become_fetch_errors_with_codes():
    for exc, code in ((socket.timeout("t"), "TIMEOUT"), (ConnectionResetError("r"), "CONNECT")):
        f, _ = fetcher([exc])
        with pytest.raises(nf.FetchError) as e:
            f("https://example.com/", "GET", {})
        assert e.value.code == code and not isinstance(e.value, nf.Refused)


def test_dns_failure_is_a_fetch_error():
    def bad_resolver(host, port):
        raise nf.FetchError("no such host", "DNS")
    f = nf.make_fetcher(resolver=bad_resolver)
    with pytest.raises(nf.FetchError) as e:
        f("https://nonexistent.example/", "GET", {})
    assert e.value.code == "DNS"


def test_refused_is_a_fetch_error_with_its_own_code():
    assert issubclass(nf.Refused, nf.FetchError) and nf.Refused("x").code == "REFUSED_BY_GUARD"


def test_proxy_environment_is_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    f, log = fetcher([FakeResponse(200, [], b"x")])
    f("https://example.com/", "GET", {})
    assert log[0]["ip"] == "93.184.216.34"


def test_non_ascii_path_and_query_are_percent_encoded_before_the_request():
    """Core bug found in phase 2: http.client raised UnicodeEncodeError on a raw non-ASCII request line."""
    f, log = fetcher([FakeResponse(200, [], b"x")])
    f("https://example.com/q/\u017c\u00f3\u0142w?x=\u0105&y=a%20b", "GET", {})
    path = log[0]["path"]
    assert path.isascii() and path == "/q/%C5%BC%C3%B3%C5%82w?x=%C4%85&y=a%20b"


# ------------------------------------------------------------------------------------------------ one deadline for the whole call

class _Tick:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _slow_fetcher(clk, script, *, step, hosts, **kw):
    tried = []

    def opener(scheme, host, ip, port, timeout):
        tried.append((ip, timeout))
        clk.t += step
        if script is None:
            raise socket.timeout("black hole")
        return FakeConn(script, [], ip, host)
    return nf.make_fetcher(resolver=lambda h, p: hosts, opener=opener, clock=clk, **kw), tried


def test_many_unreachable_addresses_cannot_run_past_the_deadline():
    hosts = [f"93.184.216.{i}" for i in range(20, 40)]
    clk = _Tick()
    f, tried = _slow_fetcher(clk, None, step=25, hosts=hosts, deadline=40)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "TIMEOUT" and "deadline" in str(e.value) and len(tried) == 2
    assert tried[0][1] == 20 and tried[1][1] == 15            # a later attempt never gets more time than the deadline has left
    f, tried = _slow_fetcher(_Tick(), None, step=0, hosts=hosts, deadline=1000)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "TIMEOUT" and len(tried) == nf.MAX_ADDRESSES_TRIED          # only a few of the checked addresses are tried


def test_the_deadline_is_checked_before_every_redirect_hop():
    clk = _Tick()
    f, tried = _slow_fetcher(clk, [FakeResponse(302, [("Location", "/b")], b""), FakeResponse(200, [], b"late")], step=70, hosts=["93.184.216.34"], deadline=60)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/a", "GET", {})
    assert e.value.code == "TIMEOUT" and len(tried) == 1


def test_eight_blackholed_addresses_cost_at_most_a_few_attempts_and_never_more_than_the_deadline():
    hosts = [f"93.184.216.{i}" for i in range(20, 28)]
    clk = _Tick()
    f, tried = _slow_fetcher(clk, None, step=20, hosts=hosts, timeout=20, deadline=60)
    with pytest.raises(nf.FetchError):
        f("https://example.com/", "GET", {})
    assert clk.t <= 60 and len(tried) <= nf.MAX_ADDRESSES_TRIED          # the worst case used to be 6 hops x 8 addresses x 20 seconds


def test_a_body_sent_a_few_bytes_at_a_time_ends_at_the_deadline():
    clk = _Tick()

    class Trickle:
        status = 200

        def getheaders(self):
            return []

        def read1(self, n):
            clk.t += 10
            return b"x"
    f, _ = _slow_fetcher(clk, [Trickle()], step=0, hosts=["93.184.216.34"], deadline=60)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    assert e.value.code == "TIMEOUT" and "reading" in str(e.value)


def test_a_name_lookup_that_never_answers_ends_at_the_deadline():
    import threading
    import time
    gate = threading.Event()

    def resolver(host, port):
        gate.wait(10)
        return ["93.184.216.34"]
    f = nf.make_fetcher(resolver=resolver, opener=lambda *a: pytest.fail("connected without an address"), deadline=0.3)
    t0 = time.monotonic()
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {})
    took = time.monotonic() - t0
    gate.set()
    assert e.value.code == "TIMEOUT" and "lookup" in str(e.value) and took < 5


def test_a_caller_can_give_a_call_less_time_than_the_fetchers_own_limit():
    clk = _Tick()
    f, tried = _slow_fetcher(clk, None, step=25, hosts=[f"93.184.216.{i}" for i in range(20, 30)], deadline=60)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {}, deadline=30)
    assert e.value.code == "TIMEOUT" and len(tried) == 2 and tried[0][1] == 20 and tried[1][1] == 5       # 30 seconds, not 60
    clk = _Tick()
    f, tried = _slow_fetcher(clk, None, step=25, hosts=[f"93.184.216.{i}" for i in range(20, 30)], deadline=60)
    with pytest.raises(nf.FetchError):
        f("https://example.com/", "GET", {}, deadline=500)          # more time than the fetcher allows is not given
    assert clk.t <= 60 + 25
    clk = _Tick()
    f, tried = _slow_fetcher(clk, None, step=0, hosts=["93.184.216.34"], deadline=60)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/", "GET", {}, deadline=0)
    assert e.value.code == "TIMEOUT" and tried == []                  # no time left: nothing is requested
    assert "deadline" in __import__("inspect").signature(f.nofollow).parameters


def test_abandoned_name_lookups_cannot_pile_up_without_bound():
    import threading
    gate = threading.Event()
    started = []

    def resolver(host, port):
        started.append(host)
        gate.wait(20)
        return ["93.184.216.34"]
    f = nf.make_fetcher(resolver=resolver, opener=lambda *a: pytest.fail("connected without an address"), deadline=0.05)
    try:
        for n in range(nf.MAX_LOOKUPS_IN_FLIGHT + 4):
            with pytest.raises(nf.FetchError) as e:
                f(f"https://host{n}.example.com/", "GET", {})
            assert e.value.code == "TIMEOUT"
        import time
        time.sleep(0.2)
        assert len(started) <= nf.MAX_LOOKUPS_IN_FLIGHT                  # the rest were refused without starting a thread
        assert "waiting" in str(e.value)
    finally:
        gate.set()
        import time
        for _ in range(100):                                            # let the helpers end so the next test starts clean
            if nf._LOOKUPS._value == nf.MAX_LOOKUPS_IN_FLIGHT:
                break
            time.sleep(0.05)


def test_a_peer_that_drips_its_answer_one_byte_at_a_time_is_cut_at_the_deadline():
    """Each read is inside the socket timeout, so only the deadline can end a status line or a header that never finishes."""
    import http.client
    import threading
    import time
    stop = threading.Event()

    def drip(sock):
        try:
            sock.recv(4096)
            while not stop.is_set():
                sock.sendall(b"H")
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            sock.close()

    def opener(scheme, host, ip, port, timeout):
        a, b = socket.socketpair()
        threading.Thread(target=drip, args=(b,), daemon=True).start()
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

        def connect():
            a.settimeout(5)
            conn.sock = a
        conn.connect = connect
        return conn
    f = nf.make_fetcher(resolver=lambda h, p: ["93.184.216.34"], opener=opener, deadline=0.6, timeout=5)
    t0 = time.monotonic()
    try:
        with pytest.raises(nf.FetchError) as e:
            f("https://example.com/", "GET", {})
        took = time.monotonic() - t0
    finally:
        stop.set()
    assert e.value.code == "TIMEOUT" and took < 3, (e.value.code, took)


def test_a_redirect_to_an_address_that_is_not_a_url_is_bad_input_not_a_crash():
    clk = _Tick()
    f, _ = _slow_fetcher(clk, [FakeResponse(302, [("Location", "http://[")], b"")], step=0, hosts=["93.184.216.34"], deadline=60)
    with pytest.raises(nf.FetchError) as e:
        f("https://example.com/a", "GET", {})
    assert e.value.code == "BAD_INPUT"


def test_a_lookup_error_keeps_its_type_through_the_time_limit():
    def resolver(host, port):
        raise nf.FetchError("no such host", "DNS")
    with pytest.raises(nf.FetchError) as e:
        nf.make_fetcher(resolver=resolver)("https://nonexistent.example/", "GET", {})
    assert e.value.code == "DNS"


def test_the_nofollow_sibling_returns_a_redirect_answer_and_keeps_every_guard():
    f, log = fetcher([FakeResponse(302, [("Location", "https://other.example.org/c")], b"moved"), FakeResponse(200, [], b"end")])
    r = f.nofollow("https://example.com/a", "GET", {})
    assert r.status == 302 and r.headers["location"] == "https://other.example.org/c" and r.url == "https://example.com/a" and len(log) == 1
    assert not hasattr(f.nofollow, "nofollow")
    f, log = fetcher([FakeResponse(200, [], b"x")], hosts={"example.com": ["10.0.0.1"]})
    with pytest.raises(nf.Refused):
        f.nofollow("https://example.com/", "GET", {})
    assert log == []
    with pytest.raises(nf.Refused):
        f.nofollow("https://example.com/", "POST", {})


# ------------------------------------------------------------------------------------------------ the guard for a third party fails closed

def _guard(resolver, **kw):
    return nf.make_fetcher(resolver=resolver, **kw).host_problem


def test_a_name_lookup_that_did_not_finish_is_a_refusal_not_permission():
    import threading
    gate = threading.Event()

    def stuck(host, port):
        gate.wait(10)
        return ["10.0.0.5"]
    try:
        why = _guard(stuck, deadline=0.2)("intranet.example.com")
        assert why and "intranet.example.com" in why and "TIMEOUT" in why
    finally:
        gate.set()


def test_a_full_set_of_waiting_lookups_is_a_refusal_not_permission():
    import threading
    import time
    gate = threading.Event()
    guard = _guard(lambda h, p: (gate.wait(20), ["10.0.0.5"])[1], deadline=0.05)
    try:
        answers = [guard(f"host{n}.example.com") for n in range(nf.MAX_LOOKUPS_IN_FLIGHT + 3)]
        assert all(answers), answers
        assert "waiting" in answers[-1]
    finally:
        gate.set()
        for _ in range(100):
            if nf._LOOKUPS._value == nf.MAX_LOOKUPS_IN_FLIGHT:
                break
            time.sleep(0.05)


def test_a_temporary_lookup_failure_an_empty_answer_and_an_error_are_refusals():
    def servfail(host, port):
        raise socket.gaierror(socket.EAI_AGAIN, "temporary failure")

    def other_code(host, port):
        raise nf.FetchError("odd", "DNS")

    def broken(host, port):
        raise RuntimeError("resolver crashed")
    for resolver in (servfail, other_code, broken, lambda h, p: []):
        why = _guard(resolver)("gone.example.com")
        assert why and "gone.example.com" in why, resolver


def test_only_a_name_that_does_not_exist_is_left_to_the_archive():
    def nxdomain(host, port):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    assert _guard(nxdomain)("gone.example.com") is None
    err = nf.FetchError("DNS failure", "DNS")
    err.nxdomain = True
    assert _guard(lambda h, p: (_ for _ in ()).throw(err))("gone.example.com") is None


def test_the_reference_resolver_marks_only_a_missing_name_as_nxdomain(monkeypatch):
    def fake(host, port, type=0):
        raise socket.gaierror(code, "x")
    monkeypatch.setattr(nf.socket, "getaddrinfo", fake)
    code = socket.EAI_NONAME
    with pytest.raises(nf.FetchError) as e:
        nf._resolve("a.example.com", 443)
    assert e.value.nxdomain is True and e.value.code == "DNS"
    code = socket.EAI_AGAIN
    with pytest.raises(nf.FetchError) as e:
        nf._resolve("a.example.com", 443)
    assert e.value.nxdomain is False


def test_a_host_name_that_cannot_be_encoded_is_bad_input_in_the_guard():
    with pytest.raises(nf.BadUrl):
        _guard(lambda h, p: ["93.184.216.34"])("a..ż.example.com")


# ------------------------------------------------------------------------------------------------ a body cut by the deadline is not complete

def test_a_close_delimited_body_cut_by_the_deadline_is_a_timeout_not_a_page(monkeypatch):
    """No length, no chunking: the end of the data is the end of the connection, so the cut at the deadline looks like a clean end.
    The cut is made to land while the reader waits (half way to the deadline), which is what happens when the peer's last bytes
    arrive just before the deadline."""
    import http.client
    import threading
    import time
    stop = threading.Event()
    real_arm = nf._arm
    monkeypatch.setattr(nf, "_arm", lambda conn, seconds: real_arm(conn, seconds / 2))

    def serve(sock):
        try:
            sock.recv(4096)
            sock.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nA fine start of an article. ")
            stop.wait(10)                                    # then nothing: the reader is waiting when the cut comes
        except OSError:
            pass
        finally:
            sock.close()

    def opener(scheme, host, ip, port, timeout):
        a, b = socket.socketpair()
        threading.Thread(target=serve, args=(b,), daemon=True).start()
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

        def connect():
            a.settimeout(5)
            conn.sock = a
        conn.connect = connect
        return conn
    f = nf.make_fetcher(resolver=lambda h, p: ["93.184.216.34"], opener=opener, deadline=1.0, timeout=5)
    t0 = time.monotonic()
    try:
        with pytest.raises(nf.FetchError) as e:
            f("https://example.com/", "GET", {})
        took = time.monotonic() - t0
    finally:
        stop.set()
    assert e.value.code == "TIMEOUT" and took < 4, (e.value.code, took)
