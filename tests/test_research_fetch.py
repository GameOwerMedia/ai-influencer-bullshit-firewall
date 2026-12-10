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


def test_a_robots_txt_cut_at_the_size_limit_drops_its_last_line(run):
    head = b"User-agent: *\n"
    tail = b"Disallow: /secret\n"
    fill = cr.MAX_ROBOTS_BYTES - len(head) - len(b"Disallow: /")
    body = head + b"#" * (fill - 1) + b"\n" + tail           # the cut lands inside the last rule and leaves "Disallow: /"
    assert len(body) > cr.MAX_ROBOTS_BYTES
    net = Net(robots={"h.example": (200, body)})
    assert "source" in engine(run, net).fetch("https://h.example/page")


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
