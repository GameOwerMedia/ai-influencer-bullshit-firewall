"""research fetch: the kind of a fetched result is kept, and robots.txt is honoured with the readers' policy.
Offline: every fetcher here is a dictionary lookup, and every one of them answers /robots.txt."""
import json
import sys
import tempfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import aibf_research as cr  # noqa: E402
import aibf_store as cs  # noqa: E402

PAD = "The harbour council met on a cold morning to discuss ferry schedules, maintenance budgets, and pier safety rules. "
PAGE = f"<html><body><article><p>{PAD * 3}</p></article></body></html>".encode()
PLAN = {"subquestions": [{"id": "Q1", "question": "Test subquestion?", "needs_primary": True}]}


class Net:
    """A fake fetcher: robots maps a host to (status, body) or an exception; every request is recorded."""

    def __init__(self, robots=None, pages=None):
        self.robots = robots or {}
        self.pages = pages if pages is not None else {}
        self.requests = []

    def __call__(self, url):
        self.requests.append(url)
        host = url.split("/")[2]
        if url.endswith("/robots.txt"):
            answer = self.robots.get(host, (404, b""))
            if isinstance(answer, Exception):
                raise answer
            status, body = answer
            return {"status": status, "headers": {"content-type": "text/plain"}, "body": body, "url": url}
        return {"status": 200, "headers": {"content-type": "text/html"}, "body": self.pages.get(url, PAGE), "url": url}

    def page_requests(self):
        return [u for u in self.requests if not u.endswith("/robots.txt")]

    def robots_requests(self):
        return [u for u in self.requests if u.endswith("/robots.txt")]


@pytest.fixture()
def run(tmp_path):
    st = cs.RunStore.create(tmp_path / "run", "Test question?", window={"from": "2024-01-01"})
    st.set_plan(PLAN)
    return st


def engine(run, net):
    return cr.Engine(run, http_get=net)


def fetch_log(run):
    return run.read_json("fetchlog.json")


# ------------------------------------------------------------------ kind through --query

def test_fetch_results_keeps_the_kind_and_the_gap_report_counts_it_as_primary(run):
    net = Net()
    eng = engine(run, net)
    eng.run_query("harbour bridge opening", "Q1", results=[
        {"url": "https://a.example/one", "title": "One", "snippet": "s"},
        {"url": "https://b.example/two", "title": "Two", "snippet": "s"}])
    out = eng.fetch_results("q1", limit=2, subq="Q1", kind="primary")
    assert [o["source"] for o in out] == ["S1", "S2"]
    assert all(run.source_meta(s).get("kind") == "primary" for s in ("S1", "S2"))
    eng.add_evidence("S1", "claim", "The harbour council met on a cold morning to discuss ferry schedules", "Q1")
    assert eng.gap_report()["subquestions"][0]["primary"] is True


def test_the_command_line_passes_kind_to_the_query_results(run, capsys):
    net = Net()
    eng = engine(run, net)
    eng.run_query("harbour bridge opening", "Q1", results=[{"url": "https://a.example/one", "title": "One", "snippet": "s"}])
    capsys.readouterr()
    rc = cr.main(["fetch", "--run", str(run.root), "--query", "q1", "--subq", "Q1", "--kind", "primary"], http_get=net)
    assert rc == 0
    assert run.source_meta("S1").get("kind") == "primary"


# ------------------------------------------------------------------ robots.txt policy

def test_a_4xx_robots_answer_means_no_rules_and_the_page_is_fetched(run):
    for status in (401, 403, 404, 410):
        net = Net(robots={"h.example": (status, b"User-agent: *\nDisallow: /")})
        eng = engine(run, net)
        res = eng.fetch(f"https://h.example/page-{status}")
        assert "source" in res, (status, res)


def test_a_disallow_refuses_the_page_without_requesting_it(run):
    robots = b"User-agent: *\nDisallow: /private/\n"
    net = Net(robots={"h.example": (200, robots)})
    eng = engine(run, net)
    refused = eng.fetch("https://h.example/private/report")
    assert refused["code"] == "DISALLOWED_BY_ROBOTS" and "nothing was fetched" in refused["refused"]
    assert net.page_requests() == []
    ok = eng.fetch("https://h.example/public/report")
    assert "source" in ok
    assert net.page_requests() == ["https://h.example/public/report"]
    reasons = [e["reason"] for e in fetch_log(run) if e["outcome"] == "refused"]
    assert any(r.startswith("DISALLOWED_BY_ROBOTS") for r in reasons)


