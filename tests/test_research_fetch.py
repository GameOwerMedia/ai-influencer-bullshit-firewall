"""research fetch: the kind of a fetched result is kept. Offline: every fetcher here is a dictionary lookup."""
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
