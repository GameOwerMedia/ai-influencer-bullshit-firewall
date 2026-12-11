"""BULLSHIT LEVEL: the one place that holds the scale.

Every number of the scale lives here: the cap, the five named parts, the verdict bands and the
floors. The engine, the cross-examination, the report and the docs read them from this module, so
the scale cannot drift between files.

    level = min(999, A + B + C + D + E + F)

    A  bait phrasing in the post            up to 150
    B  source: no repository found           300
       source only inferred from search      50
    C  code signals of the best match        up to 500  (5 x audit code risk, risk 0..100)
    D  provenance of the best match          up to 150
    E  reputation of the posting account     up to 149
    F  claim checks                          up to 150  (0 unless the post brags about a benchmark or the code is a
                                                         thin wrapper behind a claim of its own AI; see claim_points)

Part F is zero whenever there is no benchmark brag and no wrapper finding, so a report without either is the
same as before part F existed.

Verdict bands are fixed points: OVERSOLD from 350, BULLSHIT from 650. Two floors override the
sum: a malware finding lifts the level to at least 900, a blocklist hit sets it to 999.

A static pattern hit is a signal to read, not proof of malware. A malware finding needs a combination that
means theft or an attack in context (see malware_reasons); one category alone, or hits that only sit in tests,
fixtures, examples and docs, never lift the level. Without a malware finding the audit is a list of flags with
file and line, and its score is capped at SMELL_CAP.

Two states carry no level and no band: a post that could not be read (UNREACHABLE: the level is None) and a
repository that could not be confirmed (UNVERIFIABLE: the parts add no points for it). Not being able to look is
not evidence of bullshit and not evidence of anything real.
Pure functions, no I/O, no imports from the rest of the skill.
"""
from __future__ import annotations

LEVEL_MAX = 999

BAIT_FIRST = 100       # first distinct bait phrase
BAIT_EACH = 25         # every further distinct phrase
BAIT_MAX = 150         # A
SOURCE_NONE = 300      # B: no repository or model found behind the post
SOURCE_INFERRED = 50   # B: the source was only inferred from search, no direct link
CODE_PER_RISK = 5      # C: points per point of audit code risk
CODE_MAX = 500         # C
PROVENANCE_MAX = 150   # D
REPUTATION_MAX = 149   # E

# F: claim checks. Benchmark brags (CLAIM_BENCH_MAX) and a wrapper that claims its own AI (CLAIM_WRAPPER_MAX) add up
# to at most CLAIM_MAX.
CLAIM_BENCH_MAX = 100
CLAIM_WRAPPER_MAX = 100
CLAIM_MAX = 150
BENCH_UNCHECKED_EACH = 25   # a brag that only the author states and that nobody has reproduced
BENCH_UNCHECKED_MAX = 50    # all unchecked brags together
WRAPPER_THIN_POINTS = 80    # THIN_WRAPPER behind a claim of its own AI
WRAPPER_PLUS_POINTS = 50    # WRAPPER_PLUS behind a claim of its own AI

OVERSOLD_AT = 350
BULLSHIT_AT = 650
FLOOR_MALWARE = 900
FLOOR_BLOCKLIST = 999

# Cross-examination: two judge levels closer than this are "close"; a judge more than
# INJECTION_DROP below the official level on evidence with an injection attempt is suspicious.
JUDGE_CLOSE = 150
INJECTION_DROP = 300

# Pattern classes that, found in code that runs, say "malware" only together with something else.
STRONG_CATEGORIES = frozenset({"ransomware", "trojan_dropper", "spyware_rat", "credential_stealer", "crypto_miner", "dropper_decoy"})
# A match of an external signature engine (YARA with the shipped rules, ClamAV) is evidence by itself.
SIGNATURE_CATEGORIES = frozenset({"yara", "clamav"})
# An outbound send: data leaving, or code arriving, over a hard-coded endpoint.
SEND_CATEGORIES = frozenset({"exfiltration", "outbound_to_raw_ip", "remote_code"})
MALWARE_CATEGORIES = STRONG_CATEGORIES | SIGNATURE_CATEGORIES
SMELL_CAP = 35         # audit risk without a malware finding never exceeds this (part C is then at most 175)


