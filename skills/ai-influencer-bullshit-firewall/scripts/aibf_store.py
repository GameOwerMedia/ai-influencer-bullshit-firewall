"""aibf_store - the run folder of one research run, plus the text normalisation both engines share.

A run is one folder on disk. Nothing in it is ever executed. Layout:

  run.json          question, language, window, budgets, counters, round log, stop reason
  plan.json         sub-questions written by the host agent
  queries.json      every query that was run (normalised form kept for de-duplication)
  results/q<N>.json the result list of query q<N>
  sources/S<N>/     raw.bin (bytes as fetched), text.txt (extracted text), meta.json
  evidence.json     evidence items e1..en: claim, source id, exact span, offsets, hashes
  clusters.json     independence clusters (one cluster = one independent source)
  fetchlog.json     fetches that were refused or failed, with the reason

Rules enforced here: every write is atomic (temp file in the same folder, fsync, rename); every file name
is built from a validated id (S1, e7, q3) and checked to stay inside the run folder and to cross no
symlink or junction; every file and field has a size cap. Standard library only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

SCHEMA = 1
MAX_RAW_BYTES = 3_000_000
MAX_TEXT_CHARS = 2_000_000
MAX_SPAN_CHARS = 2000
MAX_CLAIM_CHARS = 1000
MAX_JSON_BYTES = 12_000_000
MAX_SOURCES = 200
MAX_EVIDENCE = 3000
MAX_QUERIES = 500
MAX_LOG = 1000

ID_SOURCE = re.compile(r"^S[1-9][0-9]{0,3}$")
ID_EVIDENCE = re.compile(r"^e[1-9][0-9]{0,4}$")
ID_QUERY = re.compile(r"^q[1-9][0-9]{0,3}$")
ID_SUBQ = re.compile(r"^Q[1-9][0-9]{0,2}$")
ID_CLUSTER = re.compile(r"^K[1-9][0-9]{0,3}$")

DEFAULT_BUDGETS = {"rounds": 3, "queries": 12, "fetches": 30, "wall_seconds": 900, "usd": 0}
# Generous ceilings: a caller may raise a budget but not past these.
BUDGET_CEILING = {"rounds": 10, "queries": 100, "fetches": 150, "wall_seconds": 7200, "usd": 0}


class StoreError(Exception):
    """A run folder problem: bad id, path escape, size cap, corrupt file, missing item."""


def setup_stdio() -> None:
    """JSON output keeps non-ASCII text as it is; a Windows console code page must not turn that into a crash."""
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- text normalisation
#
# One function decides what "the same text" means. The verbatim check of an evidence span, the gate and
# the near-duplicate shingles all use it, so they cannot drift apart.

_QUOTE_MAP = {ord(c): "'" for c in "‘’‚‛′´`ʼ"}
_QUOTE_MAP.update({ord(c): '"' for c in "“”„‟«»″〝〞"})
_QUOTE_MAP.update({ord(c): "-" for c in "‐‑‒–—―−﹘﹣－"})
_ZERO_WIDTH = {0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x00AD, 0x200E, 0x200F}


def _invisible(ch: str) -> bool:
    """A character that draws nothing and only splits a word: the listed zero-width ones and every other format
    character (Unicode category Cf: invisible operators, bidi controls, isolates), the combining grapheme joiner (U+034F) and
    every control character (Cc) that is not white space: NUL and the rest. Tab, line breaks and the other white-space
    controls stay what they are. Without this a name such as "Mo<U+2062>reau" splits into two tokens and the second one is lost,
    and "10<NUL>857" reads as two numbers."""
    if ord(ch) in _ZERO_WIDTH or ord(ch) == 0x034F:
        return True
    cat = unicodedata.category(ch)
    return cat == "Cf" or (cat == "Cc" and not ch.isspace())


def _own_number(ch: str) -> bool:
    """A number character that NFKC would turn into another digit or into letters (superscripts, subscripts, circled digits, vulgar
    fractions, Roman numeral signs): it is read as written. Digits of a writing system (Arabic-Indic and the like) have no NFKC
    form and stay as they are anyway; the full-width digits are the compatibility form of the plain ones and are folded."""
    return unicodedata.category(ch) in ("No", "Nl")


def normalize_with_map(text: str, dehyphenate: bool = True, keep_newlines: bool = False,
                       fold_numbers: bool = False) -> tuple[str, list[int], list[int]]:
    """(normalised, starts, ends). starts[i] and ends[i] give the half-open range of the ORIGINAL text that
    produced normalised character i, so a match can be mapped back to the stored text.

    Unicode NFKC (per character cluster), whitespace runs become one space, curly quotes and every dash
    become plain ' " -, zero-width and soft-hyphen characters vanish. Characters that are numbers of their own
    (superscripts, subscripts, circled digits, vulgar fractions, Roman numeral signs) are kept as they
    are: NFKC would turn the superscript two of "1²" into a plain 2 and make "12" look like the stored text. With dehyphenate, a hyphen
    at the end of a line followed by a lowercase letter is a line-break hyphenation and is removed with the break.
    With keep_newlines a whitespace run that holds a line break becomes one newline instead of a space, so a
    pattern that stops at the end of a line still does. With fold_numbers those number characters are folded like everything else
    (a Roman numeral sign becomes its letters): the injection scan reads that view, so "ⅬⅬⅯ" still reads as LLM there."""
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        cp = ord(ch)
        if _invisible(ch):
            i += 1
            continue
        if ch.isspace():
            j = i
            has_newline = False
            while j < n and (text[j].isspace() or _invisible(text[j])):
                if text[j] in "\n\r":
                    has_newline = True
                j += 1
            broken = (has_newline and out and out[-1] == "-" and len(out) > 1 and out[-2].isalpha()
                      and j < n and text[j].islower())
            if broken and dehyphenate:
                out.pop()
                starts.pop()
                ends.pop()
            elif broken:
                pass                      # keep the hyphen, drop the line break: "infra-structure"
            elif out and out[-1] not in " \n" and j < n:
                out.append("\n" if keep_newlines and has_newline else " ")
                starts.append(i)
                ends.append(j)
            i = j
            continue
        j = i + 1
        while j < n and unicodedata.category(text[j]) in ("Mn", "Me") and not _invisible(text[j]):
            j += 1
        chunk = text[i:j]
        if len(chunk) == 1 and cp in _QUOTE_MAP:
            piece = _QUOTE_MAP[cp]
        elif _own_number(ch) and not fold_numbers:
            piece = chunk
        else:
            piece = unicodedata.normalize("NFKC", chunk).translate(_QUOTE_MAP)
        for p in piece:
            out.append(p)
            starts.append(i)
            ends.append(j)
        i = j
    if out and out[-1] in " \n":
        out.pop()
        starts.pop()
        ends.pop()
    return "".join(out), starts, ends


def normalize(text: str, dehyphenate: bool = True) -> str:
    return normalize_with_map(text, dehyphenate)[0]


def fold(text: str) -> str:
    """Case and accent folding for name and word comparison (Polish l-stroke included)."""
    t = "".join(c if unicodedata.category(c) == "No" else unicodedata.normalize("NFKC", c) for c in text)
    t = t.casefold().replace("ł", "l")
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn" and not _invisible(c))


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


_DASHES_THAT_SPLIT = "–—"     # en dash and em dash separate words; every other character that reads as a hyphen does not


def _joiner(ch: str) -> bool:
    """True when an original character reads as an apostrophe or a hyphen once normalised (the straight and curly forms, prime,
    acute, grave, the Unicode hyphens and minus signs, the full-width forms). Between two word characters it is part of the
    word, so a quote cannot begin or end inside the word through a look-alike character. En and em dash are not joiners."""
    if ch in _DASHES_THAT_SPLIT:
        return False
    piece = _QUOTE_MAP.get(ord(ch)) or unicodedata.normalize("NFKC", ch).translate(_QUOTE_MAP)      # the same order the text is normalised in
    return piece in ("'", "-")


def find_verbatim(text: str, span: str) -> tuple[int, int] | None:
    """Locate span inside text after normalisation. Returns the half-open range in the ORIGINAL text, or None.
    Tries the line-break-hyphenation-healed form first, then the form with those hyphens kept. A match must start and
    end on a word boundary; an apostrophe or hyphen that joins two letters does not make one (``t panic`` inside
    ``don't panic``, ``infra-`` inside ``infra-structure``)."""
    for dehy in (True, False):
        ns = normalize(span, dehy)
        if not ns:
            return None
        nt, starts, ends = normalize_with_map(text, dehy)

        def inside(i: int) -> bool:
            """nt[i] is an apostrophe or hyphen of the original text with a letter or digit on each side."""
            return 0 < i < len(nt) - 1 and _joiner(text[starts[i]]) and _is_word(nt[i - 1]) and _is_word(nt[i + 1])
        pos = 0
        while True:
            k = nt.find(ns, pos)
            if k < 0:
                break
            end = k + len(ns)
            left_ok = (not _is_word(ns[0]) or k == 0 or not _is_word(nt[k - 1])) and not (k > 0 and (inside(k - 1) or inside(k)))
            right_ok = (not _is_word(ns[-1]) or end == len(nt) or not _is_word(nt[end])) and not (inside(end) or inside(end - 1))
            if left_ok and right_ok:
                return starts[k], ends[end - 1]
            pos = k + 1
    return None


# --------------------------------------------------------------------------- independent origins


def origin_roots(cluster_of: dict, publisher_of) -> dict:
    """One origin id per source: {source id: root source id}. ``cluster_of`` maps a source id to the id of its cluster and
    ``publisher_of(sid)`` gives its publisher. Sources of one cluster are one origin and so are sources of one publisher, and
    the two ties chain: a second page of a publisher and a copy of the first page on another site are one origin, not two.
    The research report and the answer gate both count independence with this one function."""
    parent = {sid: sid for sid in cluster_of}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    first_with: dict[tuple, str] = {}
    for sid in cluster_of:
        for tie in (("cluster", cluster_of[sid]), ("publisher", publisher_of(sid) or sid)):
            if tie in first_with:
                parent[find(sid)] = find(first_with[tie])
            else:
                first_with[tie] = sid
    return {sid: find(sid) for sid in cluster_of}


# --------------------------------------------------------------------------- file helpers


def _is_reparse(p: Path) -> bool:
    """True for a symlink or a Windows junction / reparse point. Never followed."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if os.path.islink(p):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


_REPLACE_ATTEMPTS_NT = 300
_REPLACE_SLEEP_S = 0.01


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(_REPLACE_ATTEMPTS_NT):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == _REPLACE_ATTEMPTS_NT - 1:
                    raise
                time.sleep(_REPLACE_SLEEP_S)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dump(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False) + "\n").encode("utf-8")


_LOCKS_GUARD = threading.Lock()
_ROOT_LOCKS: dict[Path, list] = {}


def _acquire_file_lock(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + 30.0
        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise StoreError("timed out waiting for the run folder lock") from None
                time.sleep(0.01)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _release_file_lock(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_regular(path, cap: int, name: str) -> bytes:
    """The bytes of one regular file, at most ``cap``. The file is opened first and looked at after the open (fstat), so a pipe or a
    device that was put in its place is refused and nothing waits for it, and the read stops past the cap whatever the size says.
    The look comes before the descriptor is wrapped in a file object: a folder opens read-only on POSIX systems (Windows refuses
    the open), and wrapping it first would raise the system's own IsADirectoryError instead of this refusal."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise StoreError(f"missing file {name}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StoreError(f"{name} is not a regular file")
        if info.st_size > cap:
            raise StoreError(f"{name} is larger than the {cap} byte cap")
        fh = os.fdopen(fd, "rb")
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, OSError):
            raise StoreError(f"{name} could not be read") from None
        raise
    with fh:
        try:
            data = fh.read(cap + 1)
        except OSError:
            raise StoreError(f"{name} could not be read") from None
    if len(data) > cap:
        raise StoreError(f"{name} is larger than the {cap} byte cap")
    return data