def test_an_unreadable_robots_txt_means_nothing_is_fetched(run):
    for answer in ((500, b"oops"), (503, b""), OSError("connection reset"), cr.FetchError("timed out")):
        net = Net(robots={"h.example": answer})
        eng = engine(run, net)
        res = eng.fetch("https://h.example/page")
        assert res["code"] == "ROBOTS_UNCHECKED", (answer, res)
        assert "did not say it disallows" in res["refused"]
        assert net.page_requests() == []


def test_a_refusal_of_the_address_policy_and_a_429_stay_refusals(run):
    net = Net(robots={"h.example": cr.FetchRefused("resolves to a non-public address")})
    assert engine(run, net).fetch("https://h.example/page")["code"] == "REFUSED_BY_GUARD"
    net = Net(robots={"h.example": (429, b"")})
    assert engine(run, net).fetch("https://h.example/page")["code"] == "RATE_LIMITED"
    assert net.page_requests() == []


def test_robots_txt_is_asked_once_per_host_and_uses_no_fetch_budget(run):
    net = Net(robots={"h.example": (200, b"User-agent: *\nDisallow: /no\n")})
    eng = engine(run, net)
    for path in ("a", "b", "no/c", "no/d"):
        eng.fetch(f"https://h.example/{path}")
    eng.fetch("https://other.example/a")
    assert net.robots_requests() == ["https://h.example/robots.txt", "https://other.example/robots.txt"]
    assert run.meta()["counters"]["fetches"] == 3            # three pages were fetched; the two disallowed and both robots reads cost nothing
    log = fetch_log(run)
    assert [e["url"] for e in log if e["outcome"] == "robots"] == ["https://h.example/robots.txt", "https://other.example/robots.txt"]


def test_a_robots_txt_cut_at_the_size_limit_is_not_guessed_at(run):
    head = b"User-agent: *\n"
    tail = b"Disallow: /secret\n"
    fill = cr.MAX_ROBOTS_BYTES - len(head) - len(b"Disallow: /")
    body = head + b"#" * (fill - 1) + b"\n" + tail           # the cut lands inside the last rule and leaves "Disallow: /"
    assert len(body) > cr.MAX_ROBOTS_BYTES
    net = Net(robots={"h.example": (200, body)})
    res = engine(run, net).fetch("https://h.example/open")
    assert res["code"] == cr.ROBOTS_UNCHECKED and "was cut" in res["refused"] and net.page_requests() == []
    short = Net(robots={"h.example": (200, head + b"#" * 1000 + b"\n" + tail)})
    assert engine(run, short).fetch("https://h.example/open")["source"]


class _Sibling(Net):
    """A fetcher with a no-follow sibling: it answers robots.txt of an https origin with a redirect to the same host over http."""

    def __init__(self, robots_at_http=(404, b"")):
        super().__init__()
        self.robots_at_http = robots_at_http
        self.nofollow = self._nofollow
        self.nofollow_calls = []

    def _nofollow(self, url):
        self.nofollow_calls.append(url)
        self.requests.append(url)
        if url == "https://h.example/robots.txt":
            return {"status": 302, "headers": {"location": "http://h.example/robots.txt"}, "body": b"", "url": url}
        if url == "http://h.example/robots.txt":
            status, body = self.robots_at_http
            return {"status": status, "headers": {}, "body": body, "url": url}
        return {"status": 200, "headers": {"content-type": "text/html"}, "body": PAGE, "url": url}


