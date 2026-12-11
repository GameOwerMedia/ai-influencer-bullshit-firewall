"""aibf_handles - does an account with this exact name exist on a platform?

A narrow evidence tool for verifying ONE public claim ("this account is the one the post links to",
"the person says they are on site X"). It is not a people-search tool and is built so that a sweep is
hard: exactly one name per call, an explicit opt-in flag, a stated purpose, a small per-run site cap,
sequential requests with a delay, one request per site, no retries, no proxy, no batch, no schedule.

Python 3.11+, standard library only. No network at import, no update check, no rule list downloaded:
the rules ship in aibf_handles_rules.json, pinned to the release. All network access goes through an
injected ``http_get(url, method="GET", headers=None) -> response`` (see aibf_netfetch.py for the
contract and a reference fetcher). The module reads no files except its own rule file, and writes none.

Result states
    EXISTS         the site answered with its own positive marker for this name
    NOT_FOUND      the site answered with its documented "no such account" signal
    INVALID_NAME   the name cannot exist on that site (rule regex, reserved path); no request is made
    BLOCKED        the site refused or limited the request (403, 429, login wall, captcha, challenge,
                   consent wall). Never read as absence.
    UNKNOWN        anything else (timeout, 5xx, odd page, no positive marker, "cannot be checked
                   without login")
A result says only that a name is or is not registered at one site on one day. It never says who runs
the account and never that two accounts are the same person.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path

__version__ = "0.2.0"
TOOL_NAME = "aibf-handle-check"          # a repo that vendors this file sets its own tool name here
USER_AGENT = (f"{TOOL_NAME}/{__version__} (read-only; checks whether one public account name exists; "
              "one request per site per run; no login, no cookies)")
SCHEMA = "aibf-handles/1"
RULES_FILE = Path(__file__).with_name("aibf_rules") / "aibf_handles_rules.json"

EXISTS, NOT_FOUND, INVALID_NAME, BLOCKED, UNKNOWN = "EXISTS", "NOT_FOUND", "INVALID_NAME", "BLOCKED", "UNKNOWN"
STATES = (EXISTS, NOT_FOUND, INVALID_NAME, BLOCKED, UNKNOWN)

# --- guardrail constants (code, not documentation) -------------------------------------------------
MAX_SITES_PER_RUN = 8              # a claim concerns one or a few platforms, never "all"
MAX_SELFTEST_SITES = 30            # rule maintenance by hand; no person is involved
MIN_HOST_DELAY = 2.0               # seconds between two requests to the same host
MIN_REQUEST_DELAY = 1.0            # seconds between any two requests of one run
MIN_NAME_INTERVAL = 60.0           # two username checks in one process must be this far apart
MAX_NAME_LEN = 64
MAX_BODY = 512 * 1024              # bytes of a response body that are ever looked at
REQUEST_TIMEOUT_NOTE = "the injected fetcher owns the timeout"
STALE_DAYS = 180                   # a rule not verified for this long is reported by the doctor
PURPOSE_MIN_LEN = 12
PURPOSE_MAX_LEN = 300

ACCESS = "public"
NOTICE = ("A result says only that a name is or is not registered at one site on one day. It does not say who "
          "runs the account, that two accounts belong to the same person, or anything about a person. Do not "
          "combine results into a profile. An empty or NOT_FOUND result is not proof that no such account exists.")

HARD_BLOCK_STATUS = {401: "LOGIN_REQUIRED", 403: "FORBIDDEN", 407: "PROXY_AUTH_REQUIRED", 429: "RATE_LIMITED",
                     451: "LEGAL_BLOCK", 999: "BOT_BLOCK"}
STRONG_BLOCK_TEXT = ("just a moment", "checking your browser", "attention required", "enable javascript and cookies",
                     "verify you are human", "verify you are a human", "unusual traffic from your", "client challenge",
                     "are you a robot", "pardon our interruption", "you have been blocked", "/cdn-cgi/challenge-platform/h/",
                     "/__challenge/", "px-captcha", "cf-chl-", "request blocked", "bot verification", "incapsula incident")
WEAK_BLOCK_TEXT = ("captcha", "access denied", "blocked")    # only trusted on small pages
WEAK_BLOCK_MAX_BODY = 20_000
LOGIN_PATH = re.compile(r"/(login|log-in|signin|sign-in|sign_in|accounts?/login|sso|auth|authenticate|session/new|i/flow/login)(?:\.\w{2,5})?(/|$|\?)", re.I)
# a page that asks the visitor to sign in is a wall, never an answer about an account (own wording, small list)
LOGIN_WALL_TEXT = ("sign in to continue", "log in to continue", "please log in", "please sign in", "you must be logged in",
                   "you need to be logged in", "sign in to view", "log in to view", "create an account to continue")
# the same sentences plus the short forms an error answer uses; read in every string of a JSON answer
_JSON_SIGN_IN = LOGIN_WALL_TEXT + ("must be signed in", "need to be signed in", "login required", "log in required", "sign in required",
                                   "authentication required", "requires authentication")
JSON_NODE_LIMIT = 50_000           # values and keys of one JSON answer that are read for a sign-in message
JSON_DEPTH_LIMIT = 100             # levels of nesting that are read; deeper than this the answer counts as not read
_PASSWORD_FIELD = re.compile(r"""<input\b[^>]*?\btype\s*=\s*["']?password""", re.I)
ABSENCE_PHRASE_MIN = 12            # an absence phrase shorter than this would match too much of a page
EXCERPT_MAX = 80                   # characters of a matched slice that are quoted in a result

_AUTOMATION_ENV = ("CI", "GITHUB_ACTIONS", "TF_BUILD", "JENKINS_URL", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "TRAVIS")
_PURPOSE_REFUSED = re.compile(
    r"\b(everything|all (?:the )?(?:accounts|profiles|info|information|data|sites)|dossier|full profile|"
    r"background check|find out (?:who|where)|who (?:is|are) behind|who owns|real identity|real name|doxx?\w*|"
    r"stalk\w*|track(?:ing)? (?:him|her|them|down)|locate (?:him|her|them)|whereabouts|home address|"
    r"un-?mask\w*|de-?anonymi[sz]\w*)\b", re.I)
_FILE_SUFFIXES = (".txt", ".csv", ".tsv", ".json", ".lst", ".list", ".xlsx", ".xls")
_NAME_CHARS = re.compile(r"^[\w.\-]+$")
_RULE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AVAILABILITY = ("checkable", "cannot_check_without_login")
_SIGNAL_TYPES = ("status", "text", "body_equals", "json_empty", "json_field", "redirect")
_REASON_CODES = ("LOGIN_WALL", "BOT_BLOCK", "SCRIPT_SHELL", "CONSENT_WALL", "NEEDS_KEY")


