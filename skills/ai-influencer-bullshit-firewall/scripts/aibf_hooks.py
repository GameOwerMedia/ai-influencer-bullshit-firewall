"""Benchmark brags in a post, and the dormant call to the sister tool SHBF.

extract_benchmark_claims(text) finds the places where a post brags about a benchmark ("beats X on Y", "outperforms",
"state of the art", "#1 on", "+N% on") and returns them as rows. It is offline, pure text, and uses the versioned
alias list in aibf_rules/benchmarks.json. Finding a brag is not judging it: with no sister tool every brag that only
the author states stays UNCHECKED, which part F of the level counts (aibf_score.py).

call_shbf(claims) hands brags to SHBF (Silicon Hype Bullshit Firewall) as an EXTERNAL command line program. It is
dormant: nothing is configured by default, so no process starts and nothing touches the network. SHBF is switched on by
the user, by AIBF_SHBF (a path) or the key "shbf" in <home>/integrations.json. This module never imports SHBF, only the
subcommands in SHBF_ALLOWED are ever passed to it, it runs with a minimal environment (no tokens, no keys), in its own
state folder (SHBF_HOME=<home>/shbf), with a timeout and a cap on the size of its output. What comes back is untrusted
evidence: only a validated bf.verdict/1 block with a number between 0 and 999 is used, never any of its text.
A late, oversized, malformed or BLOCKED answer counts as UNCHECKED, never as "clean".
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
RULES_FILE = HERE / "aibf_rules" / "benchmarks.json"

MAX_OUT = 200_000
MAX_ERR = 4_000
MAX_SPAN = 200
MAX_CLAIMS = 12          # brags extracted from one post
MAX_SHBF_CALLS = 4       # brags handed to SHBF in one check
SHBF_ALLOWED = ("claim", "doctor")
SAFE_ENV_KEYS = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA",
                 "LOCALAPPDATA", "COMSPEC", "PATHEXT", "LANG", "LC_ALL")

# Used only when aibf_rules/benchmarks.json is missing (an installed copy that lost its rule folder).
_FALLBACK_RULES = {
    "version": 0,
    "benchmarks": {"MMLU": ["mmlu"], "HumanEval": ["humaneval"], "SWE-bench": ["swe-bench"], "GSM8K": ["gsm8k"],
                   "GPQA": ["gpqa"], "LMArena": ["lmarena", "chatbot arena"]},
    "model_names": r"\b(?:gpt-?\d[a-z0-9.-]*|chatgpt|claude|gemini|llama-?\d[a-z0-9.-]*|mistral|qwen\d*|deepseek)\b",
    "ai_context": r"\b(?:ai|llm|model|models|agent|chatbot|benchmark|leaderboard|gpt|claude|gemini|llama)\b",
    "metrics": ["pass@1", "accuracy", "win rate", "elo", "f1"],
    "unfalsifiable": ["better than the rest", "best model ever", "state of the art", "state-of-the-art", "sota"],
}

_RULES_CACHE: dict = {}


def load_rules(path: Path | None = None) -> dict:
    """The benchmark rule file (versioned), or the small built-in list when the file is missing or broken."""
    key = str(path or RULES_FILE)
    if key in _RULES_CACHE:
        return _RULES_CACHE[key]
    rules = None
    try:
        raw = json.loads(Path(key).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("benchmarks"), dict):
            rules = {**_FALLBACK_RULES, **raw}
    except (OSError, ValueError):
        rules = None
    if rules is None:
        rules = dict(_FALLBACK_RULES)
    _RULES_CACHE[key] = rules
    return rules


def _alias_table(rules: dict) -> list[tuple[re.Pattern, str]]:
    rows = []
    for canon, aliases in rules["benchmarks"].items():
        for a in sorted({canon.lower(), *[str(x).lower() for x in aliases]}, key=len, reverse=True):
            rows.append((re.compile(r"(?<![\w-])" + re.escape(a).replace(r"\ ", r"[ -]") + r"(?![\w-])", re.I), canon))
    return rows


_LEFT_QUOTE = chr(0x201C)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9#\"'(" + _LEFT_QUOTE + r"])|[\r\n]+")
_NUM = r"\d{1,3}(?:[.,]\d{1,2})?"
_PCT = re.compile(r"(?<![\w.])(\+?\s?" + _NUM + r")\s?%")
_BEATS = re.compile(r"\b(beats?|beating|outperform(?:s|ed|ing)?|surpass(?:es|ed|ing)?)\s+"
                    r"(?:every\w*|all\b|the\b)?\s*([^,;.]{0,60}?)(?=\s+(?:on|in|at|across|by|with|for)\b|[,;.]|$)", re.I)
_BETTER = re.compile(r"\bbetter than\s+([^,;.]{1,60}?)(?=\s+(?:on|in|at|across|by|with|for)\b|[,;.]|$)", re.I)
_SOTA = re.compile(r"\b(?:sota|state[- ]of[- ]the[- ]art)\b", re.I)
_NUMBER_ONE = re.compile(r"(?:#\s?1|\bno\.?\s?1|\bnumber[- ]?(?:one|1))\s+(?:on|in|at)\b", re.I)
_GAIN = re.compile(r"\+\s?" + _NUM + r"\s?%\s+(?:on|in|over|vs\.?|versus)\b", re.I)
_SCORE = re.compile(r"\b(?:scores?|scored|achieves?|achieved|hits?|reaches|reached|gets|got|gives|hitting)\b[^.\n]{0,30}?(" + _NUM + r"\s?%?)\s+(?:on|in)\b", re.I)
_LEADERBOARD = re.compile(r"\b(?:leaderboard|benchmark|benchmarks|arena|bench)\b", re.I)
_PRONOUN = {"it", "this", "that", "which", "who", "we", "they", "she", "he", "and", "but", "also", "now", "just", "then",
            "our", "the", "a", "an", "new", "latest", "model", "models", "ai", "tool", "tools", "app", "agent", "version"}


# Zero-width and soft-hyphen characters are removed before matching, so they cannot split a benchmark name.
_ZERO_WIDTH = re.compile("[" + "".join(chr(c) for c in (0x00AD, 0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)) + "]")


def _clean_span(s: str) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:MAX_SPAN]


def _subject_model(prefix: str, models_rx) -> str | None:
    """The model a brag is about: the name-like words right before the trigger ("Zeta-7B beats ..."). None when unclear."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*", prefix)[-4:]
    picked: list[str] = []
    for w in reversed(words):
        if w.lower() in _PRONOUN:
            break
        if not (w[0].isupper() or any(c.isdigit() for c in w) or "-" in w or models_rx.fullmatch(w)):
            break
        picked.append(w)
    return " ".join(reversed(picked))[:60] or None