def test_a_robots_txt_that_is_redirected_to_the_other_scheme_is_not_the_file_of_this_origin(run):
    for answer in ((404, b""), (200, b"User-agent: *\nAllow: /\n")):
        net = _Sibling(answer)
        res = engine(run, net).fetch("https://h.example/page")
        assert res["code"] == cr.ROBOTS_UNCHECKED and net.page_requests() == [], answer
        assert "http://h.example/robots.txt" not in net.requests                 # the other origin was never asked
    class Followed(Net):
        def __call__(self, url):
            self.requests.append(url)
            return {"status": 404, "headers": {}, "body": b"", "url": url.replace("https://", "http://")}
    res = engine(run, Followed()).fetch("https://h.example/page")
    assert res["code"] == cr.ROBOTS_UNCHECKED, res


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("page,target", [
    ("http://h.example/page", "https://h.example/robots.txt"),
    ("https://h.example/page", "https://www.h.example/robots.txt"),
    ("https://h.example/page", "https://h.example/robots.txt?v=2"),
])
def test_a_robots_txt_is_never_read_through_a_redirect_even_to_the_same_host(run, status, page, target):
    class Redirecting(Net):
        def __init__(self):
            super().__init__()
            self.nofollow = self._nofollow

        def _nofollow(self, url):
            self.requests.append(url)
            if url.endswith("/robots.txt") and url == page.rsplit("/", 1)[0] + "/robots.txt":
                return {"status": status, "headers": {"location": target}, "body": b"", "url": url}
            if url.endswith("/robots.txt"):
                return {"status": 200, "headers": {}, "body": b"User-agent: *\nAllow: /\n", "url": url}
            return {"status": 200, "headers": {"content-type": "text/html"}, "body": PAGE, "url": url}
    net = Redirecting()
    res = engine(run, net).fetch(page)
    assert res["code"] == cr.ROBOTS_UNCHECKED and net.page_requests() == [], res
    assert net.robots_requests() == [page.rsplit("/", 1)[0] + "/robots.txt"]            # the redirect target was never asked


def test_a_fetcher_that_follows_a_robots_txt_redirect_by_itself_shows_the_other_address_and_is_not_believed(run):
    for final in ("https://h.example/robots.txt", "https://www.h.example/robots.txt", "http://h.example/robots.txt?x=1", "http://h.example/a/robots.txt"):
        class Followed(Net):
            def __call__(self, url, final=final):
                self.requests.append(url)
                if url.endswith("/robots.txt"):
                    return {"status": 200, "headers": {}, "body": b"User-agent: *\nAllow: /\n", "url": final}
                return {"status": 200, "headers": {"content-type": "text/html"}, "body": PAGE, "url": url}
        net = Followed()
        res = engine(run, net).fetch("http://h.example/page")
        assert res["code"] == cr.ROBOTS_UNCHECKED and net.page_requests() == [], (final, res)


def test_a_robots_txt_that_could_not_be_read_because_the_page_deadline_ran_out_is_not_kept_for_the_origin(run, monkeypatch):
    import time
    monkeypatch.setattr(cr, "PAGE_DEADLINE", 0.05)
    calls = []

    class Slow(Net):
        def __call__(self, url):
            if url.endswith("/robots.txt"):
                calls.append(url)
                if len(calls) == 1:
                    time.sleep(0.2)
                    raise cr.FetchError("timed out")
            return super().__call__(url)
    net = Slow()
    eng = engine(run, net)
    first = eng.fetch("https://h.example/page")
    assert first["code"] == cr.ROBOTS_UNCHECKED and "https://h.example" not in eng._robots
    monkeypatch.setattr(cr, "PAGE_DEADLINE", 60)
    assert "source" in eng.fetch("https://h.example/page")
    assert len(calls) == 2                                    # asked again, not remembered as unreadable


def test_respect_robots_is_on_by_default(run):
    assert cr.Engine(run, http_get=Net()).respect_robots is True


# ------------------------------------------------------------------ the explicit opt-out

def test_ignore_robots_is_a_command_line_switch_that_skips_the_read_and_says_so(run, capsys):
    net = Net(robots={"h.example": (200, b"User-agent: *\nDisallow: /\n")})
    argv = ["fetch", "--run", str(run.root), "--url", "https://h.example/page"]
    rc = cr.main(argv, http_get=net)
    assert rc == 1 and json.loads(capsys.readouterr().out)["fetched"][0]["code"] == "DISALLOWED_BY_ROBOTS"
    net2 = Net(robots={"h.example": (200, b"User-agent: *\nDisallow: /\n")})
    rc = cr.main(argv + ["--ignore-robots"], http_get=net2)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and "source" in out["fetched"][0] and "ignored" in out["robots"]
    assert net2.robots_requests() == []
    assert any("--ignore-robots" in e["reason"] for e in fetch_log(run) if e["outcome"] == "robots")


