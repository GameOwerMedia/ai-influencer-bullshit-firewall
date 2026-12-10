"""A repository counts as found only after its existence is confirmed. Every way of "could not check" gives
UNVERIFIABLE with the reason, never REAL REPO FOUND, LIKELY REAL, an ABSORB action or a clean audit that did not run.
An unreachable post is not scored as if it were hype."""
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

from conftest import ROOT

SCRIPTS = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
BAIT = "Comment AI and I will DM you the link. Repo: github.com/acme-fictional/x"
MISSING = {"repo": "acme-fictional/x", "exists": False, "state": "missing", "reason": "GitHub answered 404: no such public repository"}
UNKNOWN = {"repo": "acme-fictional/x", "exists": False, "state": "unknown",
           "reason": "GitHub refused the request (HTTP 403 or 429, rate limit); set GITHUB_TOKEN to raise the limit"}
EXISTS = {"repo": "acme-fictional/x", "exists": True, "state": "exists", "license": "MIT", "created": "2020-01-01", "pushed": "2026-11-01",
          "stars": 50, "forks": 10, "fork": False, "archived": False, "contributors": 4, "owner": {"login": "acme-fictional", "created": "2015-01-01"}}


@pytest.fixture()
def T(aibf, monkeypatch):
    spec = importlib.util.spec_from_file_location("aibf_trace", SCRIPTS / "aibf_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "match", lambda clues, offline=False, limit_terms=4: {
        "terms": [], "candidates": mod.rank_candidates(clues, {}), "web_provider": None, "skipped": []})
    return mod


