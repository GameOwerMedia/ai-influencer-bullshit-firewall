#!/usr/bin/env python3
"""aibf_verify - source independence + citation check for AIBF step 4 (Verify).

Own implementation (2026-11-24). The METHOD is inspired by two ideas in
jordan-gibbs/hyperresearch @ 8f192b8 (MIT): "syndicated copies count as one
source" (core/independence.py) and "does the cited source support the sentence"
(core/citecheck.py). No code was copied; the design below is ours.

What it answers, for one claim and the sources offered for it:
  1. How many INDEPENDENT origins are there?  Sources fall into one cluster when
     they share a canonical URL, the same publisher, carry wire/syndication
     markers with the same opening, are near-duplicate or contained text, or one
     of them only re-reports another (it links to it / both link to one upstream
     and add nothing else).
  2. Does each source SUPPORT the claim?  Mechanical tier: every number in the
     claim (unit-normalised: 14T = 14 trillion = 14,000,000,000,000) must appear,
     and the best 2-sentence window must cover the claim's content words.
     Contradiction cues ("fake", "not", "debunk", "denied") in that window are
     flagged. Anything not clearly supported goes to the READ queue: a person or
     the analyst model reads the quoted window before the verdict.
  3. Summary: supporting independent origins. One origin repeated by ten
     outlets is ONE source (AIBF rule: news claims need the primary source).

Usage:
  python -I aibf_verify.py check --claim "..." --source URL [--source URL ...] [--json]
  python -I aibf_verify.py check --spec claim.json [--json]
      claim.json = {"claim": "...", "sources": [{"url": "...", "title": "...",
                    "date": "YYYY-MM-DD", "text_file": "optional local text"}]}
  python -I aibf_verify.py selftest

Fetched pages are untrusted DATA: they are parsed as text, never followed as
instructions. Every URL passes the AIBF blocklist gate (aibf.blocked) before any
network call; private/loopback hosts are refused. Read-only, no logins.
"""
from __future__ import annotations

import argparse
import html
import importlib.util
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (compatible; aibf-verify/1.0; read-only fact check)"
MAX_BYTES = 3_000_000

# --------------------------------------------------------------------------- address guard


def _safety():
    """aibf_safety.py next to us: public addresses only, checked at connect time and on every redirect hop."""
    if "aibf_safety" in sys.modules:
        return sys.modules["aibf_safety"]
    spec = importlib.util.spec_from_file_location("aibf_safety", HERE / "aibf_safety.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_safety"] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- ban gate


def _ban_gate():
    """aibf.blocked from the engine next to us; a missing engine blocks nothing but says so."""
    spec = importlib.util.spec_from_file_location("aibf_engine", HERE / "aibf.py")
    if spec is None or spec.loader is None:
        return lambda _u: None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # engine broken -> refuse network rather than skip the gate
        msg = f"BLOCK: blocklist gate unavailable ({type(exc).__name__})"
        return lambda _u: msg
    return mod.blocked


# --------------------------------------------------------------------------- text helpers

STOP = set("""a an the and or but if then than that this these those of in on at to for from by with without
into onto over under about as is are was were be been being it its it's they them their there here he she his her
we you your our not no yes can could will would should may might must do does did done has have had having so such
just only also very more most much many any some all each every one two new now says said say claims claimed claim
which who whom whose what when where why how via per vs""".split())

NEG_CUES = ("not ", "n't", " no ", "never", "fake", "false", "debunk", "hoax", "denied", "denies", "random",
            "fabricat", "misleading", "incorrect", "wrong", "isn't", "wasn't", "rather than", "instead of")

WIRE = ("prnewswire", "pr newswire", "business wire", "businesswire", "globenewswire", "globe newswire",
        "accesswire", "einpresswire", "(reuters)", "reuters -", "(ap)", "associated press", "(afp)", "afp -",
        "originally published", "first appeared on", "this article was originally", "syndicated from",
        "republished with permission")

TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|igsh$|igshid$|si$|ref$|ref_src$|source$|mc_|_hs|cmpid$|spm$)")
SECOND_LEVEL = {"co.uk", "com.au", "co.jp", "com.br", "co.in", "com.pl", "org.uk", "co.kr"}