def test_a_switch_lookalike_in_a_value_is_not_the_switch():
    ns = cr.build_parser().parse_args(["fetch", "--run", "r", "--url", "https://a.example/x", "--subq=--ignore-robots"])
    assert ns.ignore_robots is False and ns.subq == "--ignore-robots"


def test_the_json_arguments_say_they_take_a_path_to_a_file():
    sub = cr.build_parser()._subparsers._group_actions[0].choices
    for command, option in (("evidence", "--items"), ("plan", "--plan"), ("results", "--results")):
        action = [a for a in sub[command]._actions if option in a.option_strings][0]
        assert action.help.startswith("path to a JSON file with"), (command, action.help)


# ------------------------------------------------------------------ a redirect is checked again, robots.txt is kept per scheme

class RedirectNet(Net):
    """Like Net, but a page URL listed in moves answers from another URL (what a followed redirect looks like) and
    robots.txt answers are looked up by the whole robots URL, so http and https of one host can differ."""

    def __init__(self, robots=None, pages=None, moves=None):
        super().__init__(robots, pages)
        self.moves = moves or {}

    def __call__(self, url):
        self.requests.append(url)
        if url.endswith("/robots.txt"):
            answer = self.robots.get(url, (404, b""))
            if isinstance(answer, Exception):
                raise answer
            status, body = answer
            return {"status": status, "headers": {"content-type": "text/plain"}, "body": body, "url": url}
        final = self.moves.get(url, url)
        return {"status": 200, "headers": {"content-type": "text/html"}, "body": self.pages.get(final, PAGE), "url": final}


def test_a_redirect_to_a_path_the_site_disallows_is_discarded(run):
    net = RedirectNet(robots={"https://a.example/robots.txt": (200, b"User-agent: *\nDisallow: /private\n")},
                      moves={"https://a.example/go": "https://a.example/private/report"})
    res = engine(run, net).fetch("https://a.example/go")
    assert res["code"] == "DISALLOWED_BY_ROBOTS" and "redirected" in res["refused"] and res["final_url"].endswith("/private/report")
    assert run.source_ids() == []
    assert any(e["outcome"] == "refused" and e["url"].endswith("/private/report") for e in fetch_log(run))


def test_a_redirect_to_another_host_asks_that_host_and_the_copy_is_credited_to_it(run):
    robots = {"https://a.example/robots.txt": (404, b""), "https://b.example/robots.txt": (200, b"User-agent: *\nDisallow: /\n")}
    net = RedirectNet(robots=robots, moves={"https://a.example/go": "https://b.example/page"})
    res = engine(run, net).fetch("https://a.example/go")
    assert res["code"] == "DISALLOWED_BY_ROBOTS" and run.source_ids() == []
    assert "https://b.example/robots.txt" in net.robots_requests()
    net2 = RedirectNet(robots={}, moves={"https://a.example/go": "https://b.example/page"})
    ok = engine(run, net2).fetch("https://a.example/go")
    assert "source" in ok and run.source_meta(ok["source"])["publisher"] == "b.example"


def test_robots_txt_is_kept_per_scheme_and_host_not_per_host_alone(run):
    net = RedirectNet(robots={"http://news.example/robots.txt": (404, b""),
                              "https://news.example/robots.txt": (200, b"User-agent: *\nDisallow: /private\n")})
    eng = engine(run, net)
    assert "source" in eng.fetch("http://news.example/public")
    refused = eng.fetch("https://news.example/private")
    assert refused["code"] == "DISALLOWED_BY_ROBOTS"
    assert net.robots_requests() == ["http://news.example/robots.txt", "https://news.example/robots.txt"]
    assert net.page_requests() == ["http://news.example/public"]


# ------------------------------------------------------------------ a long list cannot make unlimited requests

