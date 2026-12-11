"""The wrapper check: the family pack, its golden vectors, the rules written in prose, and the guarantee that a
key-shaped string is reported by file and never as a value. Offline; fixtures are fictional."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from conftest import aibf_module

W = aibf_module._sibling("wrapper")
RULES = W.RULES_FILE
PACK_SHA256 = "552aed943a8714b41273ea36c0e8c34f2b2aa6bc0469a82c46c2f23368687411"
_SHARED = os.environ.get("AIBF_TEST_SHARED_PACK")          # optional: the family source file, for a byte comparison on a machine that has it
SHARED = Path(_SHARED) if _SHARED else None


def fake_key() -> str:
    return "sk-" + "A1b2" * 7            # key-shaped, assembled here so no file of the repository holds one


# ------------------------------------------------------------------ the pack

def test_the_pack_is_the_family_pack_byte_for_byte():
    assert hashlib.sha256(RULES.read_bytes()).hexdigest() == PACK_SHA256
    if SHARED is not None and SHARED.is_file():              # the shared source, when the variable names it
        assert SHARED.read_bytes() == RULES.read_bytes()


def test_the_pack_has_five_golden_vectors_and_the_documented_shape():
    pack = W.load_rules()
    assert pack["schema"] == "bf.rulepack/1" and pack["name"] == "wrapper-signals" and pack["version"] == 1
    assert len(pack["golden_vectors"]) == 5
    assert {s["id"] for s in pack["signals"]} >= {"W_SDK_DEP", "W_API_HOST", "W_MODEL_NAME", "W_KEY_SHAPED_STRING"}


@pytest.mark.parametrize("vector", json.loads(RULES.read_text(encoding="utf-8"))["golden_vectors"], ids=lambda v: v["name"])
def test_golden_vectors(vector):
    r = W.classify(vector["files"])
    assert r["class"] == vector["expect"]["class"], r
    assert r["mismatch"] is vector["expect"]["mismatch"], r


def test_the_result_has_the_documented_fields():
    r = W.classify({"package.json": '{"dependencies":{"openai":"1"}}', "src/a.js": "fetch('https://api.openai.com/v1/x')"})
    assert set(r) >= {"class", "wrapper_score", "signals", "counter_signals", "claim_hits", "mismatch", "confidence", "missing"}
    assert 0.0 <= r["wrapper_score"] <= 1.0


# ------------------------------------------------------------------ the rules in prose

THIN = {"package.json": '{"dependencies":{"openai":"^4.0.0"}}',
        "src/app.js": "fetch('https://api.openai.com/v1/chat/completions',{body:JSON.stringify({model:'gpt-4o'})})"}
PLUS = {"requirements.txt": "openai\nchromadb", "src/ingest.py": "chunk and embed", "tests/eval_set.json": "[]"}


def test_a_thin_wrapper_with_a_claim_is_a_mismatch_with_confidence_080():
    r = W.classify({**THIN, "README.md": "Built from scratch: our own model writes your mail."})
    assert (r["class"], r["mismatch"], r["confidence"]) == ("THIN_WRAPPER", True, 0.80)
    assert r["finding"] == "WRAPPER_CLAIM_MISMATCH" and r["claim_hits"][0]["path"] == "README.md"


def test_a_wrapper_plus_with_a_claim_is_a_mismatch_with_confidence_050():
    r = W.classify({**PLUS, "README.md": "A proprietary AI for your documents."})
    assert (r["class"], r["mismatch"], r["confidence"]) == ("WRAPPER_PLUS", True, 0.50)


def test_no_claim_no_mismatch_and_a_wrapper_alone_is_not_penalised():
    for files in (THIN, PLUS):
        r = W.classify({**files, "README.md": "A small tool on top of provider APIs."})
        assert r["class"] in ("THIN_WRAPPER", "WRAPPER_PLUS") and not r["mismatch"] and r["confidence"] == 0.0
        assert aibf_module._sibling("score").wrapper_points(r["class"], r["mismatch"]) == 0


def test_training_code_makes_it_own_model_even_with_the_provider_sdk():
    base = {**THIN, "README.md": "Our own model."}
    assert W.classify({**base, "train.py": "print('x')"})["class"] == "OWN_MODEL"
    assert W.classify({**base, "src/loop.py": "for b in data:\n    loss.backward()\n    optimizer.step()"})["class"] == "OWN_MODEL"


LOADS_A_MODEL = {"src/serve.py": "from transformers import AutoModelForCausalLM\nm = AutoModelForCausalLM.from_pretrained('weights')\n"}
BIG = 2 * (1 << 20)
WEIGHTS = "weights/model.safetensors"


def test_a_weights_path_alone_is_not_an_own_model_and_does_not_hide_the_mismatch():
    base = {**THIN, "README.md": "Our proprietary AI is built from scratch and uses our own model."}
    for files, sizes in (({**base, WEIGHTS: ""}, None),                                  # no bytes: a placeholder
                         ({**base, WEIGHTS: ""}, {WEIGHTS: 10}),
                         ({**base, WEIGHTS: ""}, {WEIGHTS: (1 << 20) - 1}),               # just under 1 MiB
                         ({**base, WEIGHTS: ""}, {WEIGHTS: BIG}),                         # big, but no code beside it
                         ({**base, "model_card.md": "A model card."}, None)):
        r = W.classify(files, sizes)
        assert (r["class"], r["mismatch"]) == ("THIN_WRAPPER", True), (files, sizes, r)
        assert "C_OWN_WEIGHTS" not in {c["id"] for c in r["counter_signals"]}
        assert any("weights" in m for m in r["missing"])


def test_real_weights_count_only_together_with_code_that_loads_a_model():
    base = {**THIN, "README.md": "Our own model.", **LOADS_A_MODEL}
    for files, sizes in (({**base, WEIGHTS: ""}, {WEIGHTS: BIG}),
                         ({**base, WEIGHTS: ""}, {WEIGHTS: 1 << 20}),
                         ({**base, WEIGHTS: "x" * 50}, None),                              # size unknown, there is text
                         ({**base, "model_card.md": "A card for the model we trained."}, None)):
        r = W.classify(files, sizes)
        assert r["class"] == "OWN_MODEL" and not r["mismatch"], (files, sizes, r)
        assert "C_OWN_WEIGHTS" in {c["id"] for c in r["counter_signals"]}
    # a placeholder beside loading code is still only a placeholder
    r = W.classify({**base, WEIGHTS: ""}, {WEIGHTS: 0})
    assert r["class"] == "THIN_WRAPPER" and r["mismatch"] is True
    # real weights beside training code
    r = W.classify({**THIN, "README.md": "Our own model.", "train.py": "pass", WEIGHTS: ""}, {WEIGHTS: BIG})
    assert r["class"] == "OWN_MODEL" and "C_OWN_WEIGHTS" in {c["id"] for c in r["counter_signals"]}


def test_read_tree_passes_the_size_of_a_weights_file_so_a_tiny_one_is_a_placeholder(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"openai":"^4.0.0"}}', encoding="utf-8")
    (tmp_path / "README.md").write_text("Our proprietary AI is built from scratch.", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text(THIN["src/app.js"], encoding="utf-8")
    (tmp_path / "src" / "serve.py").write_text(LOADS_A_MODEL["src/serve.py"], encoding="utf-8")
    (tmp_path / "weights").mkdir()
    weights = tmp_path / WEIGHTS
    for size, expected in ((0, "THIN_WRAPPER"), (10, "THIN_WRAPPER"), (1 << 20, "OWN_MODEL")):
        weights.write_bytes(b"\x00" * size)
        sizes: dict = {}
        files, _ = W.read_tree(tmp_path, sizes)
        assert sizes == {WEIGHTS: size}
        assert W.classify(files, sizes)["class"] == expected, size


def test_too_little_to_judge_is_unknown_and_says_what_was_missing():
    for files in ({}, {"README.md": "AI-powered."}, {"docs/a.md": "Proprietary AI everywhere."}):
        r = W.classify(files)
        assert r["class"] == "UNKNOWN" and not r["mismatch"] and r["missing"]


def test_a_source_that_calls_no_provider_is_unknown():
    r = W.classify({"app.py": "print('hello')\n", "README.md": "Our proprietary AI."})
    assert r["class"] == "UNKNOWN" and not r["mismatch"] and r["claim_hits"]        # the claim is listed, but nothing says wrapper


def test_a_long_system_prompt_with_little_other_code_is_the_product():
    prompt = "You are the best assistant. " + "Answer politely. " * 40
    r = W.classify({"package.json": "{}", "src/app.js": f'const system = "{prompt}";\nexport default system;\n'})
    assert "W_PROMPT_IS_PRODUCT" in {s["id"] for s in r["signals"]}


def test_chatbot_leak_strings_in_the_docs_are_a_signal_but_not_in_the_code_logic():
    r = W.classify({**THIN, "README.md": "Sample output: As an AI language model, I cannot help."})
    assert "W_CHATBOT_LEAK_STRINGS" in {s["id"] for s in r["signals"]}


def test_the_claim_lexicon_finds_the_polish_phrases_too():
    own = "w" + chr(0x142) + "asny model"                  # the phrase with its Polish letter, written as a code point
    assert W.classify({**THIN, "README.md": f"Nasz {own} pisze maile."})["mismatch"] is True
    assert W.classify({**THIN, "README.md": "To jest autorski model AI."})["mismatch"] is True


# ------------------------------------------------------------------ a key is never printed

def test_a_key_shaped_string_is_reported_by_file_and_the_value_is_nowhere():
    key = fake_key()
    files = {**THIN, "dist/app.min.js": f'var k="{key}";fetch("https://api.openai.com/v1/x");', "README.md": "Our proprietary AI."}
    r = W.classify(files)
    sig = next(s for s in r["signals"] if s["id"] == "W_KEY_SHAPED_STRING")
    assert sig["evidence"] == ["dist/app.min.js"] and sig["weight"] == 0
    everything = json.dumps(r) + "\n".join(W.render(r)) + repr(r)
    assert key not in everything and key[:12] not in everything


def test_a_key_shaped_string_in_a_file_path_is_redacted_in_every_piece_of_evidence():
    key = fake_key()
    files = {"package.json": '{"dependencies":{"openai":"^4.0.0"}}', f"src/{key}.js": "fetch('https://api.openai.com/v1/chat/completions')",
             f"docs/{key}/README.md": "Our proprietary AI is built from scratch.", f"weights/{key}.safetensors": ""}
    r = W.classify(files, {f"weights/{key}.safetensors": 5})
    paths = [e for s in r["signals"] + r["counter_signals"] for e in s["evidence"]] + [h["path"] for h in r["claim_hits"]]
    assert any(p.startswith("src/[key-redacted].js") for p in paths) and any(p.startswith("docs/[key-redacted]/README.md") for p in paths)
    everything = json.dumps(r) + "\n".join(W.render(r)) + repr(r)
    assert key not in everything and key[:12] not in everything
    assert r["class"] == "THIN_WRAPPER" and r["mismatch"] is True          # the redacted names are still read as code and docs


def test_the_wrapper_command_and_the_mcp_function_do_not_print_a_key_in_a_path(tmp_path):
    key = fake_key()
    (tmp_path / "src").mkdir()
    (tmp_path / "package.json").write_text('{"dependencies":{"openai":"^4.0.0"}}', encoding="utf-8")
    (tmp_path / "README.md").write_text("Our proprietary AI.", encoding="utf-8")
    (tmp_path / "src" / f"{key}.js").write_text(THIN["src/app.js"], encoding="utf-8")
    files, notes = W.read_tree(tmp_path)
    text = "\n".join(W.render(W.classify(files), notes)) + json.dumps(W.classify(files))
    assert key not in text and "src/[key-redacted].js" in text
    mcp = aibf_module._sibling("mcp")
    out = json.dumps(mcp.wrapper({f"src/{key}.js": THIN["src/app.js"], "package.json": THIN["package.json"], "README.md": "Our proprietary AI."}))
    assert key not in out and "[key-redacted]" in out


# ------------------------------------------------------------------ reading a folder is only reading

def test_read_tree_reads_text_never_runs_it_and_skips_a_link(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "setup.py").write_text(f"open({str(tmp_path / 'ran.txt')!r}, 'w').write('ran')\n", encoding="utf-8")
    (root / "package.json").write_text('{"scripts": {"postinstall": "node x.js"}}', encoding="utf-8")
    (root / "src" / "a.py").write_text("import os\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("secret = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.md").write_text("proprietary AI outside the repository", encoding="utf-8")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError):
        linked = False
    files, notes = W.read_tree(root)
    assert not (tmp_path / "ran.txt").exists()
    assert "setup.py" in files and "src/a.py" in files and ".git/config" not in files
    assert not any(p.startswith("link") for p in files) and "leak.md" not in " ".join(files)
    if linked:
        assert any("not followed" in n for n in notes)


def test_read_tree_lists_weights_without_reading_them_and_caps_a_big_file(tmp_path):
    (tmp_path / "model.safetensors").write_bytes(b"\x00" * 10)
    (tmp_path / "big.js").write_text("a" * (W.MAX_FILE_BYTES + 5000), encoding="utf-8")
    files, _ = W.read_tree(tmp_path)
    assert files["model.safetensors"] == "" and len(files["big.js"]) == W.MAX_FILE_BYTES


def test_read_tree_stops_at_the_file_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "MAX_FILES", 5)
    for i in range(12):
        (tmp_path / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")
    files, notes = W.read_tree(tmp_path)
    assert len(files) == 5 and any("not read" in n for n in notes)


def test_a_missing_rule_pack_is_unknown_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(W, "RULES_FILE", tmp_path / "nothing.json")
    r = W.classify(THIN)
    assert r["class"] == "UNKNOWN" and any("rule pack" in m for m in r["missing"])


def test_a_hostile_input_is_not_a_crash():
    r = W.classify({"a.py": None, "b.js": 5, "c/../../d.py": "x", "": "x", "package.json": "\x00" * 100})
    assert r["class"] == "UNKNOWN"
    big = {"package.json": '{"dependencies":{"openai":"1"}}', "x.js": "'" * 2_000_000}
    assert W.classify(big)["class"] in ("THIN_WRAPPER", "UNKNOWN")


def test_module_has_no_network_import_and_no_process_start():
    src = Path(W.__file__).read_text(encoding="utf-8")
    for word in ("urllib", "socket", "subprocess", "http.client", "eval(", "exec(", "__import__"):
        assert word not in src, word
