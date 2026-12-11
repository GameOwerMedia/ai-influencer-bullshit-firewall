"""Is the thing behind a post a thin wrapper around somebody else's AI, and does its marketing say otherwise?

A wrapper around a provider API is a legal and common shape of product; AIBF only reports it. What counts is
WRAPPER_CLAIM_MISMATCH: marketing that claims its own AI ("proprietary AI", "our own model") over code that is a
thin wrapper. The rules are the family pack aibf_rules/wrapper-signals.json, a byte-for-byte copy of the shared
pack wrapper-signals.v1.json (version and sha256 in docs/shared-rules.md); this module reads the regular expressions
and weights from it and implements the rules written in prose.

classify(files, sizes=None) takes {path: text} (the manifests, the source, the front-end bundles, the docs and the
landing-page copy of one repository, already read as TEXT; sizes is the optional {path: bytes} of its weight files) and returns
  {"class": OWN_MODEL | THIN_WRAPPER | WRAPPER_PLUS | UNKNOWN, "wrapper_score": 0..1, "signals": [...],
   "counter_signals": [...], "claim_hits": [...], "mismatch": bool, "confidence": 0..1, "missing": [...]}
A weights path alone is never evidence of an own model: an empty file, or one under 1 MiB when its size is known, is a
placeholder, and a real weights file counts only together with code that loads a model or trains one.
Order of decision: too little to judge (UNKNOWN), then OWN_MODEL (own weights or training code), then WRAPPER_PLUS (a
provider API plus a real product around it), then THIN_WRAPPER (score 0.60 or more), else UNKNOWN. "confidence" is the
confidence of the mismatch finding (0.80 for a thin wrapper, 0.50 for wrapper-plus), 0.0 when there is no mismatch.

Read-only: nothing is imported or executed from the files. A string that looks like a provider key is reported by file
only, never as a value. Every piece of evidence is a path and a line number, never a copy of the text.
Pure functions apart from read_tree, which reads a folder as text and never follows a link or a junction.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

HERE = Path(__file__).resolve().parent
RULES_FILE = HERE / "aibf_rules" / "wrapper-signals.json"

MAX_FILES = 1500
MAX_FILE_BYTES = 300_000
MAX_TOTAL_BYTES = 12_000_000
MAX_EVIDENCE = 5
MIN_WEIGHT_BYTES = 1 << 20      # a weights file under 1 MiB (when its size is known) is a placeholder
THIN_AT = 0.60
UNKNOWN_BELOW = 0.30
MISMATCH_CONFIDENCE = {"THIN_WRAPPER": 0.80, "WRAPPER_PLUS": 0.50}

_MANIFEST_RX = re.compile(r"(?:^|/)(?:package\.json|pyproject\.toml|go\.mod|Cargo\.toml|requirements[\w.-]*\.txt)$", re.I)
CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".rb", ".java", ".kt", ".php", ".cs", ".swift",
            ".vue", ".svelte"}
UI_EXT = {".html", ".htm", ".vue", ".svelte", ".jsx", ".tsx", ".ejs", ".hbs", ".liquid"}
DOC_EXT = {".md", ".rst", ".txt", ".adoc", ".html", ".htm"}
WEIGHT_EXT = {".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".onnx", ".h5", ".tflite", ".mlmodel"}
DATA_EXT = {".csv", ".tsv", ".jsonl", ".ndjson", ".parquet", ".sqlite", ".db"}
READ_EXT = CODE_EXT | UI_EXT | DOC_EXT | {".json", ".toml", ".yaml", ".yml", ".cfg", ".ini", ".ipynb", ".sh", ".example", ".sample", ".env"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache"}
_ENV_EXAMPLE_RX = re.compile(r"(?:^|/)\.env[\w.-]*$", re.I)
_EVAL_PATH_RX = re.compile(r"(?:^|[/_.-])(?:evals?|evaluation|benchmarks?)(?:[/_.-]|$)", re.I)
_TRAIN_PATH_RX = re.compile(r"(?:^|/)(?:train|trainer|training|finetune|fine_tune|fine-tune|sft|lora)[\w.-]*\.(?:py|ipynb|sh|js|ts|ya?ml)$", re.I)
_TRAIN_CODE_RX = re.compile(r"loss\.backward\(|optimizer\.step\(|\bSFTTrainer\b|\btrainer\.train\(|\btraining loop\b|\bfine[- ]?tun(?:e|ing) script\b", re.I)
_LOAD_CODE_RX = re.compile(r"\bfrom_pretrained\(|\btorch\.load\(|\bload_state_dict\(|\bAutoModel\w*|\bInferenceSession\(|\bload_model\(|"
                           r"\bllama_cpp\b|\bLlama\(|\bsafetensors\b|\bjoblib\.load\(|\bsaved_model\.load\(|\bgguf\b", re.I)
_EVAL_CODE_RX = re.compile(r"\b(?:lm[-_]eval|promptfoo|ragas|deepeval|openai[- ]evals)\b", re.I)
_INGEST_PATH_RX = re.compile(r"(?:^|/)(?:ingest\w*|indexer|index_docs)(?:\.\w+|/)", re.I)
_INGEST_TEXT_RX = re.compile(r"\bingest(?:ion)?\b", re.I)
_CHUNK_RX = re.compile(r"\bchunk(?:ing|er|s)?\b", re.I)
_VECTOR_RX = re.compile(r"\b(?:chroma(?:db)?|pinecone|weaviate|qdrant|faiss|pgvector|milvus|lancedb)\b|vector[ _-]?(?:store|db|database)", re.I)
_DATA_DOC_RX = re.compile(r"\b(?:proprietary|curated|licensed|private)\s+(?:dataset|data set|corpus|knowledge base)\b", re.I)
_PROMPT_NEAR_RX = re.compile(r"system|you are|prompt|instruction", re.I)
_STRING_RX = re.compile(r"[\"'`][^\"'`\n]{400,}[\"'`]")
_COMMENT_RX = re.compile(r"^\s*(?:#|//|/\*|\*|--|import\b|from\b\S+\simport\b|using\b|package\b|[{}()\[\];,]*\s*$)")
# A key-shaped string inside a PATH is cut out before the path is used anywhere, because paths are printed as evidence.
_KEY_IN_PATH = re.compile(r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|(?:ghp|gho|ghs|ghu|ghr|hf)_[A-Za-z0-9]{30,}"
                          r"|xox[abprs]-[A-Za-z0-9-]{10,})")


def load_rules(path: Path | None = None) -> dict | None:
    """The shared pack, or None when the file is missing or is not the pack."""
    try:
        raw = json.loads(Path(path or RULES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("name") != "wrapper-signals" or not isinstance(raw.get("signals"), list):
        return None
    return raw


def _ext(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def _is_manifest(path: str) -> bool:
    return bool(_MANIFEST_RX.search(path))


def _is_code(path: str) -> bool:
    return _ext(path) in CODE_EXT and not _is_manifest(path)


def _is_doc(path: str) -> bool:
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    if _is_manifest(path):
        return False
    return (_ext(low) in DOC_EXT or base.startswith("readme") or low.startswith("docs/") or "/docs/" in low
            or bool(_ENV_EXAMPLE_RX.search(low)))


def _is_ui(path: str) -> bool:
    return _ext(path) in UI_EXT


def _is_sample(path: str) -> bool:
    low = path.lower()
    return bool(re.search(r"(?:^|/)(?:examples?|samples?|fixtures?|demo)/", low)) and _ext(low) in {".json", ".txt", ".md", ".html"}


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _norm(files) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in list((files or {}).items())[:MAX_FILES]:
        key = _norm_key(k)
        if key:
            out[key] = v[:MAX_FILE_BYTES * 2] if isinstance(v, str) else ""
    return out


def _scan(rx: re.Pattern, files: dict[str, str], pick) -> list[str]:
    """path:line of the first matches of rx in the files pick() selects (at most MAX_EVIDENCE)."""
    ev: list[str] = []
    for path in sorted(files):
        if not pick(path) or not files[path]:
            continue
        m = rx.search(files[path])
        if m:
            ev.append(f"{path}:{_line(files[path], m.start())}")
            if len(ev) >= MAX_EVIDENCE:
                break
    return ev


def _scan_files_only(rx: re.Pattern, files: dict[str, str], pick) -> list[str]:
    """Paths only: a match is reported by file, never with its line or its text."""
    out = []
    for path in sorted(files):
        if pick(path) and files[path] and rx.search(files[path]):
            out.append(path)
            if len(out) >= MAX_EVIDENCE:
                break
    return out


def _long_prompt_files(files: dict[str, str]) -> tuple[list[str], int]:
    """(files with a system-prompt-like string of 400 or more characters, count of other code lines)."""
    hits: list[str] = []
    other = 0
    for path in sorted(files):
        if not _is_code(path) or _is_ui(path) or not files[path]:
            continue
        text = files[path]
        spans: list[tuple[int, int]] = []
        for m in _STRING_RX.finditer(text):
            spans.append((m.start(), m.end()))
        for q in ('"""', "'''", "`"):
            i = 0
            while True:
                a = text.find(q, i)
                if a < 0:
                    break
                b = text.find(q, a + len(q))
                if b < 0:
                    break
                if b - a >= 400:
                    spans.append((a, b + len(q)))
                i = b + len(q)
        keep = [(a, b) for a, b in spans if _PROMPT_NEAR_RX.search(text[max(0, a - 300):a + 300])]
        lines_in = sum(text.count("\n", a, b) + 1 for a, b in keep)
        if keep:
            hits.append(path)
        code_lines = sum(1 for ln in text.split("\n") if ln.strip() and not _COMMENT_RX.match(ln))
        other += max(0, code_lines - lines_in)
    return hits, other


def _norm_key(k) -> str:
    """A path as it is used and printed: forward slashes, no leading ./ or /, and no key-shaped string."""
    key = str(k).replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    return _KEY_IN_PATH.sub("[key-redacted]", key.lstrip("/"))


def _is_real_weight(path: str, text: str, sizes: dict[str, int]) -> bool:
    """False for a placeholder: a weights file with no bytes or, when its size is known, under MIN_WEIGHT_BYTES. A weights
    file whose size is unknown counts when its text is not empty (the folder reader passes sizes, because it lists weights
    without their text). A model card counts when it has text."""
    if _ext(path) not in WEIGHT_EXT:
        return bool(text.strip())
    if path in sizes:
        return sizes[path] >= MIN_WEIGHT_BYTES
    return bool(text)


def classify(files: dict, sizes: dict | None = None) -> dict:
    """See the module docstring. files: {path: text}. sizes: optional {path: bytes} of the weight files, whose text is not
    read; without it a weights file with no text is a placeholder."""
    rules = load_rules()
    f = _norm(files)
    out = {"class": "UNKNOWN", "wrapper_score": 0.0, "signals": [], "counter_signals": [], "claim_hits": [],
           "mismatch": False, "confidence": 0.0, "missing": []}
    if rules is None:
        out["missing"].append("the rule pack aibf_rules/wrapper-signals.json is missing")
        return out
    material = [p for p in f if (_is_manifest(p) or _is_code(p)) and f[p].strip()]
    if not material:
        out["missing"].append("no manifest or source file was given, only docs or nothing")
        return out

    sig_by_id = {s["id"]: s for s in rules["signals"] if isinstance(s, dict) and "id" in s}
    ctr_by_id = {c["id"]: c for c in rules.get("counter_signals", []) if isinstance(c, dict) and "id" in c}

    def rx_of(spec: dict) -> re.Pattern:
        return re.compile(spec["regex"], re.I if "i" in (spec.get("flags") or "") else 0)

    def is_source(p): return _is_code(p) or _ext(p) in {".js", ".mjs", ".cjs"}
    def is_doc_like(p): return _is_doc(p) or _is_ui(p)

    fired: dict[str, list[str]] = {}
    sig = sig_by_id
    if "W_SDK_DEP" in sig:
        ev = _scan(rx_of(sig["W_SDK_DEP"]), f, _is_manifest)
        if ev:
            fired["W_SDK_DEP"] = ev
    if "W_API_HOST" in sig:
        ev = _scan(rx_of(sig["W_API_HOST"]), f, lambda p: is_source(p) or is_doc_like(p) or _ext(p) in {".json", ".yaml", ".yml"})
        if ev:
            fired["W_API_HOST"] = ev
    if "W_MODEL_NAME" in sig:
        ev = _scan(rx_of(sig["W_MODEL_NAME"]), f, lambda p: is_source(p) or _is_ui(p))
        if ev:
            fired["W_MODEL_NAME"] = ev
    if "W_ENV_KEY_ONLY" in sig:
        ev = _scan(rx_of(sig["W_ENV_KEY_ONLY"]), f, is_doc_like)
        if ev:
            fired["W_ENV_KEY_ONLY"] = ev
    if "W_CHATBOT_LEAK_STRINGS" in sig:
        ev = _scan(rx_of(sig["W_CHATBOT_LEAK_STRINGS"]), f, lambda p: is_doc_like(p) or _is_sample(p))
        if ev:
            fired["W_CHATBOT_LEAK_STRINGS"] = ev
    if "W_KEY_SHAPED_STRING" in sig:
        paths = _scan_files_only(rx_of(sig["W_KEY_SHAPED_STRING"]), f, lambda p: _ext(p) in READ_EXT or _is_manifest(p))
        if paths:
            fired["W_KEY_SHAPED_STRING"] = paths
    long_files, other_lines = _long_prompt_files(f)
    if "W_PROMPT_IS_PRODUCT" in sig and long_files and other_lines < 300:
        fired["W_PROMPT_IS_PRODUCT"] = long_files[:MAX_EVIDENCE]

    # counters
    counters: dict[str, list[str]] = {}
    # A weights-looking path is evidence of an own model only when the file is real (not empty, not under MIN_WEIGHT_BYTES
    # when its size is known) AND code that loads a model or trains one sits beside it. A bare path is a placeholder.
    sizes = {_norm_key(k): v for k, v in (sizes or {}).items() if isinstance(v, int)}
    train = sorted(p for p in f if _TRAIN_PATH_RX.search(p) or (_is_code(p) and _TRAIN_CODE_RX.search(f[p] or "")))
    loads = [p for p in f if _is_code(p) and _LOAD_CODE_RX.search(f[p] or "")]
    weight_paths = sorted(p for p in f if _ext(p) in WEIGHT_EXT or re.search(r"(?:^|/)model[_-]?card", p, re.I))
    real_weights = [p for p in weight_paths if _is_real_weight(p, f[p], sizes)]
    weights = real_weights if (train or loads) else []
    weight_notes = []
    if weight_paths and not real_weights:
        weight_notes.append(f"a weights path was listed, but it is empty or under {MIN_WEIGHT_BYTES} bytes: ignored as a placeholder")
    elif real_weights and not weights:
        weight_notes.append("a weights file was listed, but no code that loads a model or trains one: not taken as an own model")
    if weights:
        counters["C_OWN_WEIGHTS"] = weights[:MAX_EVIDENCE]
    if train:
        counters["C_TRAINING_CODE"] = train[:MAX_EVIDENCE]
    evals = sorted(p for p in f if _EVAL_PATH_RX.search(p) or (_is_code(p) and _EVAL_CODE_RX.search(f[p] or "")))
    if evals:
        counters["C_EVAL_HARNESS"] = evals[:MAX_EVIDENCE]
    data_paths = sorted(p for p in f if re.search(r"(?:^|/)(?:data|datasets?)/", p, re.I) and _ext(p) in DATA_EXT)
    data_docs = _scan_files_only(_DATA_DOC_RX, f, _is_doc)
    if data_paths or data_docs:
        counters["C_PROPRIETARY_DATA"] = (data_paths + data_docs)[:MAX_EVIDENCE]
    ingest = [p for p in f if _INGEST_PATH_RX.search(p) or (_is_code(p) and _INGEST_TEXT_RX.search(f[p] or ""))]
    chunk = [p for p in f if (_is_code(p) or _is_doc(p)) and _CHUNK_RX.search(f[p] or "")]
    vector = [p for p in f if (_is_manifest(p) or _is_code(p)) and _VECTOR_RX.search(f[p] or "")]
    if ingest and chunk and vector and evals:
        counters["C_RETRIEVAL_PIPELINE"] = sorted({*ingest[:2], *chunk[:1], *vector[:1], *evals[:1]})[:MAX_EVIDENCE]

    own_model_present = bool(weights or train)
    if "W_NO_OWN_MODEL" in sig and not (weights or train or evals or data_paths):
        fired["W_NO_OWN_MODEL"] = ["(absence: no training code, weights, dataset files or eval harness among the files given)"]

    signals = [{"id": i, "weight": sig[i].get("weight", 0), "evidence": ev} for i, ev in fired.items()]
    counter_signals = [{"id": i, "effect": ctr_by_id[i].get("effect", 0), "evidence": ev} for i, ev in counters.items() if i in ctr_by_id]
    score = sum(s["weight"] for s in signals) + sum(c["effect"] for c in counter_signals)
    score = round(max(0.0, min(1.0, score)), 2)

    # claims of own technology, in the docs and the landing-page copy
    claim = rules.get("claim_lexicon") or {}
    hits = []
    if claim.get("regex"):
        crx = re.compile(claim["regex"], re.I if "i" in (claim.get("flags") or "") else 0)
        for path in sorted(f):
            if not is_doc_like(path) or not f[path]:
                continue
            for m in crx.finditer(f[path]):
                hits.append({"path": path, "line": _line(f[path], m.start()), "phrase": m.group(0).lower()[:60]})
                if len(hits) >= MAX_EVIDENCE * 2:
                    break

    provider_api = "W_SDK_DEP" in fired or "W_API_HOST" in fired
    plus = any(ctr_by_id[c["id"]].get("class_effect") == "WRAPPER_PLUS" for c in counter_signals)
    missing = []
    if own_model_present:
        cls = "OWN_MODEL"
    elif provider_api and plus:
        cls = "WRAPPER_PLUS"
    elif score >= THIN_AT:
        cls = "THIN_WRAPPER"
    else:
        cls = "UNKNOWN"
        if score < UNKNOWN_BELOW:
            missing.append(f"wrapper_score {score} is below {UNKNOWN_BELOW}: nothing here says the code wraps a provider API")
        else:
            missing.append(f"wrapper_score {score} is between {UNKNOWN_BELOW} and {THIN_AT}: not enough to call it a wrapper")
    missing.extend(weight_notes)
    if not any(is_doc_like(p) and f[p].strip() for p in f):
        missing.append("no README, docs or landing-page copy was given, so a claim of own AI could not be checked")
    if not any(_ext(p) in {".js", ".mjs"} and ("dist/" in p or ".min." in p or "bundle" in p) for p in f):
        missing.append("no front-end bundle was given")
    mismatch = bool(hits) and cls in MISMATCH_CONFIDENCE
    out.update({"class": cls, "wrapper_score": score, "signals": signals, "counter_signals": counter_signals, "claim_hits": hits,
                "mismatch": mismatch, "confidence": MISMATCH_CONFIDENCE.get(cls, 0.0) if mismatch else 0.0, "missing": missing})
    if mismatch:
        out["finding"] = "WRAPPER_CLAIM_MISMATCH"
    return out


# ------------------------------------------------------------------------------------------------ reading a folder

def _is_link(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        st = p.lstat()
        return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return True


def read_tree(root, sizes: dict | None = None) -> tuple[dict[str, str], list[str]]:
    """({relative path: text}, notes). Reads text files of a folder, never a link or a junction, never a file over
    300000 bytes in full (the first 300000 are read), at most 1500 files and 12 MB. Weight and data files are listed by
    path with no text; when a dict is passed as sizes, the byte size of each weight file is stored in it, for classify.
    Nothing is executed or imported."""
    root = Path(root)
    files: dict[str, str] = {}
    notes: list[str] = []
    links = skipped = total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            if _is_link(dp / d):
                links += 1
            else:
                keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            p = dp / name
            if _is_link(p):
                links += 1
                continue
            rel = p.relative_to(root).as_posix()
            ext = _ext(name)
            if len(files) >= MAX_FILES or total >= MAX_TOTAL_BYTES:
                skipped += 1
                continue
            if ext in WEIGHT_EXT or ext in DATA_EXT:
                files[rel] = ""
                if sizes is not None and ext in WEIGHT_EXT:
                    try:
                        sizes[rel] = p.stat().st_size
                    except OSError:
                        pass
                continue
            if ext not in READ_EXT and not _is_manifest(rel) and not _ENV_EXAMPLE_RX.search(rel) and not name.lower().startswith("readme"):
                continue
            try:
                with open(p, "rb") as fh:
                    raw = fh.read(MAX_FILE_BYTES)
            except OSError:
                skipped += 1
                continue
            total += len(raw)
            files[rel] = raw.decode("utf-8", errors="replace")
    if links:
        notes.append(f"{links} symlink or junction entries were not followed")
    if skipped:
        notes.append(f"{skipped} files were not read (file or size cap, or unreadable)")
    return files, notes


def render(result: dict, notes: list[str] | None = None) -> list[str]:
    """Markdown lines for a classify() result."""
    L = [f"Wrapper check: **{result['class']}** (wrapper score {result['wrapper_score']})"]
    if result.get("mismatch"):
        L.append(f"- WRAPPER_CLAIM_MISMATCH (confidence {result['confidence']}): the marketing claims its own AI, the code is "
                 f"{'a thin wrapper' if result['class'] == 'THIN_WRAPPER' else 'a wrapper with a real product around it'}. "
                 "Claim at: " + "; ".join(dict.fromkeys(f"{h['path']}:{h['line']}" for h in result["claim_hits"]))[:200])
    elif result["class"] in ("THIN_WRAPPER", "WRAPPER_PLUS"):
        L.append("- A wrapper around a provider API is a legal shape of product; it is reported, not penalised, and no claim of own AI was found.")
    for s in result["signals"]:
        L.append(f"- signal {s['id']} (+{s['weight']}): " + ("; ".join(s["evidence"]) if s["evidence"] else "-"))
    for c in result["counter_signals"]:
        L.append(f"- counter-signal {c['id']} ({c['effect']}): " + "; ".join(c["evidence"]))
    for m in result["missing"]:
        L.append(f"- not checked: {m}")
    for n in notes or []:
        L.append(f"- note: {n}")
    return L