def test_a_long_list_of_disallowed_hosts_stops_at_the_fetch_budget(tmp_path):
    st = cs.RunStore.create(tmp_path / "r", "Test question?", budgets={"fetches": 4})
    net = Net(robots={f"h{i}.example": (200, b"User-agent: *\nDisallow: /\n") for i in range(300)})
    eng = engine(st, net)
    out = eng.fetch_urls([f"https://h{i}.example/page" for i in range(300)])
    assert len(net.robots_requests()) == 4 and net.page_requests() == []
    assert st.meta()["stop_reason"] is None
    assert sum(1 for o in out if o.get("code") == "DISALLOWED_BY_ROBOTS") == 4
    assert "were not tried" in out[-1]["skipped"]
    with pytest.raises(cr.BudgetExceeded):
        for i in range(300, 310):
            eng.fetch(f"https://h{i}.example/page")
    assert len(net.robots_requests()) == 4
    assert st.meta()["stop_reason"] == "budget-fetches"


def test_a_long_list_of_private_addresses_is_cut_to_the_fetches_left(tmp_path, capsys):
    st = cs.RunStore.create(tmp_path / "r", "Test question?", budgets={"fetches": 3})
    net = Net()
    urls = [f"http://10.0.0.{i}/x" for i in range(1, 200)]
    out = engine(st, net).fetch_urls(urls)
    assert len(out) == 4 and all("refused" in o for o in out[:3]) and "were not tried" in out[3]["skipped"]
    assert net.requests == []
    argv = ["fetch", "--run", str(st.root)] + [a for u in urls for a in ("--url", u)]
    assert cr.main(argv, http_get=net) == 1
    assert len(json.loads(capsys.readouterr().out)["fetched"]) == 4


def test_the_robots_counter_is_kept_apart_from_the_pages_counter(run):
    net = Net()
    eng = engine(run, net)
    eng.fetch("https://a.example/one")
    eng.fetch("https://b.example/one")
    counters = run.meta()["counters"]
    assert counters["fetches"] == 2 and counters["robots"] == 2


# ------------------------------------------------------------------ the last fetch, a refused hop, a redirected robots.txt

def test_a_redirect_on_the_last_fetch_is_held_to_the_robots_ceiling_not_to_the_page_counter(tmp_path):
    """The page slot of the redirected page is already counted; reading the robots.txt of the host it ended on must not read as
    a spent page budget and stop the run."""
    st = cs.RunStore.create(tmp_path / "r", "Test question?", budgets={"fetches": 2})
    net = RedirectNet(moves={"https://a.example/two": "https://b.example/two"})
    eng = engine(st, net)
    assert "source" in eng.fetch("https://a.example/one")
    res = eng.fetch("https://a.example/two")
    assert "source" in res and st.meta()["stop_reason"] is None
    assert st.meta()["counters"]["fetches"] == 2 and st.meta()["counters"]["robots"] == 2
    with pytest.raises(cr.BudgetExceeded):
        eng.fetch("https://c.example/three")                  # the page budget is spent now, and only now


class HopNet(RedirectNet):
    """A fetcher that leaves redirects alone: a URL listed in hops answers 302 with that Location. Its ``nofollow`` is itself."""

    def __init__(self, robots=None, pages=None, hops=None):
        super().__init__(robots, pages)
        self.hops = hops or {}
        self.nofollow = self

    def __call__(self, url):
        if not url.endswith("/robots.txt") and url in self.hops:
            self.requests.append(url)
            return {"status": 302, "headers": {"location": self.hops[url]}, "body": b"", "url": url}
        return super().__call__(url)


def test_every_hop_is_checked_against_its_own_robots_txt_before_it_is_requested(run):
    robots = {"https://a.example/robots.txt": (200, b"User-agent: *\nDisallow: /secret\n")}
    net = HopNet(robots=robots, hops={"https://a.example/ok": "https://a.example/secret", "https://a.example/secret": "https://a.example/ok"})
    res = engine(run, net).fetch("https://a.example/ok")
    assert res["code"] == "DISALLOWED_BY_ROBOTS" and res["final_url"].endswith("/secret") and "redirected" in res["refused"]
    assert net.page_requests() == ["https://a.example/ok"] and run.source_ids() == []          # the disallowed hop was never requested
    assert run.meta()["counters"]["fetches"] == 1                       # the one request that was made is the one that was counted


def test_a_disallowed_middle_hop_stops_the_chain_before_an_allowed_end(tmp_path):
    st = cs.RunStore.create(tmp_path / "r", "Test question?")
    robots = {"https://a.example/robots.txt": (200, b"User-agent: *\nDisallow: /b\n")}
    net = HopNet(robots=robots, hops={"https://a.example/a": "https://a.example/b", "https://a.example/b": "https://a.example/c"})
    res = engine(st, net).fetch("https://a.example/a")
    assert res["code"] == "DISALLOWED_BY_ROBOTS" and net.page_requests() == ["https://a.example/a"]