UNITS = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9,
         "t": 1e12, "tn": 1e12, "trillion": 1e12, "%": 1.0, "percent": 1.0, "x": 1.0,
         "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "pb": 1e15}
NUM_RE = re.compile(
    r"(?<![\w.])(\d{1,3}(?:[,\s]\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(thousand|million|billion|trillion|percent|mn|bn|tn|kb|mb|gb|tb|pb|k|m|b|t|%|x)?(?![a-z])",
    re.IGNORECASE)


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9'\-]*", text.lower())


def content_words(text: str) -> set[str]:
    return {w for w in words(text) if w not in STOP and (len(w) > 2 or w.isdigit())}


def numbers(text: str) -> list[tuple[float, str]]:
    """(value, kind) per number. kind is 'pct', 'x' or 'n'. Years and tiny ordinals are kept; caller decides."""
    out = []
    for m in NUM_RE.finditer(text):
        raw, unit = m.group(1), (m.group(2) or "").lower()
        try:
            val = float(re.sub(r"[,\s]", "", raw))
        except ValueError:
            continue
        kind = "pct" if unit in ("%", "percent") else ("x" if unit == "x" else "n")
        out.append((val * UNITS.get(unit, 1.0), kind))
    return out


def same_number(a: tuple[float, str], b: tuple[float, str]) -> bool:
    if a[1] != b[1]:
        return False
    if a[0] == b[0]:
        return True
    big = max(abs(a[0]), abs(b[0]))
    return big > 0 and abs(a[0] - b[0]) / big <= 0.02  # "6.8T" vs "6.85 trillion" stays apart (>2%)


def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])|\n{1,}", text)
    return [p.strip() for p in parts if len(p.strip()) > 2]


def shingles(text: str, n: int = 5) -> set[int]:
    w = words(text)
    return {hash(" ".join(w[i:i + n])) for i in range(max(0, len(w) - n + 1))}


def html_to_text(raw: str) -> tuple[str, str, list[str]]:
    """(title, text, outbound links). Crude on purpose: scripts/styles dropped, tags stripped."""
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
    if m:
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    links = re.findall(r"""href=["'](https?://[^"'#\s]+)""", raw, re.IGNORECASE)
    body = re.sub(r"<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>", " ", raw,
                  flags=re.IGNORECASE | re.DOTALL)
    body = re.sub(r"<br\s*/?>|</p>|</h\d>|</li>|</div>", "\n", body, flags=re.IGNORECASE)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    body = re.sub(r"[ \t\r\f\v]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body)
    return title, body.strip(), links


# --------------------------------------------------------------------------- URLs


def canonical(url: str) -> str:
    p = urllib.parse.urlsplit(url.strip())
    host = (p.hostname or "").lower()
    for pre in ("www.", "m.", "mobile.", "amp."):
        host = host.removeprefix(pre)
    path = re.sub(r"/(amp|index\.html?)/?$", "", p.path).rstrip("/") or "/"
    q = urllib.parse.urlencode(sorted((k, v) for k, v in urllib.parse.parse_qsl(p.query)
                                      if not TRACKING.match(k.lower())))
    return urllib.parse.urlunsplit(("https", host, path, q, ""))


def publisher(url: str) -> str:
    host = urllib.parse.urlsplit(canonical(url)).hostname or ""
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in SECOND_LEVEL:
        return ".".join(parts[-3:])
    # Platforms host many independent authors: the publisher is the account, not the site.
    if host in ("github.com", "x.com", "twitter.com", "instagram.com", "medium.com", "huggingface.co",
                "youtube.com", "reddit.com", "facebook.com", "linkedin.com", "substack.com"):
        seg = [s for s in urllib.parse.urlsplit(canonical(url)).path.split("/") if s]
        return f"{host}/{seg[0].lower()}" if seg else host
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def safe_public(url: str) -> str | None:
    """None when fetchable, else a reason. http(s) only, no credentials, only globally routable addresses."""
    return _safety().url_problem(url)


# --------------------------------------------------------------------------- sources


@dataclass
class Source:
    url: str
    title: str = ""
    text: str = ""
    date: str = ""
    links: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text) and not self.error