def _clean_repo(tmp_path) -> Path:
    q = tmp_path / "quarantine" / "acme-fictional__x"
    q.mkdir(parents=True)
    (q / "README.md").write_text("# x\n\nGetting started\n", encoding="utf-8")
    (q / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (q / "LICENSE").write_text("MIT\n", encoding="utf-8")
    return q


def _no_quarantine(slug, refresh=False):
    raise AssertionError("the quarantine must not be fetched here")


def _refused(msg):
    def f(slug, refresh=False):
        raise SystemExit(msg)
    return f


def _facts(monkeypatch, aibf, value):
    monkeypatch.setattr(aibf, "repo_facts", lambda slug: dict(value))


def _check(T, tmp_path, **kw):
    return T.pipeline([BAIT], out_dir=tmp_path / "o", **kw)


def _unverified(r, needle=""):
    assert r["verdict"] == "UNVERIFIABLE", r["verdict"]
    assert r["action"] == "QUARANTINE", r["action"]
    assert r["action_detail"]["stamp"] == "UNVERIFIED"
    assert needle in json.dumps(r["parts"]), (needle, r["parts"])


# ------------------------------------------------------------------ the audit's three repros and the paths around them

def test_offline_link_is_unverifiable_not_real(aibf, T, tmp_path, capsys):
    """Audit H1: `aibf check --caption "... github.com/acme-fictional/x" --offline` printed LIKELY REAL, REAL REPO FOUND and ABSORB."""
    aibf.main(["check", "--caption", BAIT, "--offline", "--out", str(tmp_path / "c")])
    out = capsys.readouterr().out
    assert "UNVERIFIABLE" in out and "LIKELY REAL" not in out
    assert "REAL REPO FOUND" not in out and "ABSORB" not in out and "clean static audit" not in out
    assert "UNVERIFIED:" in out and "offline" in out
    assert "HERE'S THE ACTUAL REPO" not in out
    r = json.loads((tmp_path / "c" / "report.json").read_text(encoding="utf-8"))
    assert r["verdict"] == "UNVERIFIABLE" and r["action"] == "QUARANTINE" and r["action_detail"]["stamp"] == "UNVERIFIED"
    assert r["match"]["candidates"][0]["state"] == "unknown"


def test_nonexistent_repo_is_unverifiable(aibf, T, tmp_path, monkeypatch):
    """GitHub answers 404 for the linked repository: a fake link is not a repository."""
    _facts(monkeypatch, aibf, MISSING)
    monkeypatch.setattr(aibf, "quarantine_fetch", _no_quarantine)
    r = _check(T, tmp_path)
    _unverified(r, "404")
    md = T.render_markdown(r)
    assert "UNVERIFIED:" in md and "REAL REPO FOUND" not in md and "LIKELY REAL" not in md and "ABSORB" not in md
    assert "audit" not in r or r["audit"] is None
    assert r["match"]["candidates"][0]["state"] == "missing"
    # Direct HF 404 + unrelated GitHub search hit must not audit the search hit or override UNVERIFIABLE.
    monkeypatch.setattr(T, "match", lambda clues, offline=False, limit_terms=4: {
        "terms": ["tool"], "web_provider": None, "skipped": [],
        "candidates": [
            {"source": "huggingface", "id": "org/no-such-model", "url": "https://huggingface.co/org/no-such-model",
             "direct": True, "state": "unchecked", "score": 86, "confidence": 0.86, "evidence": ["link"]},
            {"source": "github", "id": "other/tool", "url": "https://github.com/other/tool",
             "state": "exists", "score": 35, "confidence": 0.35, "evidence": ["search"]},
        ],
    })
    monkeypatch.setattr(T, "_http_json_status", lambda url, headers=None, timeout=20: (None, "not_found"))
    r_hf = T.pipeline(["Comment AI and I'll DM you the link. huggingface.co/org/no-such-model"], out_dir=tmp_path / "hf")
    assert r_hf["verdict"] == "UNVERIFIABLE" and r_hf["audit"] is None
    assert not any(f.startswith("AUDIT:") for f in T.report_flags(r_hf))


def test_rate_limited_and_quarantine_refused_is_unverifiable(aibf, T, tmp_path, monkeypatch):
    _facts(monkeypatch, aibf, UNKNOWN)
    monkeypatch.setattr(aibf, "quarantine_fetch", _refused("quarantine refused: download failed: HTTP 403"))
    r = _check(T, tmp_path)
    _unverified(r, "rate limit")
    assert "REAL REPO FOUND" not in T.render_markdown(r)


def test_quarantine_refused_for_an_existing_repo_is_unverifiable(aibf, T, tmp_path, monkeypatch):
    """Audit H1: a repository over the size cap (quarantine refused) got the same ABSORB as a clean one."""
    _facts(monkeypatch, aibf, EXISTS)
    monkeypatch.setattr(aibf, "quarantine_fetch", _refused("quarantine refused: archive is 150000000 bytes, over the cap of 100000000"))
    r = _check(T, tmp_path)
    assert r["verdict"] == "UNVERIFIABLE" and r["action"] == "QUARANTINE" and r["action_detail"]["stamp"] == "UNVERIFIED"
    assert "audit did not complete" in json.dumps(r["parts"]) and "over the cap" in json.dumps(r["parts"])
    md = T.render_markdown(r)
    assert "REAL REPO FOUND" not in md and "AUDIT:" not in md and "ABSORB" not in md and "clean static audit" not in md
    assert r["audit"] is None
    # High bait + provenance + reputation must still stay UNVERIFIABLE when audit_failure is set.
    cands = [{"source": "github", "id": "acme-fictional/x", "direct": True, "state": "exists", "confidence": 0.99}]
    b = T.bullshit_level(
        "Comment AI and I'll DM you the link. This changes everything. RIP developer. 99% of people.",
        [{"kind": "github_repo", "value": "acme-fictional/x"}], cands, None, False,
        provenance={"points": 150, "signals": [{"signal": "very young repository", "points": 40}]},
        reputation={"points": 149, "summary": "@hype"},
        audit_failure="quarantine refused: archive too large",
    )
    assert b["verdict"] == "UNVERIFIABLE" and not any(p["part"] == "provenance of the best match" for p in b["parts"])


def test_unreachable_post_is_not_scored(aibf, T, tmp_path, monkeypatch):
    """Audit M8: an unreachable post scored 300 / 999 with the action "OVERSOLD: no repository or model was found"."""
    monkeypatch.setattr(T, "fetch_page", lambda url, browser="auto": {"ok": False, "tried": [], "blocked": "HTTP 403"})
    monkeypatch.setattr(T, "clip", lambda *a, **k: {"status": "BLOCKED_BY_SITE"})
    monkeypatch.setattr(T, "capture_shots", lambda *a, **k: {"status": "BLOCKED_BY_SITE", "files": [], "tried": [], "stealth": False})
    r = T.pipeline(["https://social.example/p/123"], out_dir=tmp_path / "o")
    assert r["verdict"] == "UNREACHABLE" and r["bullshit_level"] is None and r["status"] == "BLOCKED_BY_SITE"
    assert r["action"] == "QUARANTINE" and r["action_detail"]["stamp"] == "UNREACHABLE"
    assert "OVERSOLD" not in json.dumps(r["action_detail"]) and "no repository" not in json.dumps(r)
    md = T.render_markdown(r)
    assert "not scored" in md and "/ 999" not in md and "NO REPO" not in md
    assert (tmp_path / "o" / "report.json").exists()


def test_unreachable_post_with_pasted_text_is_scored(aibf, T, tmp_path, monkeypatch):
    monkeypatch.setattr(T, "fetch_page", lambda url, browser="auto": {"ok": False, "tried": [], "blocked": "HTTP 403"})
    monkeypatch.setattr(T, "clip", lambda *a, **k: {"status": "BLOCKED_BY_SITE"})
    monkeypatch.setattr(T, "capture_shots", lambda *a, **k: {"status": "BLOCKED_BY_SITE", "files": [], "tried": [], "stealth": False})
    r = T.pipeline(["https://social.example/p/123"], caption="Comment AI and I'll DM you the link", out_dir=tmp_path / "o", offline=False)
    assert r["bullshit_level"] >= 350 and r["verdict"] == "OVERSOLD"


# ------------------------------------------------------------------ the positive path still works

def test_confirmed_and_clean_is_real_and_absorbed(aibf, T, tmp_path, monkeypatch):
    _facts(monkeypatch, aibf, EXISTS)
    monkeypatch.setattr(aibf, "quarantine_fetch", lambda slug, refresh=False: (_clean_repo(tmp_path), {"method": "test"}))
    r = _check(T, tmp_path)
    assert r["verdict"].startswith("LIKELY REAL"), r
    assert r["audit"]["verdict"] == "CLEAN"
    assert r["action"] == "ABSORB" and r["action_detail"]["stamp"] == "OK"
    md = T.render_markdown(r)
    assert "REAL REPO FOUND: acme-fictional/x" in md and "AUDIT: CLEAN" in md and "UNVERIFIED" not in md
    assert r["match"]["candidates"][0]["state"] == "exists"


def test_without_an_audit_nothing_is_absorbed(aibf, T, tmp_path, monkeypatch):
    _facts(monkeypatch, aibf, EXISTS)
    monkeypatch.setattr(aibf, "quarantine_fetch", _no_quarantine)
    r = _check(T, tmp_path, do_audit=False)
    assert r["verdict"].startswith("LIKELY REAL")          # the repository exists (GitHub said so) ...
    assert r["action"] == "QUARANTINE" and r["action_detail"]["stamp"] == "NOT AUDITED"   # ... but nothing was audited
    assert "clean" not in r["action_detail"]["why"]


def test_an_extracted_archive_confirms_existence_when_the_api_is_rate_limited(aibf, T, tmp_path, monkeypatch):
    _facts(monkeypatch, aibf, UNKNOWN)
    monkeypatch.setattr(aibf, "quarantine_fetch", lambda slug, refresh=False: (_clean_repo(tmp_path), {"method": "test"}))
    r = _check(T, tmp_path)
    top = r["match"]["candidates"][0]
    assert top["state"] == "exists" and top["confirmed_by"] == "archive"
    assert r["verdict"].startswith("LIKELY REAL")
    assert r["action"] != "ABSORB"                        # no facts, so the licence is unknown: not a free pass


# ------------------------------------------------------------------ the pieces

def test_a_link_alone_is_not_a_repository(T):
    clues = T.extract_clues({"caption": BAIT})
    cands = T.rank_candidates(clues, {})
    assert cands[0]["id"] == "acme-fictional/x" and cands[0]["direct"] and cands[0]["state"] == "unchecked"
    b = T.bullshit_level(BAIT, clues, cands, None, False)
    assert b["verdict"] == "UNVERIFIABLE" and any(p["part"] == "source not confirmed" and p["points"] == 0 for p in b["parts"])
    assert not any(p["part"].startswith("no repository") for p in b["parts"])


def test_a_search_hit_is_an_answer_but_a_web_result_is_not(T):
    clues = T.extract_clues({"caption": "github.com/acme-fictional/x"})
    rows = {"x": [{"source": "github", "id": "acme-fictional/x", "url": "u"},
                  {"source": "web-searxng", "id": "https://blog.example/x", "url": "https://blog.example/x"}]}
    ranked = {c["id"]: c for c in T.rank_candidates(clues, rows)}
    assert ranked["acme-fictional/x"]["state"] == "exists"
    assert ranked["https://blog.example/x"]["state"] == "unchecked"


def test_confirm_candidates_states(aibf, T, tmp_path, monkeypatch):
    answers = {"a/yes": EXISTS, "a/no": MISSING, "a/rate": UNKNOWN}
    monkeypatch.setattr(aibf, "repo_facts", lambda slug: dict(answers[slug]))
    clues = T.extract_clues({"c": "github.com/a/yes github.com/a/no github.com/a/rate"})
    got = {c["id"]: c for c in T.confirm_candidates(T.rank_candidates(clues, {}))}
    assert got["a/yes"]["state"] == "exists" and got["a/no"]["state"] == "missing" and got["a/rate"]["state"] == "unknown"
    assert "404" in got["a/no"]["reason"] and "rate limit" in got["a/rate"]["reason"]
    off = T.confirm_candidates(T.rank_candidates(clues, {}), offline=True)
    assert {c["state"] for c in off} == {"unknown"} and all("offline" in c["reason"] for c in off)
    # Invalid normalized slug (e.g. github.com/foo/..) must stay unknown and not abort pipeline with SystemExit.
    r_inv = T.pipeline(["Check github.com/foo/.. right now"], out_dir=tmp_path / "inv")
    assert r_inv["verdict"] == "UNVERIFIABLE" and r_inv["match"]["candidates"][0]["state"] == "unknown"


def test_hugging_face_links_are_checked_too(aibf, T, monkeypatch):
    clues = T.extract_clues({"c": "huggingface.co/acme-fictional/model-x huggingface.co/spaces/acme-fictional/gone"})
    seen = []

    def fake(url, headers=None, timeout=20):
        seen.append(url)
        return ({"id": "acme-fictional/model-x"}, "ok") if "models" in url else (None, "not_found")

    monkeypatch.setattr(T, "_http_json_status", fake)
    got = {c["id"]: c["state"] for c in T.confirm_candidates(T.rank_candidates(clues, {}))}
    assert got == {"acme-fictional/model-x": "exists", "spaces/acme-fictional/gone": "missing"}
    assert any(u.endswith("/api/models/acme-fictional/model-x") for u in seen) and any(u.endswith("/api/spaces/acme-fictional/gone") for u in seen)


@pytest.mark.parametrize("code,state,word", [(404, "missing", "404"), (403, "unknown", "rate limit"), (429, "unknown", "rate limit"),
                                              (500, "unknown", "http_500")])
def test_repo_facts_tells_a_missing_repo_from_a_failed_call(aibf, monkeypatch, code, state, word):
    monkeypatch.delenv("AIBF_NO_GH", raising=False)
    monkeypatch.setenv("AIBF_GH_CACHE_TTL", "0")
    monkeypatch.setattr(aibf, "which", lambda n: None)

    class Op:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))

    monkeypatch.setattr(aibf, "_OPENER", Op())
    f = aibf.repo_facts("acme-fictional/x")
    assert f["exists"] is False and f["state"] == state and word in f["reason"]


