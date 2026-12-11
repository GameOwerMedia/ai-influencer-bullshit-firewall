"""The `family` block of an AIBF report: a projection of the report onto the shared bf.verdict/1 format, so the sister
tools of the Bullshit Firewall family and the all-in-one tool can read an AIBF report the same way they read any other.

family_block(report) is pure: it reads the report dict a check produced and returns the block; nothing is fetched or
run. report.json holds it under the key "family"; the markdown report does not change. The block never carries a secret,
a full personal name, a poster's address or a local path (anything that looks like one is replaced before it is written).

Fields (see docs/shared-rules.md): schema, firewall "aibf", version, subject {type, ref, retrieved}, level (0..999, or
null when the post could not be read: failing to look is not evidence), max 999, label (REAL, OVERSOLD, BULLSHIT,
UNVERIFIABLE or UNREACHABLE), status, parts A to F with points, maximum and evidence, findings, signals, limits and the
action (what to do with the thing behind the post; it never changes the label).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import sys
from pathlib import Path

SCHEMA = "bf.verdict/1"
LEVEL_MAX = 999
FALLBACK_VERSION = "0.2.0"

# The parts of the scale and the report part names that feed them (aibf_score.py holds the numbers).
PARTS = (
    ("bait", "bait phrasing in the post", 150, ("bait phrasing",)),
    ("source", "source behind the post", 300, ("no repository", "source only inferred")),
    ("code", "code signals of the best match", 500, ("code signals",)),
    ("provenance", "provenance of the best match", 150, ("provenance",)),
    ("reputation", "reputation of the posting account", 149, ("reputation",)),
    ("claims", "claim checks", 150, ("claim checks",)),
)
LABELS = {"BULLSHIT": "BULLSHIT", "OVERSOLD": "OVERSOLD", "UNVERIFIABLE": "UNVERIFIABLE", "UNREACHABLE": "UNREACHABLE", "REAL": "REAL"}
_PATH_RX = re.compile(r"(?:(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/(?!/))[^\s'\"<>|]*|(?<![\w.])/(?:home|Users|users|tmp|var|mnt|root)/[^\s'\"<>|]*)")
_KEY_RX = re.compile(r"sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}")
_EVIDENCE_MAX = 6
_SVERDICT = {"REAL": "TRUE", "OVERSOLD": "MISLEADING", "BULLSHIT": "FALSE", "UNVERIFIABLE": "UNVERIFIABLE"}


def _version() -> str:
    eng = sys.modules.get("aibf")
    v = getattr(eng, "__version__", None)
    return v if isinstance(v, str) and v else FALLBACK_VERSION


def _clean(x, n: int = 300) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(x if x is not None else ""))
    s = _KEY_RX.sub("<redacted>", s)
    s = _PATH_RX.sub("<path>", s)
    return re.sub(r"\s+", " ", s).strip()[:n]


def _label(report: dict) -> str | None:
    v = str(report.get("verdict") or "").upper()
    if v.startswith("LIKELY REAL") or v == "REAL":
        return "REAL"
    return LABELS.get(v.split(" (")[0])


def _status(report: dict, parts: list[dict]) -> str:
    st = report.get("status")
    if st == "BLOCKED_BY_SITE":
        return "BLOCKED_BY_SITE"
    if st == "REFUSED" or report.get("verdict") == "UNREACHABLE":
        return "UNREACHABLE"
    if st == "OFFLINE":
        return "SKIPPED"
    if any(p.get("part", "").startswith(("source not confirmed", "audit did not complete")) for p in parts):
        return "PARTIAL"
    return "OK"


def _subject(report: dict, retrieved: str) -> dict:
    inputs = [str(x) for x in report.get("input") or []]
    url = next((x for x in inputs if re.match(r"^https?://", x.strip(), re.I)), None)
    if url:
        ref = _clean(re.sub(r"[?#].*$", "", url.strip()), 300)
        return {"type": "post", "ref": ref, "retrieved": retrieved}
    pasted = report.get("caption_sha256")
    if not inputs and isinstance(pasted, str) and re.fullmatch(r"[0-9a-f]{64}", pasted):
        return {"type": "post", "ref": pasted, "retrieved": retrieved}       # text from --caption: the sha256 of that text
    blob = "\n".join(inputs)[:20000]
    return {"type": "post", "ref": hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest(), "retrieved": retrieved}


def _evidence(items) -> list[str]:
    return [_clean(x, 200) for x in (items or [])[:_EVIDENCE_MAX] if str(x or "").strip()]


def _parts(report: dict) -> list[dict]:
    raw = report.get("parts") or []
    out = []
    for key, name, mx, prefixes in PARTS:
        hit = [p for p in raw if str(p.get("part", "")).startswith(prefixes)]
        out.append({"key": key, "part": name, "points": sum(int(p.get("points") or 0) for p in hit), "max": mx,
                    "evidence": _evidence([e for p in hit for e in p.get("evidence") or []])})
    for p in (p for p in raw if " floor:" in str(p.get("part", ""))):
        out.append({"key": "floor", "part": _clean(p.get("part"), 80), "points": int(p.get("points") or 0), "max": LEVEL_MAX,
                    "evidence": _evidence(p.get("evidence"))})
    return out


def _confidence(c: float) -> str:
    return "HIGH" if c >= 0.75 else ("MEDIUM" if c >= 0.5 else "LOW")


def _findings(report: dict, retrieved: str, label: str | None) -> list[dict]:
    out: list[dict] = []
    cands = (report.get("match") or {}).get("candidates") or []
    top = cands[0] if cands else None
    ad = report.get("action_detail") or {}
    f1 = {"id": "F1", "kind": "POST_AND_SOURCE", "verdict": None, "confidence": "MEDIUM" if label in ("BULLSHIT", "OVERSOLD") else "LOW",
          "rationale": _clean(f"action {report.get('action')}: {ad.get('why', '')}", 300), "evidence": []}
    if top and isinstance(top.get("url"), str) and top["url"].startswith("https://"):
        f1["evidence"].append({"url": _clean(top["url"], 200), "source_type": "PRIMARY",
                               "stance": "SUPPORTS" if top.get("state") == "exists" else "NEUTRAL", "accessed": retrieved,
                               "excerpt": _clean(f"candidate {top.get('id')}: state {top.get('state', 'unchecked')}", 160)})
    out.append(f1)
    cc = report.get("claim_checks") or {}
    repo_url = f1["evidence"][0]["url"] if f1["evidence"] else ""
    for row in (cc.get("benchmarks") or {}).get("claims") or []:
        out.append({"id": f"F{len(out) + 1}", "kind": "BENCHMARK_CLAIM", "verdict": "UNVERIFIABLE" if row.get("status") != "CHECKED" else None,
                    "confidence": "LOW",
                    "rationale": _clean(f"{row.get('wording')} on {row.get('benchmark') or 'no named benchmark'}: {row.get('status')}"
                                        + (f" (SHBF level {row.get('shbf_level')})" if row.get("status") == "CHECKED" else ""), 300),
                    "evidence": [{"url": "", "source_type": "SOCIAL", "stance": "NEUTRAL", "accessed": retrieved,
                                  "excerpt": _clean(row.get("span"), 200)}]})
    w = cc.get("wrapper") or {}
    if w:
        mism = bool(w.get("mismatch"))
        out.append({"id": f"F{len(out) + 1}", "kind": "WRAPPER_CLAIM_MISMATCH" if mism else "WRAPPER_CLASS", "verdict": None,
                    "confidence": _confidence(float(w.get("confidence") or 0.0)) if mism else "LOW",
                    "rationale": _clean(f"code class {w.get('class')}, wrapper score {w.get('wrapper_score')}"
                                        + ("; the marketing claims its own AI" if mism else ""), 300),
                    "evidence": [{"url": repo_url, "source_type": "PRIMARY", "stance": "REFUTES" if mism else "CONTEXT",
                                  "accessed": retrieved, "excerpt": _clean(f"{h.get('path')}:{h.get('line')}", 120)}
                                 for h in (w.get("claim_hits") or [])[:3]] or
                                [{"url": repo_url, "source_type": "PRIMARY", "stance": "CONTEXT", "accessed": retrieved,
                                  "excerpt": _clean(", ".join(s.get("id", "") for s in w.get("signals") or []), 160)}]})
    ce = report.get("cross_exam") or {}
    for row in ce.get("claims") or []:
        a, b = (row.get("A") or {}).get("final"), (row.get("B") or {}).get("final")
        agreed = row.get("status") == "AGREE"
        out.append({"id": f"F{len(out) + 1}", "kind": "JUDGED_CLAIM", "verdict": _SVERDICT.get(a) if agreed else None,
                    "confidence": "MEDIUM" if agreed else "LOW",
                    "rationale": _clean(f"{row.get('text')} (two judges: {a} / {b}; {row.get('status')})", 300),
                    "evidence": []})
    return out


def _signals(parts: list[dict], report: dict) -> list[dict]:
    kinds = {"bait": "BAIT_PHRASING", "source": "NO_OR_INFERRED_SOURCE", "code": "CODE_RISK", "provenance": "PROVENANCE_RISK",
             "reputation": "ACCOUNT_REPUTATION", "claims": "CLAIM_CHECKS", "floor": "FLOOR"}
    out = []
    for p in parts:
        if p["points"] > 0:
            out.append({"kind": kinds.get(p["key"], p["key"].upper()), "confidence": round(min(1.0, p["points"] / max(1, p["max"])), 2),
                        "modality": "text", "evidence": list(p["evidence"]), "note": _clean(p["part"], 120)})
    return out


def _limits(report: dict, parts_raw: list[dict]) -> list[str]:
    lim = []
    if report.get("audit"):
        lim.append("A static scan is not proof of safety; nothing from the quarantine was executed.")
    for p in parts_raw:
        if str(p.get("part", "")).startswith(("source not confirmed", "audit did not complete", "post could not be read")):
            lim.append(_clean(f"{p.get('part')}: " + "; ".join(str(e) for e in p.get("evidence") or []), 300))
    if report.get("status") in ("BLOCKED_BY_SITE", "REFUSED", "OFFLINE"):
        lim.append(_clean(report.get("ask_user") or report.get("status"), 300))
    cc = report.get("claim_checks") or {}
    shbf = (cc.get("benchmarks") or {}).get("shbf") or {}
    if (cc.get("benchmarks") or {}).get("claims") and shbf.get("status") in ("NOT_CONFIGURED", "OFFLINE"):
        lim.append("Benchmark brags were not checked: the sister tool SHBF is " +
                   ("not configured." if shbf.get("status") == "NOT_CONFIGURED" else "not called in offline mode."))
    if cc.get("wrapper"):
        lim.extend(_clean(m, 200) for m in (cc["wrapper"].get("missing") or [])[:3])
    lim.append("The level is a meme scale built from named parts, not a verdict.")
    return lim


def family_block(report: dict, retrieved: str | None = None) -> dict:
    """The bf.verdict/1 projection of one AIBF report."""
    retrieved = retrieved or dt.date.today().isoformat()
    raw_parts = report.get("parts") or []
    parts = _parts(report)
    label = _label(report)
    level = report.get("bullshit_level")
    level = level if isinstance(level, int) and not isinstance(level, bool) else None
    block = {"schema": SCHEMA, "firewall": "aibf", "version": _version(), "subject": _subject(report, retrieved),
             "level": level, "max": LEVEL_MAX, "label": label, "status": _status(report, raw_parts), "parts": parts,
             "findings": _findings(report, retrieved, label), "signals": _signals(parts, report),
             "limits": _limits(report, raw_parts)}
    if report.get("action"):
        ad = report.get("action_detail") or {}
        block["action"] = {"action": str(report["action"]), "stamp": _clean(ad.get("stamp"), 40), "rule": _clean(ad.get("rule"), 60),
                           "why": _clean(ad.get("why"), 200)}
    return block