# A brag that is denied is not a brag: "not state of the art", "did not beat X on Y", "isn't #1", "never outperformed".
# Only the words right before the trigger count, inside the same clause, so "I can't believe Zeta beats X" is still a brag.
_CLAUSE_BREAK = re.compile(r"[,;:]|\b(?:but|although|though|however|while|whereas)\b", re.I)
_NEGATED_TAIL = re.compile(
    r"(?:\bnot|\bnever|\bcannot|\bno longer|\bfail(?:s|ed)? to|\b\w+n['\u2019]t)"
    r"(?:\s+(?:yet|even|really|actually|quite|always|ever|the|a|an|to|be|been|being|able|currently|exactly|that|so|any|"
    r"come|close|nearly|near|remotely|anywhere))*\s*$", re.I)


def _negated(sent: str, pos: int) -> bool:
    """True when the trigger at pos is denied by the words right before it in its clause."""
    clause = _CLAUSE_BREAK.split(sent[:pos])[-1]
    return bool(_NEGATED_TAIL.search(clause))


def _metric_in(text: str, rules: dict) -> str | None:
    low = text.lower()
    for m in rules.get("metrics") or []:
        if re.search(r"(?<![\w@])" + re.escape(str(m).lower()) + r"(?![\w])", low):
            return str(m)
    return None


def _norm_key(row: dict) -> tuple:
    return tuple(str(row.get(k) or "").lower() for k in ("model", "benchmark", "metric", "score", "baseline", "wording"))


