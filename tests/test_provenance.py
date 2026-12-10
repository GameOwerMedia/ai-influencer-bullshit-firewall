"""Phase-3 provenance: GitHub Link-header pagination, the answer cache, AIBF_NO_GH, and part D of the level."""
import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


@pytest.fixture()
def T(tmp_path, monkeypatch):
    monkeypatch.setenv("AIBF_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AIBF_NO_GH", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    spec = importlib.util.spec_from_file_location("aibf_trace", SCRIPTS / "aibf_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = mod
    spec.loader.exec_module(mod)
    return mod


class Resp:
    def __init__(self, data, link=None, status=200):
        self.body, self.headers, self.status = json.dumps(data).encode(), {"Link": link} if link else {}, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_parse_link_next(T):
    E = T.E
    link = '<https://api.github.com/repositories/1/contributors?page=2>; rel="next", <https://api.github.com/repositories/1/contributors?page=5>; rel="last"'
    assert E.parse_link_next(link) == "https://api.github.com/repositories/1/contributors?page=2"
    assert E.parse_link_next('<https://evil.example/x?page=2>; rel="next"') is None
    assert E.parse_link_next(None) is None


def test_pages_follow_the_link_header_and_are_cached(T):
    E = T.E
    calls = []

    def opener(req, timeout=30):
        calls.append(req.full_url)
        if "page=2" in req.full_url:
            return Resp([{"login": "c"}])
        return Resp([{"login": "a"}, {"login": "b"}], '<https://api.github.com/repos/o/r/contributors?per_page=100&page=2>; rel="next"')

    items = E.gh_api_pages("repos/o/r/contributors", opener=opener)
    assert [i["login"] for i in items] == ["a", "b", "c"] and len(calls) == 2
    assert "per_page=100" in calls[0]

    def boom(req, timeout=30):
        raise AssertionError("the cache should answer")

    assert E.gh_api_pages("repos/o/r/contributors", opener=boom) == items


def test_pages_stop_at_max_pages(T):
    E = T.E
    opener = lambda req, timeout=30: Resp([1], '<https://api.github.com/x?page=9>; rel="next"')
    assert E.gh_api_pages("repos/o/many", max_pages=3, opener=opener) == [1, 1, 1]


def test_no_gh_turns_github_off(T, monkeypatch):
    E = T.E
    monkeypatch.setenv("AIBF_NO_GH", "1")
    monkeypatch.setattr(E, "_gh_api_live", lambda p: pytest.fail("network used"))
    assert E.gh_disabled()
    assert E.gh_api("repos/o/r") is None
    assert E.gh_api_pages("repos/o/r/contributors", opener=lambda *a, **k: pytest.fail("network used")) is None
    assert E.repo_facts("o/r")["exists"] is False and "AIBF_NO_GH" in E.repo_facts("o/r")["skipped"]
    assert T.github_search("anything") == [] and T.github_code_search("anything") == []
    monkeypatch.setenv("AIBF_NO_GH", "0")
    assert not E.gh_disabled()


def test_gh_api_caches_successful_answers_only(T, monkeypatch):
    E = T.E
    answers = iter([None, {"full_name": "o/r"}])
    monkeypatch.setattr(E, "_gh_api_live", lambda p: next(answers))
    assert E.gh_api("repos/o/r") is None
    assert E.gh_api("repos/o/r") == {"full_name": "o/r"}
    monkeypatch.setattr(E, "_gh_api_live", lambda p: pytest.fail("cache miss"))
    assert E.gh_api("repos/o/r") == {"full_name": "o/r"}


def test_provenance_points_and_cap(T):
    today = dt.date(2026, 12, 9)
    facts = {"exists": True, "created": "2026-12-01", "pushed": "2026-12-08", "stars": 5000, "forks": 10, "license": None,
             "fork": True, "parent": "acme-someone/original", "contributors": 1,
             "owner": {"login": "fresh", "created": "2026-11-20"}}
    p = T.provenance(facts, {"trust_signals": [{"signal": "release binaries without source"}]}, today=today)
    names = {s["signal"] for s in p["signals"]}
    assert {"very young repository", "owner account is new", "stars far above forks", "fork of another repository",
            "no recognised licence", "single contributor", "release binaries without source"} <= names
    assert p["points"] == 150 and p["checked"]
    old = T.provenance({"exists": True, "created": "2015-01-01", "pushed": "2016-01-01", "license": "MIT", "archived": True}, today=today)
    assert {s["signal"] for s in old["signals"]} == {"no push for over a year", "archived"} and old["points"] == 30
    assert T.provenance({"exists": False})["points"] == 0


def test_provenance_is_part_d_of_the_level(T):
    prov = {"points": 70, "signals": [{"signal": "owner account is new", "points": 40}, {"signal": "stars far above forks", "points": 30}]}
    confirmed = [{"source": "github", "id": "o/r", "direct": True, "state": "exists", "confidence": 0.99}]
    b = T.bullshit_level("", [{"kind": "github_repo", "value": "o/r"}], confirmed, None, False, provenance=prov)
    assert b["bullshit_level"] == 70
    assert b["parts"][0]["part"] == "provenance of the best match"