def test_a_hop_to_another_host_and_to_another_scheme_asks_that_origin_first(run):
    robots = {"https://b.example/robots.txt": (200, b"User-agent: *\nDisallow: /\n")}
    net = HopNet(robots=robots, hops={"https://a.example/go": "https://b.example/page"})
    assert engine(run, net).fetch("https://a.example/go")["code"] == "DISALLOWED_BY_ROBOTS"
    assert net.page_requests() == ["https://a.example/go"] and "https://b.example/robots.txt" in net.robots_requests()
    net = HopNet(robots={"https://s.example/robots.txt": (200, b"User-agent: *\nDisallow: /\n")}, hops={"http://s.example/go": "https://s.example/page"})
    assert engine(run, net).fetch("http://s.example/go")["code"] == "DISALLOWED_BY_ROBOTS"
    assert net.robots_requests() == ["http://s.example/robots.txt", "https://s.example/robots.txt"]


@pytest.mark.parametrize("to", ["ftp://x.example/a", "http://10.0.0.5/a", "https://user:pw@x.example/a", "http://["])
def test_a_hop_to_an_address_the_policy_refuses_is_not_requested(run, to):
    net = HopNet(hops={"https://a.example/go": to})
    res = engine(run, net).fetch("https://a.example/go")
    assert "refused" in res and "was not requested" in res["refused"] and net.page_requests() == ["https://a.example/go"]


def test_an_https_page_that_redirects_to_http_is_not_followed(run):
    net = HopNet(hops={"https://a.example/go": "http://a.example/page"})
    res = engine(run, net).fetch("https://a.example/go")
    assert "downgrade" in res["refused"] and net.page_requests() == ["https://a.example/go"]


def test_a_chain_of_redirects_is_followed_to_the_limit_and_then_stops(run):
    hops = {f"https://a.example/{n}": f"https://a.example/{n + 1}" for n in range(20)}
    net = HopNet(hops=hops)
    res = engine(run, net).fetch("https://a.example/0")
    assert "redirects" in res["failed"] and len(net.page_requests()) == cr.MAX_REDIRECT_HOPS + 1
    net = HopNet(hops={"https://a.example/x": "https://a.example/y"}, pages={"https://a.example/y": PAGE})
    assert "source" in engine(run, net).fetch("https://a.example/x")
    assert run.meta()["counters"]["fetches"] == 2 and run.meta()["counters"]["robots"] == 2          # one slot per page (not per hop), one robots.txt per origin and engine


def test_a_robots_txt_that_is_redirected_to_another_host_could_not_be_checked(run):
    class Moved(Net):
        def __call__(self, url):
            self.requests.append(url)
            if url.endswith("/robots.txt"):
                return {"status": 200, "headers": {}, "body": b"User-agent: *\nAllow: /\n", "url": "https://elsewhere.example/robots.txt"}
            return {"status": 200, "headers": {"content-type": "text/html"}, "body": PAGE, "url": url}
    net = Moved()
    res = engine(run, net).fetch("https://a.example/page")
    assert res["code"] == cr.ROBOTS_UNCHECKED and "another host" in res["refused"] and net.page_requests() == []


class Timed(Net):
    """Records the time each request was told it had."""

    def __init__(self):
        super().__init__()
        self.told = []

    def __call__(self, url, deadline=None):
        self.told.append(deadline)
        return super().__call__(url)


def test_the_robots_txt_read_and_the_page_share_one_deadline(run):
    net = Timed()
    assert "source" in engine(run, net).fetch("https://a.example/page")
    assert len(net.told) == 2 and all(0 < t <= cr.PAGE_DEADLINE for t in net.told) and net.told[1] <= net.told[0]


def test_the_default_fetcher_has_a_variant_that_leaves_redirects_alone():
    assert cr.guarded_get.nofollow is cr.guarded_get_nofollow
    assert cr.Engine(None, http_get=cr.guarded_get).http_get_nofollow is cr.guarded_get_nofollow
    assert cr.Engine(None, http_get=lambda u: None).http_get_nofollow is None