def _bench_near(sent: str, pos: int, table) -> str | None:
    """The benchmark a brag is about: the first alias at or after the trigger, else the first alias in the sentence."""
    hits = sorted((m.start(), canon) for rx, canon in table for m in [rx.search(sent)] if m)
    after = [h for h in hits if h[0] >= pos]
    pick = after[0] if after else (hits[0] if hits else None)
    return pick[1] if pick else None


def _benches_in(segment: str, table) -> list[str]:
    """Every benchmark named in a stretch of text, in the order they appear, each once."""
    hits = sorted((m.start(), canon) for rx, canon in table for m in [rx.search(segment)] if m)
    out: list[str] = []
    for _, canon in hits:
        if canon not in out:
            out.append(canon)
    return out


def _next_trigger(sent: str, pos: int) -> int:
    """Where the next brag trigger starts after pos, or the end of the sentence."""
    starts = [m.start() for rx in (_NUMBER_ONE, _GAIN, _SCORE, _SOTA, _BEATS, _BETTER) for m in [rx.search(sent, pos)] if m]
    return min(starts) if starts else len(sent)


def extract_benchmark_claims(text: str) -> list[dict]:
    """Rows {"model", "benchmark", "metric", "score", "baseline", "wording", "span"} for every benchmark brag in text.
    wording is one of beats, outperforms, surpasses, state-of-the-art, number-one, percent-gain, reported-score or
    unfalsifiable (a brag with no benchmark and no number that nobody can ever check). span is the quoted words, at
    most 200 characters. Offline; no model, no network. At most MAX_CLAIMS rows, each distinct brag once."""
    if not isinstance(text, str) or not text.strip():
        return []
    text = _ZERO_WIDTH.sub("", text)
    rules = load_rules()
    table = _alias_table(rules)
    models_rx = re.compile(rules["model_names"], re.I)
    ai_rx = re.compile(rules["ai_context"], re.I)
    unf = [str(x).lower() for x in rules.get("unfalsifiable") or []]
    post_is_about_ai = bool(ai_rx.search(text[:200_000])) or any(rx.search(text[:200_000]) for rx, _ in table)
    rows: list[dict] = []
    seen: set = set()

    def add(row: dict) -> None:
        key = _norm_key(row) + ((row["span"].lower(),) if row["wording"] == "unfalsifiable" else ())
        if key in seen or len(rows) >= MAX_CLAIMS:
            return
        seen.add(key)
        rows.append(row)

    for sent in _SENT_SPLIT.split(text[:200_000]):
        sent = re.sub(r"[\x00-\x1f\x7f\s]+", " ", sent).strip()[:800]
        if not sent:
            continue
        has_leaderboard_word = bool(_LEADERBOARD.search(sent))
        has_model = bool(models_rx.search(sent))
        any_bench = _bench_near(sent, 0, table)
        metric = _metric_in(sent, rules)
        pct = _PCT.search(sent)
        benches_done: set = set()

        def make(wording, pos, baseline=None, score=None, subject=False, bench="near") -> dict:
            b = _bench_near(sent, pos, table) if bench == "near" else bench
            if b:
                benches_done.add(b)
            return {"model": _subject_model(sent[:pos], models_rx) if subject else None, "benchmark": b, "metric": metric,
                    "score": score, "baseline": baseline, "wording": wording, "span": _clean_span(sent)}

        # "<X> beats|outperforms|surpasses <Y> on <benchmark>"
        for m in _BEATS.finditer(sent):
            if _negated(sent, m.start()):
                continue
            base = _clean_span(m.group(2)) or None
            if base and re.fullmatch(r"(?i)(?:everything|everyone|all|the rest|anything)(?: else)?", base):
                continue                                   # "beats everything" is the vague kind, handled below
            bench = _bench_near(sent, m.end(), table)
            base_is_model = bool(base and models_rx.search(base))
            if not (bench or pct or base_is_model):
                continue                                   # "this hack beats the algorithm" is not an AI benchmark brag
            verb = m.group(1).lower()
            wording = "outperforms" if verb.startswith("outperform") else ("surpasses" if verb.startswith("surpass") else "beats")
            sc = pct.group(1).replace(" ", "") + "%" if pct else None
            named = _benches_in(sent[m.end():_next_trigger(sent, m.end())], table) or [bench]
            for b in named:
                add(make(wording if (b or sc) else "unfalsifiable", m.start(), baseline=base, score=sc, subject=True, bench=b))
        for m in _BETTER.finditer(sent):
            if _negated(sent, m.start()):
                continue
            base = _clean_span(m.group(1)) or None
            if base and re.fullmatch(r"(?i)(?:the rest|everything(?: else)?|anything(?: else)?|all the others|everyone)", base):
                continue
            if _bench_near(sent, m.end(), table) or (has_model and pct):
                add(make("beats", m.start(), baseline=base, score=pct.group(1).replace(" ", "") + "%" if pct else None, subject=True))
        # "#1 on <benchmark or leaderboard>"; "#1 on Product Hunt" is not a benchmark
        m = _NUMBER_ONE.search(sent)
        if m and not _negated(sent, m.start()) and (_bench_near(sent, m.end(), table) or has_leaderboard_word):
            add(make("number-one", m.end(), score="1"))
        # "+N% on <benchmark>"
        m = _GAIN.search(sent)
        if m and not _negated(sent, m.start()) and (_bench_near(sent, m.end(), table) or has_leaderboard_word):
            add(make("percent-gain", m.end(), score=m.group(0).split("%")[0].replace(" ", "") + "%"))
        # "scores 92.3% on <benchmark>"
        for m in _SCORE.finditer(sent):
            if not _negated(sent, m.start()) and _bench_near(sent, m.end(), table):
                add(make("reported-score", m.end(), score=m.group(1).replace(" ", "")))
        # SOTA / state of the art: specific when a benchmark is named after it, vague otherwise
        m = _SOTA.search(sent)
        if m and not _negated(sent, m.start()):
            b = _bench_near(sent, m.end(), table) if any_bench else None
            if b and b not in benches_done:
                add(make("state-of-the-art", m.end()))
            elif not b and not rows_in_sentence(rows, sent) and post_is_about_ai:
                add(make("unfalsifiable", m.start()))
        # vague superlatives about an AI product
        if not rows_in_sentence(rows, sent) and post_is_about_ai:
            low = sent.lower()
            for phrase in unf:
                i = low.find(phrase)
                if i >= 0 and phrase not in ("sota", "state of the art", "state-of-the-art") and not _negated(sent, i):
                    add(make("unfalsifiable", i))
                    break
    return rows