def clamp(n) -> int:
    """Any number into 0..LEVEL_MAX; anything that is not a number counts as 0."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return 0
    return max(0, min(LEVEL_MAX, n))


def bait_points(distinct_phrases: int) -> int:
    if distinct_phrases <= 0:
        return 0
    return min(BAIT_MAX, BAIT_FIRST + BAIT_EACH * (distinct_phrases - 1))


def source_points(kind: str) -> int:
    """kind: "none" (nothing found), "inferred" (search match only) or "direct" (a link in the post)."""
    return {"none": SOURCE_NONE, "inferred": SOURCE_INFERRED}.get(kind, 0)


def code_points(code_risk) -> int:
    try:
        r = max(0, min(100, int(code_risk or 0)))
    except (TypeError, ValueError):
        r = 0
    return min(CODE_MAX, CODE_PER_RISK * r)


def provenance_points(points: int) -> int:
    return max(0, min(PROVENANCE_MAX, int(points or 0)))


def reputation_points(points: int) -> int:
    return max(0, min(REPUTATION_MAX, int(points or 0)))


def bench_points(unchecked: int = 0, shbf_levels=()) -> int:
    """Benchmark brags, 0..CLAIM_BENCH_MAX. Every brag that only the author states (unchecked: no sister tool, or its
    answer was invalid, timed out or blocked) adds BENCH_UNCHECKED_EACH, at most BENCH_UNCHECKED_MAX. A brag the sister
    tool SHBF settled adds round(100 x its level / 999); with several settled brags the worst one counts."""
    pts = min(BENCH_UNCHECKED_MAX, BENCH_UNCHECKED_EACH * max(0, int(unchecked or 0)))
    levels = [clamp(x) for x in (shbf_levels or ())]
    if levels:
        pts += round(CLAIM_BENCH_MAX * max(levels) / LEVEL_MAX)
    return max(0, min(CLAIM_BENCH_MAX, pts))


def wrapper_points(wrapper_class: str | None, mismatch: bool = False) -> int:
    """A wrapper is a legal shape of product and earns nothing by itself. Points only for WRAPPER_CLAIM_MISMATCH: a thin
    wrapper (80) or a wrapper plus something real (50) whose marketing claims its own AI. OWN_MODEL and UNKNOWN: 0."""
    if not mismatch:
        return 0
    return {"THIN_WRAPPER": WRAPPER_THIN_POINTS, "WRAPPER_PLUS": WRAPPER_PLUS_POINTS}.get(wrapper_class or "", 0)


def claim_points(bench: int = 0, wrapper: int = 0) -> int:
    """Part F: benchmark brags plus wrapper mismatch, each within its own cap, together at most CLAIM_MAX."""
    b = max(0, min(CLAIM_BENCH_MAX, int(bench or 0)))
    w = max(0, min(CLAIM_WRAPPER_MAX, int(wrapper or 0)))
    return min(CLAIM_MAX, b + w)


def _files(categories: dict, key: str) -> set[str]:
    """The files named by the entries of one category ("path:line: snippet" or "path: note")."""
    return {str(e).split(":", 1)[0].strip() for e in (categories or {}).get(key) or [] if e}


def malware_reasons(categories) -> list[str]:
    """Why the audit counts as a malware finding, or [] when it does not. Only categories in running code count:
    hits in docs, tests, fixtures and examples are stored under other names (*_mentioned_in_docs, *_in_tests).
    A finding needs one of: a signature-engine match; two different malware-class patterns; credential reading and
    an outbound send in the same file; obfuscated code in an install hook, or in a file that also downloads and runs
    or fetches code. One category alone is a flag to read, not a finding."""
    cats = {k: v for k, v in (categories or {}).items() if v}
    out = []
    sig = sorted(k for k in SIGNATURE_CATEGORIES if k in cats)
    if sig:
        out.append("signature match: " + ", ".join(sig))
    strong = sorted(k for k in STRONG_CATEGORIES if k in cats)
    if len(strong) >= 2:
        out.append("two or more malware-class patterns in code that runs: " + ", ".join(strong))
    send_files = set().union(*(_files(cats, k) for k in SEND_CATEGORIES)) if cats else set()
    both = _files(cats, "credential_stealer") & send_files
    if both:
        out.append("credential reading and an outbound send in the same file: " + ", ".join(sorted(both)[:3]))
    carriers = _files(cats, "install_hooks") | _files(cats, "remote_code") | _files(cats, "trojan_dropper")
    payload = _files(cats, "obfuscation") & carriers
    if payload:
        out.append("obfuscated code in an install hook or beside download-and-run code: " + ", ".join(sorted(payload)[:3]))
    return out


def is_malware(categories) -> bool:
    """True when the audit found a malware combination (malware_reasons), not a single smell."""
    return bool(malware_reasons(categories))


def base_category(key: str) -> str:
    """Category name without a _mentioned_in_docs or _in_tests suffix."""
    for suf in ("_mentioned_in_docs", "_in_tests"):
        if key.endswith(suf):
            return key[:-len(suf)]
    return key


def has_malware_category(categories) -> bool:
    """True when any malware-class category is present in any form (live, _in_tests or _mentioned_in_docs)."""
    return any(v and base_category(k) in MALWARE_CATEGORIES for k, v in (categories or {}).items())


def only_discounted_hits(categories) -> bool:
    """True when categories has hits and every non-empty key is under _in_tests or _mentioned_in_docs."""
    keys = [k for k, v in (categories or {}).items() if v]
    return bool(keys) and all(k.endswith(("_in_tests", "_mentioned_in_docs")) for k in keys)


def only_discounted_malware_hits(categories) -> bool:
    """True when malware-class categories are present and all of them are under _in_tests or _mentioned_in_docs."""
    keys = [k for k, v in (categories or {}).items() if v and base_category(k) in MALWARE_CATEGORIES]
    return bool(keys) and all(k.endswith(("_in_tests", "_mentioned_in_docs")) for k in keys)


def apply_floors(total: int, malware: bool = False, blocklisted: bool = False) -> tuple[int, list[str]]:
    """The summed level with the floors applied; also the names of the floors that lifted it."""
    total = clamp(total)
    floors = []
    if malware and total < FLOOR_MALWARE:
        total, floors = FLOOR_MALWARE, floors + ["malware"]
    if blocklisted and total < FLOOR_BLOCKLIST:
        total, floors = FLOOR_BLOCKLIST, floors + ["blocklist"]
    return total, floors


def band(level: int) -> str | None:
    """"BULLSHIT", "OVERSOLD" or None below the bands (the caller then decides REAL or UNVERIFIABLE)."""
    if level >= BULLSHIT_AT:
        return "BULLSHIT"
    if level >= OVERSOLD_AT:
        return "OVERSOLD"
    return None


def scale() -> dict:
    """The scale as data, for report.json, the MCP server and the docs."""
    return {"max": LEVEL_MAX, "parts": {"bait": BAIT_MAX, "source_none": SOURCE_NONE, "source_inferred": SOURCE_INFERRED,
                                        "code": CODE_MAX, "provenance": PROVENANCE_MAX, "reputation": REPUTATION_MAX,
                                        "claims": CLAIM_MAX},
            "bands": {"OVERSOLD": OVERSOLD_AT, "BULLSHIT": BULLSHIT_AT},
            "floors": {"malware": FLOOR_MALWARE, "blocklist": FLOOR_BLOCKLIST}}

# --------------------------------------------------------------------------- action
# The action is what to do with the thing behind the post. It sits next to the truth verdict and never changes it.

ACTIONS = ("REJECT", "QUARANTINE", "REWRITE FOR US", "ABSORB")

# The stamps of the README meme grid and the action each one stands for.
MEME_ACTION = {"BLOCK": "REJECT", "MALWARE": "REJECT", "WE HAVE IT": "REJECT", "BULLSHIT": "REJECT",
               "OVERSOLD": "QUARANTINE",
               "REVERSE ENGINEER": "REWRITE FOR US", "REWRITE": "REWRITE FOR US",
               "EXTRACT": "ABSORB", "OK": "ABSORB"}
# Stamps for "could not check" or "needs a human to read first": no meme, always QUARANTINE (arm's length), never ABSORB.
STATUS_ACTION = {"UNREACHABLE": "QUARANTINE", "UNVERIFIED": "QUARANTINE", "NOT AUDITED": "QUARANTINE", "READ FIRST": "QUARANTINE"}

# The decision table, first matching row wins: (rule, stamp, action, why).
DECISION_TABLE = (
    ("blocklisted", "BLOCK", "REJECT", "the source or the account is on the blocklist"),
    ("malware", "MALWARE", "REJECT", "the static audit found malware patterns in code"),
    ("dup_of_have", "WE HAVE IT", "REJECT", "capabilities.json says you already have this"),
    ("post unreachable", "UNREACHABLE", "QUARANTINE", "the post could not be read, so there is nothing to judge: paste its text or a screenshot"),
    ("source not confirmed", "UNVERIFIED", "QUARANTINE", "the repository behind the post could not be confirmed or audited: keep it at arm's length"),
    ("level >= 650", "BULLSHIT", "REJECT", "the level is in the BULLSHIT band"),
    ("level >= 350", "OVERSOLD", "QUARANTINE", "the level is in the OVERSOLD band: keep it at arm's length until the evidence improves"),
    ("no source found", "OVERSOLD", "QUARANTINE", "no repository or model was found to check"),
    ("audit flags", "READ FIRST", "QUARANTINE", "the static audit lists risk flags and no malware finding: read the listed files before you install anything"),
    ("unclear licence", "REWRITE", "REWRITE FOR US", "the idea is worth having, its licence is not clear: write our own"),
    ("source only inferred", "REVERSE ENGINEER", "REWRITE FOR US", "the source was only inferred from search: rebuild the idea from what the post shows"),
    ("no static audit", "NOT AUDITED", "QUARANTINE", "no static audit ran, so there is nothing to absorb yet: audit it first"),
    ("coverage PARTIAL", "EXTRACT", "ABSORB", "you have part of this: take the missing piece"),
    ("otherwise", "OK", "ABSORB", "confirmed source, clean static audit, new to you"),
)


def decide_action(level: int | None, *, blocklisted: bool = False, malware: bool = False, dup_of_have: bool = False,
                  source: str = "direct", audit_verdict: str | None = None, licence_ok: bool = True,
                  coverage: str = "NEW", unreachable: bool = False, unverified: bool = False) -> dict:
    """{"action", "stamp", "rule", "why"} from the decision table. source: "direct", "inferred" or "none".
    audit_verdict is CLEAN, CAUTION or BLOCK, or None when no audit ran: without an audit nothing is ABSORBed.
    unreachable: the post could not be read. unverified: the repository could not be confirmed or audited."""
    level = clamp(level)
    hits = {
        "blocklisted": blocklisted,
        "malware": malware,
        "dup_of_have": dup_of_have,
        "post unreachable": unreachable,
        "source not confirmed": unverified,
        "level >= 650": level >= BULLSHIT_AT,
        "level >= 350": level >= OVERSOLD_AT,
        "no source found": source == "none",
        "audit flags": audit_verdict in ("CAUTION", "BLOCK"),
        "unclear licence": audit_verdict is not None and not licence_ok,
        "source only inferred": source == "inferred",
        "no static audit": audit_verdict is None,
        "coverage PARTIAL": coverage == "PARTIAL",
        "otherwise": True,
    }
    for rule, stamp, action, why in DECISION_TABLE:
        if hits[rule]:
            return {"action": action, "stamp": stamp, "rule": rule, "why": why}
    raise AssertionError("the decision table ends with a catch-all row")