def test_repo_facts_when_github_cannot_be_reached(aibf, monkeypatch):
    monkeypatch.delenv("AIBF_NO_GH", raising=False)
    monkeypatch.setenv("AIBF_GH_CACHE_TTL", "0")
    monkeypatch.setattr(aibf, "which", lambda n: None)

    class Op:
        def open(self, req, timeout=None):
            raise OSError("network is down")

    monkeypatch.setattr(aibf, "_OPENER", Op())
    f = aibf.repo_facts("acme-fictional/x")
    assert f["state"] == "unknown" and "unreachable" in f["reason"]


def test_flags_and_closing_stamp_follow_the_state(T):
    bait = {"part": "bait phrasing in the post", "points": 100, "evidence": ["comment AI"]}
    ok = {"bullshit_level": 100, "verdict": "LIKELY REAL", "parts": [bait],
          "match": {"candidates": [{"source": "github", "id": "a/b", "confidence": 0.9, "state": "exists", "evidence": []}]}}
    assert "REAL REPO FOUND: a/b" in T.report_flags(ok) and T.closing_stamp(ok)
    for state in ("unchecked", "unknown", "missing"):
        r = dict(ok, match={"candidates": [{"source": "github", "id": "a/b", "confidence": 0.9, "state": state, "evidence": []}]})
        assert not any(f.startswith("REAL REPO FOUND") for f in T.report_flags(r)), state
    un = dict(ok, parts=[bait, {"part": "source not confirmed", "points": 0, "evidence": ["a/b: offline"]}])
    assert any(f.startswith("UNVERIFIED") for f in T.report_flags(un)) and T.closing_stamp(un) == ""
