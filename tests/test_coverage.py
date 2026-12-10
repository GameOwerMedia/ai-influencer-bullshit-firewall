"""Phase-5 dedup: capabilities.json, coverage HAVE / PARTIAL / NEW, have --auto and the dup_of_have hard fact."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def caps(aibf, items):
    aibf.capabilities_file().write_text(json.dumps({"capabilities": items}), encoding="utf-8")


def test_coverage_have_partial_new(aibf):
    assert aibf.coverage(["magic-prompt"])["status"] == "NEW"
    caps(aibf, [{"name": "prompt library", "keywords": ["magic-prompt"], "where": "skill:prompts"},
                {"name": "video OCR", "keywords": ["rapidocr"], "coverage": "partial"}])
    have = aibf.coverage(["acme-fictional-dev/magic-prompt"])
    assert have["status"] == "HAVE" and have["matches"][0]["capability"] == "prompt library"
    assert have["source"] == "capabilities.json"
    assert aibf.coverage(["rapidocr-onnx", "nothing"])["status"] == "NEW"   # whole names only
    assert aibf.coverage(["rapidocr"])["status"] == "PARTIAL"
    assert aibf.coverage(["other-tool"], {"other-tool": 3})["status"] == "PARTIAL"


def test_bad_capabilities_file_is_ignored(aibf, capsys):
    aibf.capabilities_file().write_text("{nope", encoding="utf-8")
    assert aibf.load_capabilities() == []
    assert "unreadable" in capsys.readouterr().err


def test_auto_keywords_skip_handles(aibf):
    report = {"match": {"candidates": [{"id": "acme-fictional-dev/magic-prompt"}], "terms": ["somebody"]},
              "clues": [{"kind": "handle_search_term", "value": "@somebody"}, {"kind": "npm_install", "value": "magic-cli"},
                        {"kind": "github_repo", "value": "acme-fictional-dev/magic-prompt"}]}
    assert aibf.auto_keywords(report) == ["magic-prompt", "magic-cli"]


def test_have_auto_reads_the_latest_check(aibf, capsys):
    d = aibf.home() / "checks" / "20261209_x"
    d.mkdir(parents=True)
    (d / "report.json").write_text(json.dumps({"match": {"candidates": [{"id": "acme-fictional-dev/magic-prompt"}]}, "clues": []}), encoding="utf-8")
    caps(aibf, [{"name": "prompt library", "keywords": ["magic-prompt"]}])
    aibf.main(["have", "--auto"])
    out = json.loads(capsys.readouterr().out)
    assert out["keywords"] == ["magic-prompt"] and out["coverage"]["status"] == "HAVE"
    with pytest.raises(SystemExit):
        aibf.main(["have", "--auto", str(aibf.home() / "missing")])


def test_pipeline_records_coverage_and_dup_of_have(aibf, tmp_path):
    spec = importlib.util.spec_from_file_location("aibf_trace", SCRIPTS / "aibf_trace.py")
    T = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = T
    spec.loader.exec_module(T)
    caps(aibf, [{"name": "prompt library", "keywords": ["magic-prompt"]}])
    r = T.pipeline(["Comment AI and I'll DM you the link. github.com/acme-fictional-dev/magic-prompt"], offline=True, out_dir=tmp_path / "o")
    assert r["coverage"]["status"] == "HAVE" and r["dup_of_have"] is True
    r2 = T.pipeline(["github.com/acme-fictional-dev/other-thing"], offline=True, out_dir=tmp_path / "p")
    assert r2["coverage"]["status"] == "NEW" and r2["dup_of_have"] is False


def test_dup_of_have_is_a_hard_fact():
    spec = importlib.util.spec_from_file_location("aibf_crossexam", SCRIPTS / "aibf_crossexam.py")
    X = importlib.util.module_from_spec(spec)
    sys.modules["aibf_crossexam"] = X
    spec.loader.exec_module(X)
    report = {"parts": [], "bullshit_level": 100, "verdict": "UNVERIFIABLE",
              "coverage": {"status": "HAVE", "matches": [{"capability": "prompt library", "coverage": "HAVE"}]}}
    ev = X.build_evidence(report, {"caption": "x"}, [], [], None)
    ids = [f["id"] for f in ev["facts"]["hard_facts"]]
    assert "dup_of_have" in ids and ev["facts"]["coverage"] == "HAVE"
    assert X.apply_hard_fact_to_overall("REAL", ev["facts"]["hard_facts"]) == ("REAL", None)
    plain = X.build_evidence({"parts": [], "coverage": {"status": "NEW"}}, {"caption": "x"}, [], [], None)
    assert "dup_of_have" not in [f["id"] for f in plain["facts"]["hard_facts"]]