class RunStore:
    """One run folder. All reads and writes of a run go through this class."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._root_resolved = self.root.resolve()

    @contextlib.contextmanager
    def _lock(self):
        """Reentrant exclusive lock on the run directory (threads and processes)."""
        with _LOCKS_GUARD:
            entry = _ROOT_LOCKS.get(self._root_resolved)
            if entry is None:
                entry = [threading.RLock(), 0, None]
                _ROOT_LOCKS[self._root_resolved] = entry
        rlock = entry[0]
        rlock.acquire()
        try:
            if entry[1] == 0:
                lp = self.path(".lock")
                fh = open(lp, "a+b")
                try:
                    _acquire_file_lock(fh)
                except BaseException:
                    fh.close()
                    raise
                entry[2] = fh
            entry[1] += 1
            try:
                yield
            finally:
                entry[1] -= 1
                if entry[1] == 0:
                    fh, entry[2] = entry[2], None
                    try:
                        _release_file_lock(fh)
                    finally:
                        fh.close()
        finally:
            rlock.release()

    # ---- creation and opening
    @classmethod
    def create(cls, root, question: str, language: str = "en", window: dict | None = None,
               budgets: dict | None = None, clock=time.time) -> "RunStore":
        root = Path(root)
        if not isinstance(question, str) or not question.strip():
            raise StoreError("the question must be a non-empty string")
        if len(question) > 4000:
            raise StoreError("the question is longer than 4000 characters")
        b = dict(DEFAULT_BUDGETS)
        for k, v in (budgets or {}).items():
            if k not in b:
                raise StoreError(f"unknown budget {k!r}")
            if not isinstance(v, (int, float)) or v < 0:
                raise StoreError(f"budget {k} must be a non-negative number")
            b[k] = min(v, BUDGET_CEILING[k])
        # Two creators of the same folder must not both win: the folder is made without exist_ok (an existing one has to be
        # empty), and run.json is created with O_EXCL, so exactly one of them owns the run and the other stops here
        # before it writes anything.
        root.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(root)
        except FileExistsError:
            if not root.is_dir() or any(root.iterdir()):
                raise StoreError(f"run folder {root} exists and is not empty") from None
        st = cls(root)
        meta = {"schema": SCHEMA, "question": question.strip(), "language": (language or "en")[:8],
                "window": window or {}, "budgets": b,
                "counters": {"queries": 0, "fetches": 0, "robots": 0, "rounds": 1},
                "created_at": now_iso(), "started_epoch": clock(), "round_log": [{"round": 1, "clusters_at_start": 0,
                                                                              "started_epoch": clock()}],
                "stop_reason": None, "next_ids": {"S": 1, "e": 1, "q": 1}}
        data = _dump(meta)
        try:
            fd = os.open(st.path("run.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        except FileExistsError:
            raise StoreError(f"run folder {root} exists and is not empty") from None
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                os.unlink(st.path("run.json"))
            except OSError:
                pass
            raise
        st.write_json("plan.json", {"subquestions": []})
        st.write_json("queries.json", [])
        st.write_json("evidence.json", [])
        st.write_json("clusters.json", [])
        st.write_json("fetchlog.json", [])
        return st

    @classmethod
    def open(cls, root) -> "RunStore":
        root = Path(root)
        if not (root / "run.json").is_file():
            raise StoreError(f"{root} is not a run folder (no run.json)")
        st = cls(root)
        st.meta()  # validates
        return st

    # ---- paths
    def path(self, *parts: str) -> Path:
        """Join validated parts under the run folder. Refuses anything that could leave it."""
        p = self.root
        for part in parts:
            if (not part or part in (".", "..") or "/" in part or "\\" in part or ":" in part
                    or part != part.strip() or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", part)):
                raise StoreError(f"unsafe path part {part!r}")
            p = p / part
            if _is_reparse(p):
                raise StoreError(f"refusing to follow a link or junction at {part!r}")
        try:
            resolved = p.resolve()
        except OSError as exc:
            raise StoreError(f"cannot resolve path: {exc}") from None
        if self._root_resolved != resolved and self._root_resolved not in resolved.parents:
            raise StoreError("path escapes the run folder")
        return p

    def read_json(self, *parts: str):
        name = "/".join(parts)
        data = _read_regular(self.path(*parts), MAX_JSON_BYTES, name)
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise StoreError(f"{name} is not valid JSON") from None

    def write_json(self, *parts_and_obj) -> None:
        *parts, obj = parts_and_obj
        data = _dump(obj)
        if len(data) > MAX_JSON_BYTES:
            raise StoreError(f"{'/'.join(parts)} would exceed the {MAX_JSON_BYTES} byte cap")
        atomic_write(self.path(*parts), data)

    # ---- meta and ids
    def meta(self) -> dict:
        m = self.read_json("run.json")
        if not isinstance(m, dict) or m.get("schema") != SCHEMA:
            raise StoreError("run.json has an unknown schema")
        return m

    def save_meta(self, meta: dict) -> None:
        self.write_json("run.json", meta)

    def update_meta(self, change) -> dict:
        """The way to change run.json: under the run lock the file is read again, ``change(meta)`` edits it in place, and it is
        written back only when it differs. A snapshot read earlier is never written over what another process did since
        (the ids it handed out, a stop it recorded, the counters it raised). Returns the meta as written."""
        with self._lock():
            m = self.meta()
            before = json.dumps(m, sort_keys=True)
            change(m)
            if json.dumps(m, sort_keys=True) != before:
                self.save_meta(m)
            return m

    def _next_id(self, kind: str) -> str:
        with self._lock():
            m = self.meta()
            n = m["next_ids"][kind]
            m["next_ids"][kind] = n + 1
            self.save_meta(m)
            return f"{kind}{n}"

    # ---- plan
    def plan(self) -> dict:
        return self.read_json("plan.json")

    def set_plan(self, plan: dict) -> dict:
        if not isinstance(plan, dict) or not isinstance(plan.get("subquestions"), list):
            raise StoreError("a plan is {\"subquestions\": [ ... ]}")
        subs = plan["subquestions"]
        if not 1 <= len(subs) <= 12:
            raise StoreError("a plan needs between 1 and 12 sub-questions")
        clean, seen = [], set()
        for i, s in enumerate(subs, 1):
            if not isinstance(s, dict) or not isinstance(s.get("question"), str) or not s["question"].strip():
                raise StoreError(f"sub-question {i} needs a text in 'question'")
            sid = s.get("id") or f"Q{i}"
            if not ID_SUBQ.match(str(sid)) or sid in seen:
                raise StoreError(f"bad or duplicate sub-question id {sid!r}")
            seen.add(sid)
            queries = s.get("queries", [])
            if not isinstance(queries, list) or not all(isinstance(q, str) for q in queries) or len(queries) > 6:
                raise StoreError(f"{sid}: 'queries' must be a list of at most 6 strings")
            clean.append({"id": sid, "question": s["question"].strip()[:500],
                          "queries": [q.strip()[:300] for q in queries if q.strip()],
                          "primary_type": str(s.get("primary_type", ""))[:80],
                          "needs_primary": bool(s.get("needs_primary", True))})
        out = {"subquestions": clean, "set_at": now_iso()}
        self.write_json("plan.json", out)
        return out

    # ---- queries and result lists
    def queries(self) -> list[dict]:
        return self.read_json("queries.json")

    def add_query(self, text: str, norm: str, subq: str | None, round_no: int, results: list[dict] | None = None) -> dict:
        """Record a query. With ``results`` their file is written first, so a record in queries.json never points at a
        results file that is not there."""
        with self._lock():
            qs = self.queries()
            if len(qs) >= MAX_QUERIES:
                raise StoreError("query log is full")
            qid = self._next_id("q")
            rec = {"id": qid, "text": text[:300], "norm": norm, "subq": subq, "round": round_no, "at": now_iso()}
            if results is not None:
                self.save_results(qid, results)
            qs.append(rec)
            self.write_json("queries.json", qs)
            return rec

    def save_results(self, qid: str, results: list[dict]) -> None:
        if not ID_QUERY.match(qid):
            raise StoreError(f"bad query id {qid!r}")
        self.write_json("results", f"{qid}.json", results)

    def get_results(self, qid: str) -> list[dict]:
        if not ID_QUERY.match(qid):
            raise StoreError(f"bad query id {qid!r}")
        return self.read_json("results", f"{qid}.json")

    # ---- sources
    def source_ids(self) -> list[str]:
        d = self.path("sources") if (self.root / "sources").is_dir() else None
        if d is None:
            return []
        ids = [p.name for p in d.iterdir()
               if ID_SOURCE.match(p.name) and p.is_dir() and not _is_reparse(p) and (p / "meta.json").is_file()]
        return sorted(ids, key=lambda s: int(s[1:]))

    def add_source(self, meta: dict, raw: bytes, text: str) -> str:
        if len(raw) > MAX_RAW_BYTES:
            raise StoreError("raw body is larger than the cap")
        if len(text) > MAX_TEXT_CHARS:
            raise StoreError("extracted text is larger than the cap")
        with self._lock():
            if len(self.source_ids()) >= MAX_SOURCES:
                raise StoreError(f"the run already holds {MAX_SOURCES} sources")
            sid = self._next_id("S")
            meta = dict(meta)
            meta.update({"id": sid, "sha256_raw": sha256_hex(raw), "sha256_text": sha256_hex(text), "chars": len(text),
                         "bytes": len(raw)})
            meta_bytes = _dump(meta)
            if len(meta_bytes) > MAX_JSON_BYTES:
                raise StoreError(f"sources/{sid}/meta.json would exceed the {MAX_JSON_BYTES} byte cap")
            sources_dir = self.path("sources")
            sources_dir.mkdir(parents=True, exist_ok=True)
            target = self.path("sources", sid)
            stage = Path(tempfile.mkdtemp(dir=str(sources_dir), prefix=f".tmp-{sid}-"))
            try:
                atomic_write(stage / "raw.bin", raw)
                atomic_write(stage / "text.txt", text.encode("utf-8"))
                atomic_write(stage / "meta.json", meta_bytes)
                os.replace(stage, target)
            except BaseException:
                shutil.rmtree(stage, ignore_errors=True)
                raise
            return sid

    def _check_sid(self, sid: str) -> None:
        if not isinstance(sid, str) or not ID_SOURCE.match(sid):
            raise StoreError(f"bad source id {sid!r}")

    def source_meta(self, sid: str) -> dict:
        self._check_sid(sid)
        return self.read_json("sources", sid, "meta.json")

    def save_source_meta(self, sid: str, meta: dict) -> None:
        self._check_sid(sid)
        self.write_json("sources", sid, "meta.json", meta)

    def source_text(self, sid: str, verify: bool = True) -> str:
        """The stored text. With verify (default) the sha256 must still equal the one recorded at fetch time."""
        self._check_sid(sid)
        try:
            data = _read_regular(self.path("sources", sid, "text.txt"), MAX_TEXT_CHARS * 4, f"source {sid} text")
        except StoreError as exc:
            if "is larger" in str(exc) or "regular" in str(exc):
                raise
            raise StoreError(f"source {sid} has no stored text") from None
        if verify and sha256_hex(data) != self.source_meta(sid).get("sha256_text"):
            raise StoreError(f"source {sid}: stored text no longer matches its recorded sha256")
        return data.decode("utf-8", "replace")

    # ---- evidence
    def evidence(self) -> list[dict]:
        return self.read_json("evidence.json")

    def put_evidence(self, item: dict) -> dict:
        """Low level: store an item as given (assigns the id). Callers are responsible for the checks
        (aibf_research.add_evidence does them). Only caps and types are enforced here."""
        for key, cap in (("claim", MAX_CLAIM_CHARS), ("span", MAX_SPAN_CHARS)):
            if not isinstance(item.get(key), str) or not item[key].strip() or len(item[key]) > cap:
                raise StoreError(f"evidence field {key!r} must be a non-empty string of at most {cap} characters")
        self._check_sid(item.get("source"))
        with self._lock():
            items = self.evidence()
            if len(items) >= MAX_EVIDENCE:
                raise StoreError("evidence list is full")
            item = dict(item)
            item["id"] = self._next_id("e")
            items.append(item)
            self.write_json("evidence.json", items)
            return item

    # ---- clusters and logs
    def clusters(self) -> list[dict]:
        return self.read_json("clusters.json")

    def set_clusters(self, clusters: list[dict]) -> None:
        self.write_json("clusters.json", clusters)

    def log_fetch(self, entry: dict) -> None:
        with self._lock():
            log = self.read_json("fetchlog.json")
            if len(log) < MAX_LOG:
                log.append(dict(entry, at=now_iso()))
                self.write_json("fetchlog.json", log)