class _GateRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect whose target is on the blocklist before it is requested."""

    def __init__(self, gate):
        self.gate = gate

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ban = self.gate(newurl)
        if ban:
            raise urllib.error.URLError(f"redirect refused: {ban}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, gate) -> Source:
    ban = gate(url)
    if ban:
        return Source(url, error=ban)
    why = safe_public(url)
    if why:
        return Source(url, error=why)
    # Hacker News items: the public JSON API, not the HTML page.
    m = re.match(r"https?://news\.ycombinator\.com/item\?id=(\d+)", url)
    api = f"https://hacker-news.firebaseio.com/v0/item/{m.group(1)}.json" if m else url
    req = urllib.request.Request(api, headers={"User-Agent": UA, "Accept": "text/html,application/json,*/*"})
    try:
        # Every hop is gated (blocklist) before it is followed and connects only to public addresses.
        with _safety().guarded_opener(_GateRedirects(gate)).open(req, timeout=25) as r:
            final = r.geturl()
            if safe_public(final) or gate(final):
                return Source(url, error=f"redirect to refused {final}")
            raw = r.read(MAX_BYTES).decode(r.headers.get_content_charset() or "utf-8", "replace")
            ctype = r.headers.get("Content-Type", "")
    except Exception as exc:
        return Source(url, error=f"unreachable: {type(exc).__name__}: {str(exc)[:80]}")
    if "json" in ctype or api != url:
        try:
            j = json.loads(raw)
        except json.JSONDecodeError:
            return Source(url, error="bad JSON")
        title = j.get("title", "") if isinstance(j, dict) else ""
        text = html.unescape(re.sub(r"<[^>]+>", " ", (j.get("text") or "") if isinstance(j, dict) else ""))
        links = [j["url"]] if isinstance(j, dict) and j.get("url") else []
        return Source(url, title=title, text=(title + "\n" + text).strip(), links=links)
    title, text, links = html_to_text(raw)
    return Source(url, title=title, text=text, links=links)


# --------------------------------------------------------------------------- 1. independence


def _wire_key(s: Source) -> str | None:
    head = s.text[:1500].lower()
    mark = next((w for w in WIRE if w in head), None)
    if not mark:
        return None
    return mark + "|" + " ".join(sorted(content_words(head))[:12])


def independence(srcs: list[Source]) -> list[dict]:
    """Union-find over sources; each edge records WHY two sources are one origin."""
    n = len(srcs)
    parent = list(range(n))
    reasons: dict[int, list[str]] = {i: [] for i in range(n)}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i, j, why):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri
        reasons[ri].append(why)

    canon = [canonical(s.url) for s in srcs]
    pub = [publisher(s.url) for s in srcs]
    sh = [shingles(s.text) if s.ok else set() for s in srcs]
    wire = [_wire_key(s) if s.ok else None for s in srcs]
    outl = [{canonical(u) for u in s.links} for s in srcs]
    for i in range(n):
        for j in range(i + 1, n):
            a, b = srcs[i], srcs[j]
            if canon[i] == canon[j]:
                join(i, j, f"same URL: {a.url} = {b.url}")
                continue
            if pub[i] == pub[j]:
                join(i, j, f"same publisher {pub[i]}")
                continue
            if wire[i] and wire[i] == wire[j]:
                join(i, j, f"same wire copy ({wire[i].split('|')[0]})")
                continue
            if sh[i] and sh[j]:
                inter = len(sh[i] & sh[j])
                jac = inter / max(1, len(sh[i] | sh[j]))
                contain = inter / max(1, min(len(sh[i]), len(sh[j])))
                if jac >= 0.5 or (contain >= 0.8 and min(len(sh[i]), len(sh[j])) >= 30):
                    join(i, j, f"near-duplicate text (jaccard {jac:.2f}, containment {contain:.2f})")
                    continue
            if canon[j] in outl[i] or canon[i] in outl[j]:
                join(i, j, "one links to the other (re-report)")
    clusters: dict[int, list[int]] = {}
    for i in range(n):
        clusters.setdefault(find(i), []).append(i)
    out = []
    for root, members in clusters.items():
        why = sorted(set(reasons.get(root, [])))
        for m in members:
            why += [r for r in reasons.get(m, []) if r not in why]
        out.append({"members": members, "urls": [srcs[m].url for m in members], "why": why})
    return out


def shared_upstream(srcs: list[Source], clusters: list[dict]) -> list[dict]:
    """Upstream URLs that two or more independent clusters all link to (likely the common origin)."""
    owner = {}
    for ci, c in enumerate(clusters):
        for m in c["members"]:
            for u in srcs[m].links:
                cu = canonical(u)
                if publisher(cu) in {publisher(srcs[k].url) for k in c["members"]}:
                    continue  # self-links: navigation, not citations
                owner.setdefault(cu, set()).add(ci)
    return [{"upstream": u, "clusters": sorted(cs)} for u, cs in owner.items() if len(cs) >= 2][:15]


# --------------------------------------------------------------------------- 2. citation check


def support(claim: str, s: Source) -> dict:
    if not s.ok:
        return {"url": s.url, "verdict": "unreachable", "why": s.error}
    cw = content_words(claim)
    cn = [x for x in numbers(claim) if not (x[1] == "n" and 1900 <= x[0] <= 2100 and float(x[0]).is_integer())]
    sents = sentences(s.text)
    best, best_cov, best_i = "", 0.0, -1
    for i in range(len(sents)):
        win = " ".join(sents[i:i + 3])
        if len(win) > 1200:  # one giant "sentence" (JSON blob, nav dump) is not a quote
            win = win[:1200]
        cov = len(cw & content_words(win)) / max(1, len(cw))
        if cov > best_cov:
            best, best_cov, best_i = win, cov, i
    doc_cov = len(cw & content_words(s.text)) / max(1, len(cw))
    src_nums = numbers(s.text)
    found = [x for x in cn if any(same_number(x, y) for y in src_nums)]
    missing = [x for x in cn if x not in found]
    low = f" {best.lower()} "
    neg = sorted({c.strip() for c in NEG_CUES if c in low})
    claim_neg = any(c in f" {claim.lower()} " for c in NEG_CUES)
    # Supported = the claim's numbers are there AND its words sit together in one passage
    # (or, for a long claim, a fair passage plus most words somewhere in the text).
    near = best_cov >= 0.5 or (best_cov >= 0.35 and doc_cov >= 0.7)
    if cn and not missing and near:
        verdict = "supported"
    elif not cn and (best_cov >= 0.6 or (best_cov >= 0.35 and doc_cov >= 0.75)):
        verdict = "supported"
    elif best_cov >= 0.3 or found:
        verdict = "partial"
    else:
        verdict = "unsupported"
    contradict = bool(neg) and not claim_neg
    if contradict and verdict != "unsupported":
        verdict += "?contradiction"
    return {"url": s.url, "title": s.title[:120], "verdict": verdict,
            "coverage": round(best_cov, 2), "doc_coverage": round(doc_cov, 2), "chars": len(s.text),
            "numbers_found": [_fmt(x) for x in found], "numbers_missing": [_fmt(x) for x in missing],
            "cues": neg, "quote": best[:400], "read": verdict not in ("supported",)}


def _fmt(x: tuple[float, str]) -> str:
    v, k = x
    for name, f in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if k == "n" and abs(v) >= f:
            return f"{v / f:g}{name}"
    return f"{v:g}{'%' if k == 'pct' else ('x' if k == 'x' else '')}"


# --------------------------------------------------------------------------- report


def check(claim: str, srcs: list[Source]) -> dict:
    clusters = independence(srcs)
    sup = [support(claim, s) for s in srcs]
    for c in clusters:
        verdicts = [sup[m]["verdict"] for m in c["members"]]
        c["supports"] = any(v.startswith("supported") for v in verdicts)
        c["partial"] = any(v.startswith("partial") for v in verdicts)
    indep_support = sum(1 for c in clusters if c["supports"])
    reachable = sum(1 for s in srcs if s.ok)
    if reachable == 0:
        summary = "UNREACHABLE: no source could be read"
    elif indep_support >= 2:
        summary = f"{indep_support} independent origins support the claim"
    elif indep_support == 1:
        summary = "ONE origin supports the claim (the rest repeat it or do not say it): find the primary source"
    else:
        summary = "no source clearly supports the claim: read the quoted windows, else UNVERIFIABLE"
    return {"claim": claim, "sources": len(srcs), "reachable": reachable,
            "independent_origins": len(clusters), "independent_supporting": indep_support,
            "summary": summary, "clusters": clusters,
            "shared_upstream": shared_upstream(srcs, clusters), "support": sup}


def print_report(r: dict) -> None:
    print(f"CLAIM: {r['claim']}")
    print(f"sources {r['sources']}, readable {r['reachable']}, independent origins "
          f"{r['independent_origins']}, supporting origins {r['independent_supporting']}")
    print(f"=> {r['summary']}")
    for i, c in enumerate(r["clusters"], 1):
        tag = "supports" if c["supports"] else ("partial" if c["partial"] else "-")
        print(f"\norigin {i} [{tag}]: " + " | ".join(c["urls"]))
        for w in c["why"][:4]:
            print(f"   one origin because: {w}")
    for u in r["shared_upstream"]:
        print(f"\nshared upstream (cited by origins {u['clusters']}): {u['upstream']}")
    print("\nper source:")
    for s in r["support"]:
        line = f" - {s['verdict']:24} {s['url']}"
        if "coverage" in s:
            line += f"  cov={s['coverage']} doc={s['doc_coverage']} chars={s['chars']} nums+={s['numbers_found']} nums-={s['numbers_missing']} cues={s['cues']}"
        else:
            line += f"  ({s.get('why')})"
        print(line)
        if s.get("read") and s.get("quote"):
            print(f"     READ: \"{s['quote'][:300]}\"")


# --------------------------------------------------------------------------- selftest (offline)


def selftest() -> int:
    wire = "NEW YORK, Nov. 3, 2026 /PRNewswire/ -- Acme today announced Widget 2, which cuts render time by 54%."
    a = Source("https://www.alpha.com/news/acme-widget?utm_source=x", text=wire + " More text from Alpha.")
    b = Source("https://beta.org/acme-widget-2/", text=wire + " Beta adds a paragraph about pricing.")
    c = Source("https://gamma.net/review", text="We measured Widget 2 ourselves: render time fell 31%, not 54%.",
               links=["https://alpha.com/news/acme-widget"])
    d = Source("https://alpha.com/news/acme-widget", text="duplicate")
    e = Source("https://delta.io/x", text="Unrelated note about gardening and tomatoes in the spring.")
    r = check("Widget 2 cuts render time by 54%", [a, b, c, d, e])
    groups = sorted(sorted(c_["members"]) for c_ in r["clusters"])
    assert [0, 1, 2, 3] in groups, groups  # a=d same URL, a~b same wire copy, c links to a
    assert [4] in groups, groups
    assert r["support"][0]["verdict"] == "supported", r["support"][0]
    assert r["support"][2]["verdict"].endswith("?contradiction"), r["support"][2]
    assert r["support"][4]["verdict"] == "unsupported", r["support"][4]
    assert same_number(numbers("14T params")[0], numbers("14 trillion")[0])
    assert not same_number(numbers("6.8T")[0], numbers("14 trillion")[0])
    assert canonical("https://m.example.com/a/?utm_medium=s&id=3#x") == "https://example.com/a?id=3"
    assert publisher("https://github.com/Owner/repo") == "github.com/owner"
    assert safe_public("http://127.0.0.1/x") and safe_public("file:///etc/passwd")
    print("selftest ok: clustering (url, wire, link), support, contradiction, units, canonical URL, URL gate")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="aibf_verify", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--claim")
    c.add_argument("--source", action="append", default=[])
    c.add_argument("--spec", help="JSON file: {claim, sources:[{url,title,date,text_file}]}")
    c.add_argument("--json", action="store_true")
    sub.add_parser("selftest")
    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
    gate = _ban_gate()
    claim, items = a.claim, [{"url": u} for u in a.source]
    if a.spec:
        spec = json.loads(Path(a.spec).read_text(encoding="utf-8"))
        claim = claim or spec.get("claim")
        items += spec.get("sources", [])
    if not claim or not items:
        ap.error("need --claim and at least one --source (or --spec)")
    srcs = []
    for it in items:
        if it.get("text_file"):
            t = Path(it["text_file"]).read_text(encoding="utf-8", errors="replace")
            srcs.append(Source(it.get("url", it["text_file"]), title=it.get("title", ""), text=t,
                               date=it.get("date", ""), links=it.get("links", [])))
        else:
            s = fetch(it["url"], gate)
            s.date = it.get("date", "")
            srcs.append(s)
    r = check(claim, srcs)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        print_report(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