class GuardrailRefusal(Exception):
    """A call was refused before any request. ``code`` is stable and machine-readable."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class RulesError(Exception):
    """The rule file is missing, unreadable or invalid."""


# =================================================================================================
# input guardrails
# =================================================================================================

def validate_single_name(name) -> str:
    """Return the one account name, or raise GuardrailRefusal. Lists, commas, wildcards, variants,
    e-mail addresses, paths and file names are refused here, whatever a site would accept."""
    if not isinstance(name, str):
        raise GuardrailRefusal("BAD_NAME", f"pass exactly one name as a string, not {type(name).__name__} "
                                           "(lists, sets, files and generators are refused)")
    n = name.strip()
    if n.startswith("@"):
        n = n[1:]
    if not n:
        raise GuardrailRefusal("BAD_NAME", "the name is empty")
    if len(n) > MAX_NAME_LEN:
        raise GuardrailRefusal("BAD_NAME", f"the name is longer than {MAX_NAME_LEN} characters")
    if any(c in n for c in ",;|\n\r\t") or re.search(r"\s", n):
        raise GuardrailRefusal("BAD_NAME", "one name per call: lists, comma or space separated names and files are refused")
    if any(c in n for c in "*?%"):
        raise GuardrailRefusal("BAD_NAME", "wildcards are refused: give the exact name")
    if any(c in n for c in "{}[]()<>"):
        raise GuardrailRefusal("BAD_NAME", "name variants and patterns are refused: give the exact name")
    if "@" in n:
        raise GuardrailRefusal("BAD_NAME", "e-mail addresses and user@instance forms are refused: give one account name")
    if n in (".", "..") or "/" in n or "\\" in n or n.lower().endswith(_FILE_SUFFIXES):
        raise GuardrailRefusal("BAD_NAME", "paths and file names are refused: give one account name")
    if not _NAME_CHARS.match(n):
        raise GuardrailRefusal("BAD_NAME", "only letters, digits, underscore, dot and hyphen are accepted")
    return n


def validate_purpose(purpose) -> str:
    """The call must say which public claim is being checked. A purpose that asks for everything about
    a person is refused. This is a speed bump and a record, not a mind reader."""
    if not isinstance(purpose, str) or len(purpose.strip()) < PURPOSE_MIN_LEN:
        raise GuardrailRefusal("PURPOSE_REQUIRED", f"state in at least {PURPOSE_MIN_LEN} characters which public "
                                                   "claim this check is meant to verify")
    p = " ".join(purpose.split())[:PURPOSE_MAX_LEN]
    if _PURPOSE_REFUSED.search(p):
        raise GuardrailRefusal("PURPOSE_REFUSED", "this tool verifies one specific public claim; it does not find "
                                                  "out everything about a person, who is behind an account, or where someone is")
    return p


def refuse_if_automated(env=None) -> None:
    """Never scheduled and never run from a CI or scheduler context."""
    env = os.environ if env is None else env
    for var in _AUTOMATION_ENV:
        if str(env.get(var, "")).strip().lower() not in ("", "0", "false", "no"):
            raise GuardrailRefusal("AUTOMATED_CONTEXT", f"environment variable {var} is set: username checks and rule "
                                                        "self-tests are run by hand, never by a scheduler or in CI")


def select_sites(site_ids, rules, *, limit=MAX_SITES_PER_RUN):
    """Explicit, named sites only. No 'all', no wildcard, no duplicates, at most ``limit``."""
    if isinstance(site_ids, str) or not hasattr(site_ids, "__iter__"):
        raise GuardrailRefusal("SITES_REQUIRED", "name the sites to check as a list of ids (there is no all-sites mode)")
    ids = list(site_ids)
    if not ids:
        raise GuardrailRefusal("SITES_REQUIRED", "name at least one site id (there is no all-sites mode)")
    if len(ids) > limit:
        raise GuardrailRefusal("TOO_MANY_SITES", f"at most {limit} sites per run; a claim concerns the platforms it names")
    seen, out = set(), []
    for sid in ids:
        if not isinstance(sid, str) or sid in ("*", "all", "ALL") or any(c in sid for c in "*?,;"):
            raise GuardrailRefusal("UNKNOWN_SITE", f"{sid!r} is not a site id (wildcards and 'all' are refused)")
        if sid in seen:
            raise GuardrailRefusal("DUPLICATE_SITE", f"site {sid!r} given twice")
        rule = rules["by_id"].get(sid)
        if rule is None:
            raise GuardrailRefusal("UNKNOWN_SITE", f"no rule for site {sid!r}; see the 'sites' command")
        seen.add(sid)
        out.append(rule)
    return out


# =================================================================================================
# rules
# =================================================================================================

def _is_public_host(host: str) -> bool:
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return False
    if re.fullmatch(r"[0-9.]+", host) or ":" in host:
        return False
    return host.lower() not in ("localhost",) and not host.lower().endswith((".local", ".internal", ".localhost"))


def _check_url_template(tpl, label, problems):
    if not isinstance(tpl, str) or "{name}" not in tpl:
        problems.append(f"{label}: must be a string containing {{name}}")
        return
    sample = tpl.replace("{name}", "example")
    p = urllib.parse.urlsplit(sample)
    if p.scheme != "https":
        problems.append(f"{label}: must be https")
    if p.username or p.password:
        problems.append(f"{label}: credentials in the URL")
    if not _is_public_host(p.hostname or ""):
        problems.append(f"{label}: host is not a public DNS name")


def _check_signal(sig, label, problems, *, absence: bool):
    if not isinstance(sig, dict):
        problems.append(f"{label}: must be an object")
        return
    t = sig.get("type")
    if t not in _SIGNAL_TYPES:
        problems.append(f"{label}: unknown type {t!r}")
        return
    if t == "status":
        vals = sig.get("values")
        if not (isinstance(vals, list) and vals and all(isinstance(v, int) for v in vals)):
            problems.append(f"{label}: 'values' must be a list of integers")
        elif absence and any(v in HARD_BLOCK_STATUS or v >= 500 or v == 503 for v in vals):
            problems.append(f"{label}: a block, rate-limit, login or server-error status can never mean 'absent'")
    elif t == "text":
        c = sig.get("contains")
        if not ((isinstance(c, str) and c) or (isinstance(c, list) and c and all(isinstance(x, str) and x for x in c))):
            problems.append(f"{label}: 'contains' must be a non-empty string or list of strings")
    elif t == "body_equals":
        if not isinstance(sig.get("value"), str):
            problems.append(f"{label}: 'value' must be a string")
    elif t == "json_field":
        if not isinstance(sig.get("path"), str):
            problems.append(f"{label}: 'path' must be a string")
        if not any(k in sig for k in ("equals", "equals_name", "non_empty", "exists", "contains")):
            problems.append(f"{label}: needs one of equals, equals_name, non_empty, exists, contains")
        if "contains" in sig and not (isinstance(sig["contains"], str) and sig["contains"]):
            problems.append(f"{label}: 'contains' must be a non-empty string")
        if "underscore_is_space" in sig and not isinstance(sig["underscore_is_space"], bool):
            problems.append(f"{label}: 'underscore_is_space' must be true or false")
    elif t == "redirect":
        try:
            re.compile(sig.get("final_url_regex", ""))
        except (re.error, TypeError):
            problems.append(f"{label}: 'final_url_regex' is not a valid regex")
    ws = sig.get("when_status")
    if ws is not None:
        if not (isinstance(ws, list) and ws and all(isinstance(v, int) for v in ws)):
            problems.append(f"{label}: 'when_status' must be a list of integers")
        elif absence and any(v in HARD_BLOCK_STATUS or v >= 500 for v in ws):
            problems.append(f"{label}: 'when_status' may not contain a block or server-error status")


def _check_marker(m, label, problems):
    for combo in ("any_of", "all_of"):
        if isinstance(m, dict) and combo in m:
            items = m[combo]
            if not (isinstance(items, list) and items):
                problems.append(f"{label}: {combo} must be a non-empty list")
                return
            for i, sub in enumerate(items):
                _check_marker(sub, f"{label}.{combo}[{i}]", problems)
            return
    if isinstance(m, dict) and m.get("type") in ("status", "redirect"):
        problems.append(f"{label}: a positive marker must come from the page body, not from status or redirect")
        return
    _check_signal(m, label, problems, absence=False)


def _binds_name(m) -> bool:
    """True when a positive marker can only be satisfied by something that carries the queried name: a JSON field that must
    equal the name (or contain it), or a text in which every alternative contains {name}. A marker that is merely 'a field is
    present' or 'a fixed phrase is on the page' proves nothing about THIS name. Of several alternatives (any_of) all must
    bind; of several required markers (all_of) one that binds is enough."""
    if not isinstance(m, dict):
        return False
    if "any_of" in m:
        return isinstance(m["any_of"], list) and bool(m["any_of"]) and all(_binds_name(x) for x in m["any_of"])
    if "all_of" in m:
        return isinstance(m["all_of"], list) and any(_binds_name(x) for x in m["all_of"])
    t = m.get("type")
    if t == "text":
        c = m.get("contains")
        c = [c] if isinstance(c, str) else c
        return isinstance(c, list) and bool(c) and all(isinstance(x, str) and "{name}" in x for x in c)
    if t == "json_field":
        return (m.get("equals_name") is True
                or (isinstance(m.get("equals"), str) and "{name}" in m["equals"])
                or (isinstance(m.get("contains"), str) and "{name}" in m["contains"]))
    return False


def _check_absence_phrase(sig, label, problems):
    """A phrase in the body may stand for 'no such account' only with the status it was observed with, and only when it is
    long enough to be a sentence of the site and not a word that a footer or a banner also uses."""
    t = sig.get("type")
    if t == "text":
        c = sig.get("contains")
        phrases = [c] if isinstance(c, str) else (c if isinstance(c, list) else [])
    elif t == "json_field" and "contains" in sig:
        phrases = [sig["contains"]]
    else:
        return
    if not sig.get("when_status"):
        problems.append(f"{label}: a phrase in the body can mean 'absent' only together with 'when_status'")
    if any(isinstance(x, str) and len(x) < ABSENCE_PHRASE_MIN for x in phrases):
        problems.append(f"{label}: an absence phrase must be at least {ABSENCE_PHRASE_MIN} characters")


def validate_rule(rule) -> list[str]:
    """Problems in one rule, empty when the rule is valid."""
    problems: list[str] = []
    if not isinstance(rule, dict):
        return ["rule is not an object"]
    rid = rule.get("id")
    lbl = f"rule {rid!r}"
    if not (isinstance(rid, str) and _RULE_ID.match(rid)):
        problems.append(f"{lbl}: bad id")
    if not isinstance(rule.get("site"), str) or not rule.get("site"):
        problems.append(f"{lbl}: missing site name")
    av = rule.get("availability")
    if av not in _AVAILABILITY:
        problems.append(f"{lbl}: availability must be one of {_AVAILABILITY}")
        return problems
    _check_url_template(rule.get("profile_url"), f"{lbl} profile_url", problems)
    if av == "cannot_check_without_login":
        if rule.get("reason_code") not in _REASON_CODES:
            problems.append(f"{lbl}: reason_code must be one of {_REASON_CODES}")
        if not isinstance(rule.get("reason"), str) or len(rule["reason"]) < 20:
            problems.append(f"{lbl}: a reason of at least 20 characters is required")
        if not _DATE.match(str(rule.get("observed", ""))):
            problems.append(f"{lbl}: observed must be YYYY-MM-DD")
        return problems
    _check_url_template(rule.get("probe_url"), f"{lbl} probe_url", problems)
    if rule.get("method") not in ("GET", "HEAD"):
        problems.append(f"{lbl}: method must be GET or HEAD")
    rx = None
    try:
        rx = re.compile(rule.get("name_regex", ""))
    except (re.error, TypeError):
        problems.append(f"{lbl}: name_regex is not a valid regex")
    absence = rule.get("absence")
    if not (isinstance(absence, list) and absence):
        problems.append(f"{lbl}: absence must be a non-empty list of signals")
    else:
        for i, sig in enumerate(absence):
            _check_signal(sig, f"{lbl} absence[{i}]", problems, absence=True)
            if isinstance(sig, dict):
                _check_absence_phrase(sig, f"{lbl} absence[{i}]", problems)
    pres = rule.get("presence")
    if not isinstance(pres, dict):
        problems.append(f"{lbl}: presence must be an object")
    else:
        st = pres.get("status")
        if not (isinstance(st, list) and st and all(isinstance(v, int) for v in st)):
            problems.append(f"{lbl}: presence.status must be a list of integers")
        if "marker" not in pres:
            problems.append(f"{lbl}: a positive marker is required (absence alone never means EXISTS)")
        else:
            _check_marker(pres["marker"], f"{lbl} presence.marker", problems)
            if not _binds_name(pres["marker"]):
                problems.append(f"{lbl} presence.marker: a positive marker must carry the queried name (equals_name, or {{name}} in "
                                "every text alternative); a field that is merely present proves nothing about this name")
    kn = rule.get("known_name")
    try:
        validate_single_name(kn)
        if rx is not None and not rx.match(kn):
            problems.append(f"{lbl}: known_name does not match its own name_regex")
        if kn in (rule.get("reserved_names") or []):
            problems.append(f"{lbl}: known_name is a reserved name")
    except GuardrailRefusal as e:
        problems.append(f"{lbl}: known_name invalid ({e.message})")
    if not _DATE.match(str(rule.get("verified", ""))):
        problems.append(f"{lbl}: verified must be YYYY-MM-DD")
    for opt in ("reserved_names", "allowed_hosts"):
        v = rule.get(opt)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            problems.append(f"{lbl}: {opt} must be a list of strings")
    if rule.get("selftest_suffix") is not None and not isinstance(rule["selftest_suffix"], str):
        problems.append(f"{lbl}: selftest_suffix must be a string")
    if not isinstance(rule.get("notes"), str) or not rule.get("notes"):
        problems.append(f"{lbl}: notes are required (what the rule relies on, what it cannot see)")
    return problems


def load_rules(path=None, *, strict: bool = True) -> dict:
    """Load and validate the pinned rule file. Returns {'manifest_version','sha256','rules','by_id','problems','path'}."""
    p = Path(path) if path else RULES_FILE
    try:
        raw = p.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RulesError(f"cannot read rules from {p.name}: {type(exc).__name__}") from None
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise RulesError("rule file must be an object with a 'rules' list")
    problems: list[str] = []
    by_id: dict = {}
    for rule in data["rules"]:
        problems.extend(validate_rule(rule))
        if isinstance(rule, dict) and isinstance(rule.get("id"), str):
            if rule["id"] in by_id:
                problems.append(f"duplicate rule id {rule['id']!r}")
            by_id[rule["id"]] = rule
    if strict and problems:
        raise RulesError("invalid rules: " + "; ".join(problems[:5]) + (" ..." if len(problems) > 5 else ""))
    return {"manifest_version": str(data.get("manifest_version", "")), "sha256": hashlib.sha256(raw).hexdigest(),
            "rules": data["rules"], "by_id": by_id, "problems": problems, "path": str(p)}


# =================================================================================================
# response handling
# =================================================================================================

class _Resp:
    __slots__ = ("status", "headers", "body", "url", "truncated")

    def __init__(self, status, headers, body, url, truncated):
        self.status, self.headers, self.body, self.url, self.truncated = status, headers, body, url, truncated


def _normalize(raw, request_url: str) -> _Resp:
    """Accept whatever object the injected fetcher returns; refuse nonsense. Raises ValueError."""
    status = getattr(raw, "status", None)
    if status is None:
        status = getattr(raw, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 999:
        raise ValueError("response has no usable integer status")
    hdrs = {}
    rh = getattr(raw, "headers", None)
    try:
        for k, v in (rh.items() if rh is not None else []):
            hdrs[str(k).lower()] = str(v)[:300]
    except (AttributeError, TypeError, ValueError):
        raise ValueError("response headers are not a mapping") from None
    body = getattr(raw, "body", None)
    if body is None:
        body = getattr(raw, "content", None)
    if body is None:
        body = getattr(raw, "text", b"")
    if isinstance(body, str):
        body = body.encode("utf-8", "replace")
    if not isinstance(body, (bytes, bytearray)):
        raise ValueError("response body is not bytes or text")
    truncated = bool(getattr(raw, "truncated", False))
    if len(body) > MAX_BODY:
        body, truncated = body[:MAX_BODY], True
    url = getattr(raw, "url", None) or getattr(raw, "final_url", None)
    return _Resp(status, hdrs, bytes(body), url if isinstance(url, str) and url else request_url, truncated)


_MISSING = object()


def _jget(obj, path: str):
    cur = obj
    if path == "":
        return cur
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return _MISSING
        elif isinstance(cur, dict):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        else:
            return _MISSING
    return cur


class _Obj(dict):
    """A parsed JSON object. A key that is repeated keeps its last value as the dict value (what a lookup reads); the earlier values
    are in ``earlier`` as (key, value) pairs, so the walk for a sign-in message sees every value the answer holds."""
    earlier: list


def _object_pairs(pairs):
    obj = _Obj()
    obj.earlier = []
    for k, v in pairs:
        if k in obj:
            obj.earlier.append((k, obj[k]))
        obj[k] = v
    return obj


class _Ctx:
    """One response prepared for signal matching. JSON is parsed once, lazily, and never trusted to parse."""

    def __init__(self, resp: _Resp, name: str):
        self.status, self.final_url, self.name = resp.status, resp.url, name
        self.truncated = resp.truncated
        self.text = resp.body.decode("utf-8", "replace")
        self.lower = self.text.lower()
        self._json = _MISSING
        self._parsed = False

    @property
    def json(self):
        if not self._parsed:
            self._parsed = True
            try:
                self._json = json.loads(self.text, object_pairs_hook=_object_pairs)
            except (ValueError, RecursionError, MemoryError):
                self._json = _MISSING
        return self._json


def _fill(tpl: str, name: str) -> str:
    return tpl.replace("{name}", name)


def _clip(value, limit: int = EXCERPT_MAX) -> str:
    """A short printable slice of what matched (no control characters, no line breaks), for the evidence of a result."""
    return re.sub(r"[^\x20-\x7e]", "?", str(value))[:limit]


def _same_account(found: str, wanted: str, sig: dict) -> bool:
    """The account string of the record and the queried name, compared as they are (case folded unless the site is case
    sensitive). An underscore is the same as a space only for a site whose rule says so; 'alice_bob' is not 'Alice Bob'."""
    if sig.get("underscore_is_space"):
        found, wanted = found.replace("_", " "), wanted.replace("_", " ")
    return found == wanted if sig.get("case_sensitive") else found.casefold() == wanted.casefold()


def _name_comparison_fails(sig: dict, v, name: str) -> bool:
    """True when a marker states a comparison with the queried name (equals_name, or equals / contains whose value holds {name})
    and the field does not satisfy it. It is judged first, before any other predicate of the marker (exists, non_empty, a fixed
    contains): the marker is then no match, and no other predicate can stand in for it."""
    named = sig.get("equals_name") or any(isinstance(sig.get(k), str) and "{name}" in sig[k] for k in ("equals", "contains"))
    if not named:
        return False
    if not isinstance(v, str):
        return True
    if sig.get("equals_name") and not _same_account(v, name, sig):
        return True
    if isinstance(sig.get("equals"), str) and "{name}" in sig["equals"] and not _same_account(v, _fill(sig["equals"], name), sig):
        return True
    if isinstance(sig.get("contains"), str) and "{name}" in sig["contains"] and not re.search(re.escape(_fill(sig["contains"], name)), v, re.I):
        return True
    return False


def _signal_match(sig: dict, ctx: _Ctx) -> str | None:
    """The exact short slice of the response that satisfied a signal, or None when it did not."""
    ws = sig.get("when_status")
    if ws is not None and ctx.status not in ws:
        return None
    t = sig["type"]
    if t == "status":
        return f"HTTP {ctx.status}" if ctx.status in sig["values"] else None
    if t == "text":
        c = sig["contains"]
        for x in ([c] if isinstance(c, str) else c):
            needle = _fill(x, ctx.name).lower()
            at = ctx.lower.find(needle)
            if at >= 0:
                raw = re.search(re.escape(needle), ctx.text, re.I)
                return _clip(raw.group(0) if raw else ctx.lower[at:at + len(needle)])
        return None
    if t == "body_equals":
        return _clip(sig["value"]) if ctx.text.strip() == sig["value"] else None
    if t == "redirect":
        m = re.search(sig["final_url_regex"], ctx.final_url)
        return _clip(m.group(0)) if m else None
    j = ctx.json
    if j is _MISSING:
        return None
    if t == "json_empty":
        return "[]" if isinstance(j, list) and not j else None          # the documented answer is an empty list; null and {} are not it
    # every predicate the signal states must hold (a conjunction): a field that merely exists never stands for a field
    # that also has to be the queried name
    v = _jget(j, sig["path"])
    if _name_comparison_fails(sig, v, ctx.name):
        return None
    found: list[str] = []
    if sig.get("exists"):
        if v is _MISSING:
            return None
        found.append(f"{_clip(sig['path'])} present")
    wants_value = bool(sig.get("non_empty")) or "contains" in sig or bool(sig.get("equals_name")) or "equals" in sig
    if not wants_value:
        return found[0] if found else None
    if v is _MISSING or v is None:
        return None
    if sig.get("non_empty"):
        if v in ("", [], {}) or v is False:
            return None
        found.append(f"{_clip(sig['path'])} non-empty")
    if "contains" in sig or sig.get("equals_name") or "equals" in sig:
        if not isinstance(v, str):
            return None
        if "contains" in sig:
            raw = re.search(re.escape(_fill(sig["contains"], ctx.name)), v, re.I)
            if not raw:
                return None
            found.append(_clip(raw.group(0)))
        if sig.get("equals_name"):
            if not _same_account(v, ctx.name, sig):
                return None
            found.append(_clip(v))
        if "equals" in sig:
            if not _same_account(v, _fill(sig["equals"], ctx.name), sig):
                return None
            found.append(_clip(v))
    return _clip(" + ".join(found))


def _signal_hit(sig: dict, ctx: _Ctx) -> bool:
    return _signal_match(sig, ctx) is not None


def _marker_match(marker: dict, ctx: _Ctx) -> str | None:
    if "any_of" in marker:
        for m in marker["any_of"]:
            found = _marker_match(m, ctx)
            if found is not None:
                return found
        return None
    if "all_of" in marker:
        found = [_marker_match(m, ctx) for m in marker["all_of"]]
        return " + ".join(found) if all(f is not None for f in found) else None
    return _signal_match(marker, ctx)


def _marker_hit(marker: dict, ctx: _Ctx) -> bool:
    return _marker_match(marker, ctx) is not None


def describe_signal(sig: dict) -> str:
    """Fixed wording for a rule signal (never page content)."""
    if "any_of" in sig:
        return " or ".join(describe_signal(s) for s in sig["any_of"])
    if "all_of" in sig:
        return " and ".join(describe_signal(s) for s in sig["all_of"])
    t = sig.get("type")
    if t == "status":
        return "HTTP " + "/".join(str(v) for v in sig["values"])
    if t == "text":
        c = sig["contains"]
        return "page text " + " / ".join(repr(x) for x in ([c] if isinstance(c, str) else c))
    if t == "body_equals":
        return f"body equal to {sig['value']}"
    if t == "json_empty":
        return "empty JSON list"
    if t == "redirect":
        return f"redirect to {sig['final_url_regex']}"
    if t == "json_field":
        if sig.get("exists"):
            return f"JSON field '{sig['path']}' present"
        if sig.get("non_empty"):
            return f"JSON field '{sig['path']}' non-empty"
        if sig.get("equals_name"):
            return f"JSON field '{sig['path']}' equal to the name"
        if "contains" in sig:
            return f"JSON field '{sig['path']}' containing {sig['contains']!r}"
        return f"JSON field '{sig['path']}' equal to {sig.get('equals')!r}"
    return "signal"


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _allowed_hosts(rule: dict, name: str) -> set[str]:
    hosts = {_host(_fill(rule["profile_url"], name)), _host(_fill(rule["probe_url"], name))}
    hosts.update(h.lower() for h in rule.get("allowed_hosts", []))
    return {h for h in hosts if h}


def _block_text(ctx: _Ctx, *, weak_any_size: bool = False) -> str | None:
    low = ctx.lower[:200_000]
    for m in STRONG_BLOCK_TEXT:
        if m in low:
            return m
    if weak_any_size or len(ctx.text) < WEAK_BLOCK_MAX_BODY:
        for m in WEAK_BLOCK_TEXT:
            if m in low:
                return m
    return None


def _json_sign_in(node) -> tuple[str | None, bool]:
    """(the sign-in message, whether the whole answer was read). The message is looked for in the PARSED answer, so escapes are
    already decoded: in every string value and every key, at any depth, lists included. A message from the site that asks the
    visitor to sign in is a refusal: never a record and never a missing account, whatever else the answer holds. The walk stops
    at JSON_NODE_LIMIT nodes or JSON_DEPTH_LIMIT levels; then the answer was not read to the end, and the caller must treat it as
    no answer (a sign-in message in the part that was not read would change what the answer means)."""
    stack, seen = [(node, 0)], 0
    while stack:
        if seen >= JSON_NODE_LIMIT:
            return None, False
        cur, depth = stack.pop()
        seen += 1
        if depth > JSON_DEPTH_LIMIT:
            return None, False
        if isinstance(cur, str):
            low = " ".join(cur.casefold().split())
            for m in _JSON_SIGN_IN:
                if m in low:
                    return m, True
        elif isinstance(cur, dict):
            for k, v in list(cur.items()) + list(getattr(cur, "earlier", ())):
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(cur, list):
            stack.extend((v, depth + 1) for v in cur)
    return None, True


def _login_wall(ctx: _Ctx) -> str | None:
    """Why a body that is not JSON is a sign-in page: a password field, or one of the sign-in sentences. A sign-in page
    answers nothing about an account, whatever else it says (it may well repeat the name that was asked for). A JSON answer
    is judged by ``_json_sign_in``."""
    if ctx.json is not _MISSING:
        return None
    if _PASSWORD_FIELD.search(ctx.text[:300_000]):
        return "a password field"
    low = ctx.lower[:200_000]
    for m in LOGIN_WALL_TEXT:
        if m in low:
            return f"the text {m!r}"
    return None


def evaluate(rule: dict, name: str, resp: _Resp, request_url: str) -> dict:
    """Decide the state from one response. Returns {state, error_code, reason, signal, excerpt}."""
    def out(state, code, reason, signal="", excerpt=None):
        return {"state": state, "error_code": code, "reason": reason, "signal": signal, "excerpt": excerpt}

    status = resp.status
    if status in HARD_BLOCK_STATUS:
        code = HARD_BLOCK_STATUS[status]
        extra = ""
        if status == 429 or (status == 403 and resp.headers.get("x-ratelimit-remaining") == "0"):
            code = "RATE_LIMITED"
            extra = " (rate limit)"
        return out(BLOCKED, code, f"HTTP {status}{extra}: the site refused or limited the request; this is not evidence about the account")
    if resp.headers.get("cf-mitigated", "").lower() == "challenge":
        return out(BLOCKED, "CHALLENGE_PAGE", "the site's edge answered with a bot challenge")
    ctx = _Ctx(resp, name)
    # where did the redirects end?
    fh = _host(resp.url)
    req_path = urllib.parse.urlsplit(request_url).path
    fin = urllib.parse.urlsplit(resp.url)
    if fh and fh not in _allowed_hosts(rule, name):
        if fh.startswith(("consent.", "accounts.", "login.")) or LOGIN_PATH.search(fin.path):
            return out(BLOCKED, "CONSENT_OR_LOGIN_WALL", f"redirected to {fh}: a consent or login page")
        return out(UNKNOWN, "OFF_SITE_REDIRECT", f"the request ended on {fh}, outside this site's own hosts")
    if LOGIN_PATH.search(fin.path + ("?" + fin.query if fin.query else "")) and not LOGIN_PATH.search(req_path):
        return out(BLOCKED, "LOGIN_REQUIRED", "redirected to a login page")
    if ctx.json is not _MISSING:
        sign_in, whole = _json_sign_in(ctx.json)
        if sign_in:
            return out(BLOCKED, "LOGIN_REQUIRED", "the answer carries a sign-in message; this is not evidence about the account")
        if not whole:
            return out(UNKNOWN, "ANSWER_TOO_LARGE", "the answer is too large or too deeply nested to be read to the end; "
                                                    "this is not evidence about the account")
    if status >= 500:
        if _block_text(ctx):
            return out(BLOCKED, "CHALLENGE_PAGE", f"HTTP {status} with a challenge page")
        return out(UNKNOWN, "UPSTREAM_5XX", f"HTTP {status}: the site had a server error; this is not evidence about the account")
    wall = _login_wall(ctx)
    if wall:
        return out(BLOCKED, "LOGIN_WALL", f"the page asks the visitor to sign in ({wall}); a sign-in page says nothing about the account")

    pres = rule["presence"]
    seen = _marker_match(pres["marker"], ctx) if status in pres["status"] else None
    present = seen is not None
    absent_sig, absent_seen = None, None
    for cand in rule["absence"]:
        absent_seen = _signal_match(cand, ctx)
        if absent_seen is not None:
            absent_sig = cand
            break
    bt = _block_text(ctx, weak_any_size=bool(present or absent_sig is not None))
    if bt:
        return out(BLOCKED, "CHALLENGE_PAGE", "the page looks like a bot check, captcha or access-denied page")
    if present and absent_sig is not None:
        return out(UNKNOWN, "CONFLICTING_SIGNALS", "the page shows both the positive marker and an absence signal")
    if present:
        return out(EXISTS, None, "positive marker found", f"HTTP {status} and {describe_signal(pres['marker'])}", seen)
    if absent_sig is not None:
        if ctx.truncated and absent_sig["type"] not in ("status", "redirect"):
            return out(UNKNOWN, "BODY_TRUNCATED", "the response was cut before a marker could be found")
        return out(NOT_FOUND, None, "the site's documented 'no such account' signal was seen",
                   f"{describe_signal(absent_sig)}" + (f" with HTTP {status}" if absent_sig["type"] != "status" else ""), absent_seen)
    if ctx.truncated:
        return out(UNKNOWN, "BODY_TRUNCATED", "the response was cut before a marker could be found")
    if status in pres["status"]:
        return out(UNKNOWN, "NO_POSITIVE_MARKER", f"HTTP {status} but neither the positive marker nor an absence signal was found "
                                                 "(an absence of errors is not proof of an account)")
    return out(UNKNOWN, "UNEXPECTED_STATUS", f"HTTP {status} is not a status this rule knows how to read")


# =================================================================================================
# one site
# =================================================================================================

class HostPacer:
    """Sequential pacing: a minimum delay per host and between any two requests."""

    def __init__(self, *, host_delay=MIN_HOST_DELAY, request_delay=MIN_REQUEST_DELAY,
                 clock=time.monotonic, sleep=time.sleep):
        self.host_delay, self.request_delay, self.clock, self.sleep = host_delay, request_delay, clock, sleep
        self._last_host: dict[str, float] = {}
        self._last_any: float | None = None
        self._grant: _Grant | None = None       # only a run that passed its gates hands this out (see _granted_pacer); without it nothing is sent

    def wait(self, host: str) -> None:
        now = self.clock()
        need = 0.0
        if host in self._last_host:
            need = max(need, self.host_delay - (now - self._last_host[host]))
        if self._last_any is not None:
            need = max(need, self.request_delay - (now - self._last_any))
        if need > 0:
            self.sleep(need)

    def done(self, host: str) -> None:
        t = self.clock()
        self._last_host[host] = t
        self._last_any = t


class _Grant:
    """The right to send a few requests: for which names, and how many."""
    __slots__ = ("names", "left")

    def __init__(self, names, requests):
        self.names, self.left = frozenset(names), requests


def _granted_pacer(*, names, requests, clock, sleep) -> HostPacer:
    """The pacer of one run that already passed its gates (acknowledgement, purpose, one valid name, the pause between
    checks). ``check_site`` sends nothing through any other pacer, so a loop over names or sites cannot reach the network
    without those gates. A grant covers only the names it lists and only as many requests as it states."""
    pacer = HostPacer(clock=clock, sleep=sleep)
    pacer._grant = _Grant(names, requests)
    return pacer


def _utc(now) -> str:
    t = now() if callable(now) else dt.datetime.now(dt.timezone.utc)
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quote(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def _error_code_of(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[A-Z_]{3,30}", code):
        return code
    tn = type(exc).__name__.lower()
    if "refus" in tn or "guard" in tn or "ssrf" in tn:
        return "REFUSED_BY_GUARD"
    if "timeout" in tn or isinstance(exc, TimeoutError):
        return "TIMEOUT"
    return "NETWORK_ERROR"


def check_site(rule: dict, name: str, *, http_get, pacer: HostPacer, now=None) -> dict:
    """Check one name on one site with at most one request. Never raises for a site problem.

    It sends nothing unless the pacer carries a grant for exactly this name (check_username and selftest hand one out
    after their own gates), and it refuses a name that validate_single_name would refuse: a request goes out only for
    one valid name that the opt-in, the purpose and the pause between checks were given for."""
    base = {"site_id": rule["id"], "site": rule["site"], "state": UNKNOWN, "url": None, "probe_url": None,
            "method": rule.get("method"), "checked_at": _utc(now), "access": ACCESS, "attempts": [],
            "error_code": None, "reason": "", "evidence": None, "rule_verified": rule.get("verified") or rule.get("observed")}
    if rule["availability"] != "checkable":
        base.update(state=UNKNOWN, error_code="CANNOT_CHECK_WITHOUT_LOGIN",
                    reason=f"cannot be checked without login ({rule['reason_code']}): {rule['reason']}")
        return finish(base, name)
    if name not in (".", ".."):                  # a dot segment is answered below as INVALID_NAME, with no request
        if validate_single_name(name) != name:
            raise GuardrailRefusal("BAD_NAME", "the name is not one plain account name (a leading @ or white space is stripped by the caller)")
    rx = re.compile(rule["name_regex"])
    if name in (".", "..") or name in rule.get("reserved_names", []) or not rx.match(name):
        why = ("a dot path segment" if name in (".", "..")
               else "a reserved path on this site" if name in rule.get("reserved_names", [])
               else f"does not match the site's name rule {rule['name_regex']}")
        base.update(state=INVALID_NAME, error_code="INVALID_NAME", reason=f"the name {why}; no request was made")
        return finish(base, name)
    q = _quote(name)
    profile = rule["profile_url"].replace("{name}", q)
    probe = rule["probe_url"].replace("{name}", q)
    base.update(url=profile, probe_url=probe)
    grant = getattr(pacer, "_grant", None)
    if not isinstance(grant, _Grant) or grant.left < 1 or name not in grant.names:
        raise GuardrailRefusal("GATE_REQUIRED", "a request goes out only inside check_username or selftest, which first ask for the "
                                                "opt-in, a stated purpose, exactly one name and the pause between checks; nothing was sent")
    grant.left -= 1
    host = _host(probe)
    pacer.wait(host)
    t0 = pacer.clock()
    attempt = {"n": 1, "method": rule["method"], "url": probe, "http_status": None, "outcome": "error",
               "error_code": None, "elapsed_ms": None}
    try:
        raw = http_get(probe, rule["method"], {"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.8, */*;q=0.5"})
    except Exception as exc:  # the injected fetcher may raise anything; none of it is an answer about the account
        pacer.done(host)
        code = _error_code_of(exc)
        attempt.update(error_code=code, elapsed_ms=round((pacer.clock() - t0) * 1000))
        base["attempts"].append(attempt)
        base.update(state=UNKNOWN, error_code=code,
                    reason=("the address guard refused this destination" if code == "REFUSED_BY_GUARD"
                            else "the request failed before any answer; this is not evidence about the account"))
        return finish(base, name)
    pacer.done(host)
    attempt["elapsed_ms"] = round((pacer.clock() - t0) * 1000)
    try:
        resp = _normalize(raw, probe)
    except ValueError as exc:
        attempt.update(error_code="BAD_RESPONSE")
        base["attempts"].append(attempt)
        base.update(state=UNKNOWN, error_code="BAD_RESPONSE", reason=f"the fetcher returned an unusable response ({exc})")
        return finish(base, name)
    attempt.update(http_status=resp.status, outcome="response")
    ra = resp.headers.get("retry-after", "")
    if re.fullmatch(r"\d{1,6}", ra):
        attempt["retry_after_s"] = int(ra)
    verdict = evaluate(rule, name, resp, probe)
    attempt["error_code"] = verdict["error_code"]
    base["attempts"].append(attempt)
    base.update(state=verdict["state"], error_code=verdict["error_code"], reason=verdict["reason"],
                evidence={"http_status": resp.status, "signal": verdict["signal"] or None, "excerpt": verdict["excerpt"],
                          "final_host": _host(resp.url)})
    return finish(base, name)


def finish(result: dict, name: str) -> dict:
    result["sentence"] = render_sentence(result, name)
    return result


def _method_text(r: dict) -> str:
    ev = r.get("evidence") or {}
    text = f"{r['method']} {r['probe_url']}: {ev.get('signal') or 'HTTP ' + str(ev.get('http_status'))}"
    if ev.get("excerpt"):
        text += f"; the response contained {json.dumps(ev['excerpt'])}"      # the exact slice that matched, quoted
    return text


def render_sentence(r: dict, name: str) -> str:
    """The fixed wording. Evidence about a name at one site, never an identity claim."""
    s, st, t = r["site"], r["state"], r["checked_at"]
    if st == EXISTS:
        return (f"An account named {name} exists on {s} at {r['url']}, checked at {t} (UTC) by method "
                f"{_method_text(r)}. This does not say who runs it.")
    if st == NOT_FOUND:
        return (f"No account named {name} was found on {s} (looked at {r['url']}), checked at {t} (UTC) by method "
                f"{_method_text(r)}. This does not prove that no such account exists or ever existed.")
    if st == INVALID_NAME:
        return f"The name {name} cannot exist on {s}: {r['reason']}."
    if st == BLOCKED:
        return (f"Could not check {name} on {s}: the site blocked or limited the request ({r['error_code']}), at {t} (UTC). "
                "This is not evidence that the account does not exist.")
    return f"Could not determine whether an account named {name} exists on {s} ({r['error_code']}: {r['reason']}), at {t} (UTC)."


# =================================================================================================
# one run
# =================================================================================================

_PROCESS = {"last_name_check": None}
_PROCESS_LOCK = threading.Lock()


def _reset_process_state_for_tests() -> None:
    _PROCESS["last_name_check"] = None


def _need_fetcher(http_get):
    if not callable(http_get):
        raise GuardrailRefusal("BAD_FETCHER", "an http_get callable must be injected; this module opens no sockets itself")


def check_username(name, sites, *, acknowledge_opt_in, purpose, http_get, rules=None, env=None, now=None,
                   clock=time.monotonic, sleep=time.sleep) -> dict:
    """Check ONE name on the named sites. Raises GuardrailRefusal before any request when a rule is broken.

    There is deliberately no proxy, retry, batch, wildcard, variant, file or scheduling parameter.
    """
    if acknowledge_opt_in is not True:
        raise GuardrailRefusal("ACK_REQUIRED", "this check runs only on the user's explicit request for this one claim; "
                                               "pass the acknowledgement (--acknowledge-opt-in) to confirm it")
    refuse_if_automated(env)
    _need_fetcher(http_get)
    name = validate_single_name(name)
    purpose = validate_purpose(purpose)
    rules = rules or load_rules()
    chosen = select_sites(sites, rules)
    with _PROCESS_LOCK:          # the read, the refusal and the write are one step, so two overlapping calls cannot both pass
        last = _PROCESS["last_name_check"]
        t_now = clock()
        if last is not None and t_now - last < MIN_NAME_INTERVAL:
            raise GuardrailRefusal("TOO_SOON", f"a second username check within {int(MIN_NAME_INTERVAL)} seconds in one process is "
                                               "refused: one name per call, and no loops")
        _PROCESS["last_name_check"] = t_now
    pacer = _granted_pacer(names=(name,), requests=len(chosen), clock=clock, sleep=sleep)
    results, stop = [], False
    for rule in chosen:
        if stop:
            r = {"site_id": rule["id"], "site": rule["site"], "state": UNKNOWN, "url": None, "probe_url": None,
                 "method": rule.get("method"), "checked_at": _utc(now), "access": ACCESS,
                 "attempts": [{"n": 0, "outcome": "skipped", "error_code": "SKIPPED_AFTER_BLOCK"}],
                 "error_code": "SKIPPED_AFTER_BLOCK", "reason": "not requested: an earlier site blocked the run, and the run stops on the first block",
                 "evidence": None, "rule_verified": rule.get("verified") or rule.get("observed")}
            results.append(finish(r, name))
            continue
        r = check_site(rule, name, http_get=http_get, pacer=pacer, now=now)
        results.append(r)
        if r["state"] == BLOCKED:
            stop = True
    return {"schema": SCHEMA, "tool": TOOL_NAME, "version": __version__, "name": name, "purpose": purpose,
            "checked_at": _utc(now), "access": ACCESS, "rules_version": rules["manifest_version"],
            "rules_sha256": rules["sha256"], "results": results,
            "summary": {s: sum(1 for r in results if r["state"] == s) for s in STATES},
            "completeness_verified": False, "empty_is_not_absence": True, "notice": NOTICE}


# =================================================================================================
# self-test of the rules (by hand only)
# =================================================================================================

def make_random_name(rule: dict, rng=None) -> str | None:
    """A random name that the rule's own regex accepts, 20 characters when the regex allows it."""
    rng = rng or secrets.SystemRandom()
    rx = re.compile(rule["name_regex"])
    suffix = rule.get("selftest_suffix", "")
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for length in (20, 15, 12, 8, 6):
        for _ in range(8):
            cand = rng.choice("abcdefghijklmnopqrstuvwxyz") + "".join(rng.choice(alphabet) for _ in range(length - 1)) + suffix
            if rx.match(cand) and cand not in rule.get("reserved_names", []):
                return cand
    return None