def rows_in_sentence(rows: list[dict], sent: str) -> bool:
    """True when a brag taken from this very sentence is already in rows (span is the sentence, cut to 200 characters)."""
    span = _clean_span(sent)
    return any(r["span"] == span for r in rows)


def settle_hint(claim: dict) -> str:
    """One sentence that says what would settle a brag."""
    if claim.get("wording") == "unfalsifiable":
        return "no benchmark or number is named, so no test can settle it; ask for the exact benchmark, version and score"
    bench = claim.get("benchmark") or "the named benchmark"
    return (f"reproduce it on {bench} with the published harness and settings, or use the sister tool SHBF "
            "(`shbf claim`); until then only the author says so")


# ------------------------------------------------------------------------------------------------ SHBF, dormant

def home_dir(env=None) -> Path:
    """The AIBF home without creating it: AIBF_HOME, else what the engine resolves (local.json), else ~/.aibf."""
    env = os.environ if env is None else env
    if env.get("AIBF_HOME"):
        return Path(env["AIBF_HOME"]).expanduser().absolute()
    eng = sys.modules.get("aibf")
    if eng is not None and hasattr(eng, "home_source"):
        try:
            return Path(eng.home_source()[0])
        except Exception:
            pass
    return Path.home() / ".aibf"


def load_config(env=None, path=None) -> dict:
    """<home>/integrations.json (optional). Only the key "shbf" is read. A broken file is reported, never raised."""
    env = os.environ if env is None else env
    p = Path(path) if path else home_dir(env) / "integrations.json"
    cfg: dict = {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as exc:
        cfg["config_error"] = f"{p.name}: {type(exc).__name__}"
        return cfg
    if not isinstance(raw, dict):
        cfg["config_error"] = f"{p.name}: not a JSON object"
        return cfg
    if isinstance(raw.get("shbf"), str) and raw["shbf"].strip():
        cfg["shbf"] = raw["shbf"].strip()
    return cfg


def _is_file(p) -> bool:
    try:
        return Path(p).is_file()
    except OSError:
        return False


def shbf_script(cfg=None, env=None):
    """(path or None, via). The path comes from AIBF_SHBF, else the key "shbf" in integrations.json; never a default and
    never a search of the disk or of PATH. A folder is searched in three fixed places for shbf.py."""
    env = os.environ if env is None else env
    cfg = cfg or {}
    if env.get("AIBF_SHBF"):
        value, via = env["AIBF_SHBF"], "env"
    elif cfg.get("shbf"):
        value, via = cfg["shbf"], "config"
    else:
        return None, None
    p = Path(value).expanduser()
    if p.is_dir():
        for rel in (("skills", "silicon-hype-bullshit-firewall", "scripts", "shbf.py"), ("scripts", "shbf.py"), ("shbf.py",)):
            if _is_file(p.joinpath(*rel)):
                return p.joinpath(*rel), via
        return None, via
    return (p, via) if _is_file(p) else (None, via)


def shbf_status(cfg=None, env=None) -> dict:
    """What `aibf doctor` shows. Nothing is run to find out: the program counts as found when its file exists."""
    env = os.environ if env is None else env
    cfg = load_config(env) if cfg is None else cfg
    script, via = shbf_script(cfg, env)
    if script is not None:
        status = "found"
    elif via is not None:
        status = "configured but not found"
    else:
        status = "not configured"
    out = {"status": status, "via": via, "optional": True, "env": "AIBF_SHBF", "config_key": "shbf in <home>/integrations.json",
           "allowed_subcommands": list(SHBF_ALLOWED)}
    if cfg.get("config_error"):
        out["config_error"] = cfg["config_error"]
    return out


def _child_env(env, state: Path) -> dict:
    child = {k: env[k] for k in SAFE_ENV_KEYS if k in env}      # no tokens, no keys: only what a program needs to start
    child.update(SHBF_HOME=str(state), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return child


def _kill_tree(proc) -> None:
    """Stop a child and everything it started: the whole tree on Windows (a venv's python.exe is a launcher whose real
    interpreter is a child of it), the process group elsewhere. Same as aibf_safety.kill_tree; this module stays
    standalone, so it carries its own copy."""
    if os.name == "nt":
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        try:
            subprocess.run([exe, "/T", "/F", "/PID", str(proc.pid)], capture_output=True, stdin=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_capped(argv, env, cwd, timeout, max_out=MAX_OUT):
    """Run one program, read at most max_out bytes of output, give up after timeout seconds.
    Returns (code, stdout bytes, stderr bytes, state) where state is OK, TIMEOUT or TOO_LARGE or FAILED."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00004000      # BELOW_NORMAL_PRIORITY_CLASS
    else:
        kw["start_new_session"] = True        # its own process group, so a timeout can stop the whole tree
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, shell=False, **kw)
    except OSError:
        return None, b"", b"", "FAILED"
    bufs = {"out": bytearray(), "err": bytearray()}
    over = threading.Event()

    def pump(stream, key, cap):
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    return
                room = cap - len(bufs[key])
                if room > 0:
                    bufs[key].extend(chunk[:room])
                if len(chunk) > room and key == "out":
                    over.set()
                    return
        except (OSError, ValueError):
            return

    threads = [threading.Thread(target=pump, args=(proc.stdout, "out", max_out), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "err", MAX_ERR), daemon=True)]
    for t in threads:
        t.start()
    state = "OK"
    try:
        deadline = timeout
        while True:
            try:
                proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                deadline -= 0.05
                if over.is_set():
                    state = "TOO_LARGE"
                    break
                if deadline <= 0:
                    state = "TIMEOUT"
                    break
    finally:
        if proc.poll() is None:
            _kill_tree(proc)                  # only our own child and what it started, only on a timeout or an oversized answer
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for t in threads:
            t.join(timeout=2)
        for s in (proc.stdout, proc.stderr):
            try:
                s.close()
            except OSError:
                pass
    if state == "OK" and over.is_set():
        state = "TOO_LARGE"
    return proc.returncode, bytes(bufs["out"]), bytes(bufs["err"]), state


def run_shbf(args, cfg=None, env=None, timeout=60, runner=None) -> dict:
    """Run one allowed SHBF subcommand and return its output as UNTRUSTED evidence, never a verdict.
    status: NOT_CONFIGURED (no process was started), NOT_ALLOWED, OK, FAILED, TIMEOUT or TOO_LARGE."""
    env = os.environ if env is None else env
    args = [str(a) for a in args]
    if not args or args[0] not in SHBF_ALLOWED:
        return {"ok": False, "status": "NOT_ALLOWED", "untrusted": True, "hint": "allowed: " + ", ".join(SHBF_ALLOWED)}
    cfg = load_config(env) if cfg is None else cfg
    script, via = shbf_script(cfg, env)
    if script is None:
        return {"ok": False, "status": "NOT_CONFIGURED", "untrusted": True,
                "hint": "SHBF is optional: set AIBF_SHBF (or 'shbf' in <home>/integrations.json) to its script, to enable it"}
    state = home_dir(env) / "shbf"
    try:
        state.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {"ok": False, "status": "FAILED", "untrusted": True, "hint": "the SHBF state folder could not be created"}
    argv = ([sys.executable, "-B", str(script)] if script.suffix.lower() == ".py" else [str(script)]) + args
    code, out, err, st = (runner or _run_capped)(argv, _child_env(env, state), str(state), timeout)
    if st != "OK":
        return {"ok": False, "status": st, "untrusted": True, "hint": {"TIMEOUT": f"SHBF took longer than {timeout}s",
                "TOO_LARGE": f"SHBF printed more than {MAX_OUT} bytes", "FAILED": "SHBF could not be started"}.get(st, st)}
    text = out.decode("utf-8", errors="replace")
    return {"ok": code == 0, "status": "OK" if code == 0 else "FAILED", "exit": code, "via": via, "stdout": text,
            "stderr": err.decode("utf-8", errors="replace")[:MAX_ERR], "untrusted": True}


_BLOCKED_STATES = {"BLOCKED_BY_SITE", "UNREACHABLE", "SKIPPED", "BLOCKED", "BLOCK"}
_LABELS = {"REAL", "OVERSOLD", "BULLSHIT", "UNVERIFIABLE", "UNREACHABLE", None}


def parse_shbf_answer(text: str) -> dict:
    """Validate what SHBF printed. {"state": "CHECKED", "level", "label", "family_status", "version"} when the answer is
    a bf.verdict/1 block of firewall "shbf" with an integer level 0..999; else {"state": "UNCHECKED", "reason": ...}.
    Only those fields ever leave this function: no text of the answer is kept."""
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return {"state": "UNCHECKED", "reason": "INVALID: not JSON"}
    if not isinstance(obj, dict):
        return {"state": "UNCHECKED", "reason": "INVALID: not a JSON object"}
    blk = obj if obj.get("schema") == "bf.verdict/1" else obj.get("family")
    if not isinstance(blk, dict) or blk.get("schema") != "bf.verdict/1" or blk.get("firewall") != "shbf":
        return {"state": "UNCHECKED", "reason": "INVALID: no bf.verdict/1 block of firewall shbf"}
    status = blk.get("status")
    if status in _BLOCKED_STATES or str(blk.get("label") or "").upper() in _BLOCKED_STATES:
        return {"state": "UNCHECKED", "reason": "BLOCKED: SHBF could not check the claim"}
    if status not in ("OK", "PARTIAL"):
        return {"state": "UNCHECKED", "reason": "INVALID: status is not OK or PARTIAL"}
    level, mx = blk.get("level"), blk.get("max", 999)
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 999 or mx != 999:
        return {"state": "UNCHECKED", "reason": "INVALID: level is not an integer 0..999"}
    label = blk.get("label")
    if label not in _LABELS:
        return {"state": "UNCHECKED", "reason": "INVALID: label is not a known verdict"}
    version = blk.get("version")
    if not (isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z.+-]{1,20}", version)):
        version = None
    return {"state": "CHECKED", "level": level, "label": label, "family_status": status, "version": version}


def _claim_text(span: str) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", span or "")
    s = re.sub(r"\s+", " ", s).strip().lstrip("-" + chr(0x2013) + chr(0x2014) + chr(0x2022) + "*#> ").strip()
    return s[:300]


def call_shbf(claims, cfg=None, env=None, timeout=60, max_calls=MAX_SHBF_CALLS, runner=None) -> dict:
    """Ask SHBF about each brag (at most max_calls): `shbf claim --text "<claim>" --json`. Returns
    {"status", "called", "results": [{"span", "state": CHECKED|UNCHECKED, "level", "label", "reason"}]}.
    status is NOT_CONFIGURED (zero processes, zero network) or CONFIGURED. Anything that is not a valid answer is
    UNCHECKED, and UNCHECKED never counts as clean."""
    env = os.environ if env is None else env
    cfg = load_config(env) if cfg is None else cfg
    claims = list(claims or [])
    script, _via = shbf_script(cfg, env)
    if script is None:
        return {"status": "NOT_CONFIGURED", "called": 0,
                "results": [{"span": c.get("span"), "state": "UNCHECKED", "reason": "NOT_CONFIGURED"} for c in claims]}
    results, called = [], 0
    memo: dict[str, dict] = {}      # brags of one sentence share their text: ask once
    for c in claims:
        span = c.get("span") or ""
        if c.get("wording") == "unfalsifiable" or called >= max_calls or not _claim_text(span):
            reason = "UNFALSIFIABLE: no benchmark or number to check" if c.get("wording") == "unfalsifiable" else (
                "NOT_ASKED: call limit" if called >= max_calls else "NOT_ASKED: empty claim")
            results.append({"span": span, "state": "UNCHECKED", "reason": reason})
            continue
        text = _claim_text(span)
        if text in memo:
            results.append({"span": span, **memo[text]})
            continue
        called += 1
        r = run_shbf(["claim", "--text", text, "--json"], cfg, env, timeout, runner)
        ans = ({"state": "UNCHECKED", "reason": r["status"]} if r["status"] != "OK"
               else parse_shbf_answer(r.get("stdout") or ""))
        memo[text] = ans
        results.append({"span": span, **ans})
    return {"status": "CONFIGURED", "called": called, "results": results}


def benchmark_block(text: str, mode: str = "auto", cfg=None, env=None, timeout=60, runner=None, offline: bool = False) -> dict | None:
    """The benchmark part of claim_checks for one post, or None when --claims is off or nothing was found.
    With mode auto the brags are always extracted; SHBF is asked only when it is configured, and never in offline mode
    (SHBF is a separate program that may use the network)."""
    if mode == "off":
        return None
    claims = extract_benchmark_claims(text)
    if not claims:
        return None
    if offline:
        asked = {"status": "OFFLINE", "called": 0,
                 "results": [{"span": c.get("span"), "state": "UNCHECKED", "reason": "OFFLINE"} for c in claims]}
    else:
        asked = call_shbf(claims, cfg=cfg, env=env, timeout=timeout, runner=runner)
    rows = []
    for c, r in zip(claims, asked["results"]):
        row = dict(c)
        if r["state"] == "CHECKED":
            row.update(status="CHECKED", shbf_level=r["level"], shbf_label=r["label"])
        else:
            row.update(status="UNCHECKED", reason=r.get("reason"), would_settle=settle_hint(c))
        rows.append(row)
    return {"claims": rows, "shbf": {"status": asked["status"], "called": asked["called"]}}


def bench_inputs(block: dict | None) -> tuple[int, list[int]]:
    """(number of unchecked brags, levels of the brags SHBF settled) for aibf_score.bench_points."""
    rows = (block or {}).get("claims") or []
    return (sum(1 for r in rows if r.get("status") != "CHECKED"),
            [r["shbf_level"] for r in rows if r.get("status") == "CHECKED" and isinstance(r.get("shbf_level"), int)])
