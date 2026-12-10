"""Builds a run folder from the stored fictional pages, offline, through the real engine.

Pages and claims are fictional: invented outlets on reserved domains, invented people and companies.
Used by test_core.py and catch_rate.py. No network: http_get is a dictionary lookup.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str((Path(__file__).resolve().parents[2] / "skills" / "ai-influencer-bullshit-firewall" / "scripts")))

import aibf_research  # noqa: E402
import aibf_store  # noqa: E402

FIX = HERE / "fixtures"
PLAN = {"subquestions": [
    {"id": "Q1", "question": "When did the Harbor Bridge open?", "queries": ["harbor bridge opening date"]},
    {"id": "Q2", "question": "How large is the bridge and what did it cost?", "queries": ["harbor bridge length cost"]},
    {"id": "Q3", "question": "What is the population of Marlowe Bay?", "queries": ["marlowe bay population 2023"]},
    {"id": "Q4", "question": "How did Acme Fictional Corp perform in 2023?", "queries": ["acme fictional corp revenue"]},
    {"id": "Q5", "question": "What are the facts about Lake Verne?", "queries": ["lake verne depth"]},
    {"id": "Q6", "question": "Who designed the Harbor Bridge?", "queries": ["harbor bridge architect"]},
]}


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def fake_http_get(manifest: list[dict]):
    pages = {m["url"]: (FIX / "pages" / f"{m['slug']}.html").read_bytes() for m in manifest}

    def get(url):
        if url.endswith("/robots.txt"):
            return {"status": 404, "headers": {"Content-Type": "text/plain"}, "body": b"", "url": url}
        if url not in pages:
            raise aibf_research.FetchRefused("not in the offline fixture set")
        return {"status": 200, "headers": {"Content-Type": "text/html; charset=utf-8"}, "body": pages[url], "url": url}
    return get


def answering_robots_404(get):
    """Wrap an offline fetcher so that /robots.txt answers 404 (no rules); every other URL goes to the wrapped one."""
    def wrapped(url):
        if url.endswith("/robots.txt"):
            return {"status": 404, "headers": {"Content-Type": "text/plain"}, "body": b"", "url": url}
        return get(url)
    return wrapped


class Fixture:
    """The built run: .store, .engine, .sid (slug -> S#), .ev (key -> (S#, e#)), .claims, .evidence_rows."""

    def __init__(self, root: Path | None = None, window_from: str = "2024-01-01"):
        self.tmp = None
        if root is None:
            self.tmp = tempfile.TemporaryDirectory(prefix="core-fixture-")
            root = Path(self.tmp.name) / "run"
        self.manifest = json.loads((FIX / "pages" / "manifest.json").read_text(encoding="utf-8"))
        self.store = aibf_store.RunStore.create(root, "What do the sources say about the Harbor Bridge, Acme Fictional Corp "
                                                      "and Lake Verne?", "en", {"from": window_from})
        self.store.set_plan(PLAN)
        self.engine = aibf_research.Engine(self.store, http_get=fake_http_get(self.manifest))
        self.sid: dict[str, str] = {}
        for m in self.manifest:
            res = self.engine.fetch(m["url"], kind=m.get("kind", ""))
            assert "source" in res, (m["slug"], res)
            self.sid[m["slug"]] = res["source"]
        self.ev: dict[str, tuple[str, str]] = {}
        self.evidence_rows = load_jsonl(FIX / "evidence.jsonl")
        for row in self.evidence_rows:
            item = self.engine.add_evidence(self.sid[row["page"]], row["claim"], row["span"], row["subq"],
                                            check_injection=not row.get("unchecked_injection"))
            self.ev[row["key"]] = (item["source"], item["id"])
        self.claims = load_jsonl(FIX / "claims.jsonl")

    def cite(self, sentence: str) -> str:
        """Replace [@page:key] and [@page/page:key] (a mismatched pair) by real [S#:e#] ids."""
        def mismatch(m):
            return f"[{self.sid[m.group(1)]}:{self.ev[m.group(2)][1]}]"

        def plain(m):
            s, e = self.ev[m.group(1)]
            return f"[{s}:{e}]"
        sentence = re.sub(r"\[@([a-z0-9]+)/([a-z0-9]+:[a-z0-9]+)\]", mismatch, sentence)
        return re.sub(r"\[@([a-z0-9]+:[a-z0-9]+)\]", plain, sentence)

    def close(self):
        if self.tmp:
            self.tmp.cleanup()