def selftest(site_ids, *, acknowledge_opt_in, http_get, rules=None, env=None, now=None, clock=time.monotonic,
             sleep=time.sleep, rng=None) -> dict:
    """For each checkable rule: a random name must give NOT_FOUND and the known name EXISTS. Two requests
    per site, sequential, paced. Never scheduled, never writes anything: the caller records the date."""
    if acknowledge_opt_in is not True:
        raise GuardrailRefusal("ACK_REQUIRED", "the rule self-test is run by hand: pass --acknowledge-opt-in")
    refuse_if_automated(env)
    _need_fetcher(http_get)
    rules = rules or load_rules()
    chosen = select_sites(site_ids, rules, limit=MAX_SELFTEST_SITES)
    pacer = _granted_pacer(names=(), requests=0, clock=clock, sleep=sleep)
    out = []
    for rule in chosen:
        item = {"site_id": rule["id"], "site": rule["site"], "passed": False, "problems": []}
        if rule["availability"] != "checkable":
            item.update(skipped=True, problems=["not a checkable rule"])
            out.append(item)
            continue
        rnd = make_random_name(rule, rng)
        if rnd is None:
            item["problems"].append("NO_RANDOM_CANDIDATE: could not build a random name that the rule regex accepts")
            out.append(item)
            continue
        pacer._grant = _Grant((rnd, rule["known_name"]), 2)      # the two names of this rule's own test, nothing a caller chose
        r1 = check_site(rule, rnd, http_get=http_get, pacer=pacer, now=now)
        r2 = check_site(rule, rule["known_name"], http_get=http_get, pacer=pacer, now=now)
        item.update(random_name=rnd, random_state=r1["state"], random_error=r1["error_code"],
                    known_name=rule["known_name"], known_state=r2["state"], known_error=r2["error_code"])
        if r1["state"] != NOT_FOUND:
            item["problems"].append(f"random name gave {r1['state']} ({r1['error_code']}), expected NOT_FOUND")
        if r2["state"] != EXISTS:
            item["problems"].append(f"known name gave {r2['state']} ({r2['error_code']}), expected EXISTS")
        item["passed"] = not item["problems"]
        if item["passed"]:
            item["passed_at"] = _utc(now)
        out.append(item)
        if r1["state"] == BLOCKED or r2["state"] == BLOCKED:
            break   # stop on the first block, like a check
    return {"schema": SCHEMA + "-selftest", "tool": TOOL_NAME, "version": __version__, "checked_at": _utc(now),
            "rules_version": rules["manifest_version"], "results": out,
            "passed": bool(out) and all(i["passed"] for i in out),
            "note": "Update 'verified' in the rule file by hand for each rule that passed. Nothing was written."}


# =================================================================================================
# offline doctor
# =================================================================================================

def doctor(rules_path=None, env=None, today=None) -> dict:
    """Offline checks only; no network is used. ok is False when a rule is invalid or the rule file is unreadable."""
    env = os.environ if env is None else env
    report = {"schema": SCHEMA + "-doctor", "tool": TOOL_NAME, "version": __version__, "network": "not used",
              "python": ".".join(map(str, sys.version_info[:3])), "python_ok": sys.version_info >= (3, 11),
              "checks": [], "warnings": [], "ok": True}
    try:
        rules = load_rules(rules_path, strict=False)
    except RulesError as exc:
        report.update(ok=False)
        report["checks"].append({"name": "rules", "ok": False, "detail": str(exc)})
        return report
    report["rules_version"], report["rules_sha256"] = rules["manifest_version"], rules["sha256"]
    report["checks"].append({"name": "rules valid", "ok": not rules["problems"], "detail": rules["problems"][:10]})
    checkable = [r for r in rules["rules"] if r.get("availability") == "checkable"]
    report["counts"] = {"checkable": len(checkable), "cannot_check_without_login": len(rules["rules"]) - len(checkable)}
    t = today or dt.datetime.now(dt.timezone.utc).date()
    stale = []
    for r in checkable:
        try:
            age = (t - dt.date.fromisoformat(r["verified"])).days
        except (ValueError, KeyError, TypeError):
            continue
        if age > STALE_DAYS:
            stale.append({"id": r["id"], "verified": r["verified"], "age_days": age})
    if stale:
        report["warnings"].append({"code": "STALE_RULES", "detail": stale,
                                   "action": "run the self-test by hand, then update 'verified' (rules are never refreshed automatically)"})
    report["checks"].append({"name": "python 3.11+", "ok": report["python_ok"], "detail": report["python"]})
    auto = [v for v in _AUTOMATION_ENV if str(env.get(v, "")).strip().lower() not in ("", "0", "false", "no")]
    if auto:
        report["warnings"].append({"code": "AUTOMATED_CONTEXT", "detail": auto, "action": "checks and self-tests refuse to run in this context"})
    proxies = [v for v in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy") if env.get(v)]
    if proxies:
        report["warnings"].append({"code": "PROXY_ENV_PRESENT", "detail": proxies,
                                   "action": "this module has no proxy option and the reference fetcher ignores these variables"})
    report["ok"] = all(c["ok"] for c in report["checks"])
    return report


# =================================================================================================
# command line
# =================================================================================================

def _reference_fetcher():
    """Load aibf_netfetch.py from this file's own folder (works under python -I, where the script folder is
    not on sys.path, and never from the current directory)."""
    import importlib.util
    path = Path(__file__).with_name("aibf_netfetch.py")
    spec = importlib.util.spec_from_file_location("aibf_netfetch", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise RulesError("the reference fetcher aibf_netfetch.py is missing; inject an http_get instead")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("aibf_netfetch", mod)
    spec.loader.exec_module(mod)
    return mod.make_fetcher(timeout=20, max_bytes=MAX_BODY)


def _fmt_text(report: dict) -> str:
    lines = []
    for r in report["results"]:
        lines.append(f"[{r['state']}] {r['sentence']}")
    lines.append("")
    lines.append(report["notice"])
    return "\n".join(lines)


def _sites_table(rules: dict) -> list[dict]:
    rows = []
    for r in rules["rules"]:
        rows.append({"id": r["id"], "site": r["site"], "availability": r["availability"],
                     "verified": r.get("verified") or r.get("observed"), "name_regex": r.get("name_regex"),
                     "reason": r.get("reason")})
    return rows


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="aibf handle",
        description="Check whether ONE exact account name exists on named public sites. Evidence for one specific public "
                    "claim, not a people-search tool: one name per call, explicit opt-in, a stated purpose, at most "
                    f"{MAX_SITES_PER_RUN} named sites, sequential requests with a delay, no login, no proxy, no batch, no schedule. "
                    "Exit codes: 0 every site gave a definite state, 3 report produced but some site was BLOCKED or UNKNOWN, "
                    "2 refused or bad usage, 4 internal error.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check one name on the named sites (needs --acknowledge-opt-in)")
    c.add_argument("--name", required=True, action="append", help="the one exact account name (no lists, wildcards, e-mail addresses or files); repeating it is refused")
    c.add_argument("--site", action="append", required=True, metavar="ID", help="site id; repeat for up to %d sites; see 'sites'" % MAX_SITES_PER_RUN)
    c.add_argument("--purpose", required=True, action="append", help="the public claim this check is meant to verify (stored only in the report); give it once")
    c.add_argument("--acknowledge-opt-in", action="store_true", help="confirm that the user asked for this one-name check")
    c.add_argument("--format", choices=("json", "text"), default="json")
    s = sub.add_parser("sites", help="list the sites in the pinned rule file (offline)")
    s.add_argument("--format", choices=("json", "text"), default="json")
    t = sub.add_parser("selftest", help="run the rule self-test against the live sites, by hand (needs --acknowledge-opt-in)")
    t.add_argument("--site", action="append", metavar="ID", help="rule id; repeat, or use --every-rule")
    t.add_argument("--every-rule", action="store_true", help="test every checkable rule (maintenance only)")
    t.add_argument("--acknowledge-opt-in", action="store_true", help="confirm that you are running this by hand")
    d = sub.add_parser("doctor", help="offline checks of the rule file and the environment (no network)")
    d.add_argument("--format", choices=("json", "text"), default="json")
    return ap


def main(argv=None, *, http_get=None, env=None, stdout=None, stderr=None, now=None, clock=time.monotonic,
         sleep=time.sleep, rules=None) -> int:
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    emit = lambda obj: print(json.dumps(obj, indent=2, ensure_ascii=False), file=stdout)  # noqa: E731
    try:
        if args.cmd == "check":
            # argparse would silently keep the last of a repeated option; the one-name guard must see every one of them
            if len(args.name) != 1:
                raise GuardrailRefusal("BAD_NAME", f"one name per call: --name was given {len(args.name)} times")
            if len(args.purpose) != 1:
                raise GuardrailRefusal("PURPOSE_REFUSED", f"one purpose per call: --purpose was given {len(args.purpose)} times")
            args.name, args.purpose = args.name[0], args.purpose[0]
        if args.cmd == "doctor":
            rep = doctor(env=env)
            if args.format == "json":
                emit(rep)
            else:
                for c in rep["checks"]:
                    print(f"{'ok  ' if c['ok'] else 'FAIL'} {c['name']}", file=stdout)
                for w in rep["warnings"]:
                    print(f"warn {w['code']}: {w['action']}", file=stdout)
            return 0 if rep["ok"] else 1
        rl = rules or load_rules()
        if args.cmd == "sites":
            rows = _sites_table(rl)
            if args.format == "json":
                emit({"rules_version": rl["manifest_version"], "rules_sha256": rl["sha256"], "sites": rows})
            else:
                for r in rows:
                    print(f"{r['id']:<16} {r['availability']:<28} {r['verified']}  {r['site']}", file=stdout)
            return 0
        fetch = http_get
        if fetch is None:
            fetch = _reference_fetcher()   # a repo that vendors this module injects its own fetcher instead
        if args.cmd == "check":
            rep = check_username(args.name, args.site, acknowledge_opt_in=args.acknowledge_opt_in, purpose=args.purpose,
                                 http_get=fetch, rules=rl, env=env, now=now, clock=clock, sleep=sleep)
            if args.format == "text":
                print(_fmt_text(rep), file=stdout)
            else:
                emit(rep)
            definite = all(r["state"] in (EXISTS, NOT_FOUND, INVALID_NAME) for r in rep["results"])
            return 0 if definite else 3
        if args.cmd == "selftest":
            ids = [r["id"] for r in rl["rules"] if r["availability"] == "checkable"] if args.every_rule else (args.site or [])
            rep = selftest(ids, acknowledge_opt_in=args.acknowledge_opt_in, http_get=fetch, rules=rl, env=env, now=now,
                           clock=clock, sleep=sleep)
            emit(rep)
            return 0 if rep["passed"] else 1
    except GuardrailRefusal as e:
        print(f"refused: {e.code}: {e.message}", file=stderr)
        return 2
    except RulesError as e:
        print(f"error: {e}", file=stderr)
        return 4
    except Exception as e:  # noqa: BLE001 - a last-resort net so a bug never prints a traceback with page data
        print(f"internal error: {type(e).__name__}", file=stderr)
        return 4
    return 4


if __name__ == "__main__":
    sys.exit(main())
