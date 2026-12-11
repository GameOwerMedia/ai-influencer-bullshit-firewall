"""The `family` block (bf.verdict/1): the projection of an AIBF report that the sister tools read. Built from synthetic
reports, offline."""
import json
import re

import pytest

from conftest import aibf_module

F = aibf_module._sibling("family")
W = aibf_module._sibling("wrapper")

DATE = "2026-12-11"
PART_KEYS = ["bait", "source", "code", "provenance", "reputation", "claims"]
PART_MAX = {"bait": 150, "source": 300, "code": 500, "provenance": 150, "reputation": 149, "claims": 150}


def report(**kw):
    base = {"input": ["https://social.example/p/1?utm_source=x"], "status": "OK", "bullshit_level": 450, "scale_max": 999,
            "verdict": "OVERSOLD", "action": "QUARANTINE",
            "action_detail": {"stamp": "OVERSOLD", "rule": "level >= 350", "why": "the level is in the OVERSOLD band"},
            "parts": [{"part": "bait phrasing in the post", "points": 100, "evidence": ["Comment AI and I'll DM you the link"]},
                      {"part": "no repository or model found behind the post", "points": 300, "evidence": []},
                      {"part": "claim checks", "points": 50, "evidence": ["2 benchmark brag(s), 2 unchecked (50 points)"]}],
            "match": {"candidates": []}}
    base.update(kw)
    return base


def test_the_block_has_the_family_shape():
    b = F.family_block(report(), retrieved=DATE)
    assert b["schema"] == "bf.verdict/1" and b["firewall"] == "aibf" and b["max"] == 999
    assert b["version"] == aibf_module.__version__ == "0.2.0"
    assert set(b) >= {"schema", "firewall", "version", "subject", "level", "max", "label", "status", "parts", "findings", "signals", "limits", "action"}
    assert b["subject"] == {"type": "post", "ref": "https://social.example/p/1", "retrieved": DATE}      # the query string is dropped
    assert b["level"] == 450 and b["label"] == "OVERSOLD" and b["status"] == "OK"
    assert b["action"]["action"] == "QUARANTINE" and b["action"]["stamp"] == "OVERSOLD"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", F.family_block(report())["subject"]["retrieved"])


def test_the_six_parts_are_always_there_with_points_maximum_and_evidence_and_add_up_to_the_level():
    b = F.family_block(report(), retrieved=DATE)
    assert [p["key"] for p in b["parts"]] == PART_KEYS
    assert {p["key"]: p["max"] for p in b["parts"]} == PART_MAX
    assert {p["key"]: p["points"] for p in b["parts"]} == {"bait": 100, "source": 300, "code": 0, "provenance": 0, "reputation": 0, "claims": 50}
    assert sum(p["points"] for p in b["parts"]) == b["level"]
    assert all(isinstance(p["evidence"], list) for p in b["parts"])


def test_a_floor_is_a_part_of_its_own_so_the_parts_still_add_up():
    r = report(bullshit_level=900, verdict="BULLSHIT", parts=[
        {"part": "bait phrasing in the post", "points": 100, "evidence": []},
        {"part": "malware floor: the level is at least 900", "points": 800, "evidence": ["credential_stealer"]}])
    b = F.family_block(r, retrieved=DATE)
    assert [p["key"] for p in b["parts"]][-1] == "floor" and sum(p["points"] for p in b["parts"]) == 900


@pytest.mark.parametrize("verdict,label", [("LIKELY REAL (check the evidence)", "REAL"), ("OVERSOLD", "OVERSOLD"), ("BULLSHIT", "BULLSHIT"),
                                           ("UNVERIFIABLE", "UNVERIFIABLE"), ("UNREACHABLE", "UNREACHABLE")])
def test_the_label_is_the_aibf_verdict(verdict, label):
    assert F.family_block(report(verdict=verdict), retrieved=DATE)["label"] == label


def test_a_post_that_could_not_be_read_has_no_level_and_the_status_says_so():
    b = F.family_block(report(bullshit_level=None, verdict="UNREACHABLE", status="BLOCKED_BY_SITE", parts=[
        {"part": "post could not be read: not scored", "points": 0, "evidence": ["no text came back"]}]), retrieved=DATE)
    assert b["level"] is None and b["label"] == "UNREACHABLE" and b["status"] == "BLOCKED_BY_SITE"
    assert sum(p["points"] for p in b["parts"]) == 0 and any("could not be read" in x for x in b["limits"])


def test_an_unconfirmed_repository_is_a_partial_block_with_the_reason_in_the_limits():
    r = report(verdict="UNVERIFIABLE", parts=[{"part": "source not confirmed", "points": 0, "evidence": ["acme-fictional/x: GitHub answered 404"]}])
    b = F.family_block(r, retrieved=DATE)
    assert b["status"] == "PARTIAL" and any("404" in x for x in b["limits"])


def test_offline_and_refused_map_to_skipped_and_unreachable():
    assert F.family_block(report(status="OFFLINE", verdict="UNREACHABLE", bullshit_level=None), retrieved=DATE)["status"] == "UNREACHABLE"
    assert F.family_block(report(status="OFFLINE"), retrieved=DATE)["status"] == "SKIPPED"
    assert F.family_block(report(status="REFUSED"), retrieved=DATE)["status"] == "UNREACHABLE"


def test_pasted_text_is_referenced_by_its_sha256_not_by_the_text():
    b = F.family_block(report(input=["Comment AI and I'll DM you the link"]), retrieved=DATE)
    assert re.fullmatch(r"[0-9a-f]{64}", b["subject"]["ref"]) and "Comment" not in json.dumps(b["subject"])


def test_findings_carry_the_brags_the_wrapper_and_the_judged_claims():
    cc = {"points": 130, "benchmarks": {"claims": [{"span": "Zeta beats GPT-4o on MMLU.", "wording": "beats", "benchmark": "MMLU", "status": "UNCHECKED"},
                                                   {"span": "Zeta is SOTA on GSM8K.", "wording": "state-of-the-art", "benchmark": "GSM8K",
                                                    "status": "CHECKED", "shbf_level": 700}],
                                         "shbf": {"status": "CONFIGURED", "called": 2}, "points": 50},
          "wrapper": {"class": "THIN_WRAPPER", "wrapper_score": 1.0, "mismatch": True, "confidence": 0.8, "points": 80,
                      "claim_hits": [{"path": "README.md", "line": 3, "phrase": "proprietary ai"}], "signals": [{"id": "W_SDK_DEP"}], "missing": ["no front-end bundle was given"]}}
    ce = {"status": "OK", "claims": [{"id": "c1", "about": "repo_exists", "text": "A real repository exists.", "status": "AGREE", "A": {"final": "BULLSHIT"}, "B": {"final": "BULLSHIT"}},
                                     {"id": "c2", "about": "capability", "text": "It does it.", "status": "DISAGREE", "A": {"final": "REAL"}, "B": {"final": "OVERSOLD"}}]}
    b = F.family_block(report(claim_checks=cc, cross_exam=ce, match={"candidates": [{"id": "acme-fictional/x", "url": "https://github.com/acme-fictional/x", "state": "exists"}]}),
                       retrieved=DATE)
    kinds = [f["kind"] for f in b["findings"]]
    assert kinds == ["POST_AND_SOURCE", "BENCHMARK_CLAIM", "BENCHMARK_CLAIM", "WRAPPER_CLAIM_MISMATCH", "JUDGED_CLAIM", "JUDGED_CLAIM"]
    assert [f["id"] for f in b["findings"]] == [f"F{i}" for i in range(1, 7)]
    assert b["findings"][1]["verdict"] == "UNVERIFIABLE" and b["findings"][2]["verdict"] is None
    wf = b["findings"][3]
    assert wf["confidence"] == "HIGH" and wf["evidence"][0]["stance"] == "REFUTES" and wf["evidence"][0]["excerpt"] == "README.md:3"
    assert b["findings"][4]["verdict"] == "FALSE" and b["findings"][5]["verdict"] is None       # two judges agreed / disagreed
    assert b["findings"][0]["evidence"][0]["url"] == "https://github.com/acme-fictional/x"
    for f in b["findings"]:
        for e in f["evidence"]:
            assert set(e) == {"url", "source_type", "stance", "accessed", "excerpt"}
            assert e["source_type"] in ("PRIMARY", "SECONDARY", "FACT_CHECK", "TERTIARY", "SOCIAL") and e["stance"] in ("SUPPORTS", "REFUTES", "CONTEXT", "NEUTRAL")


def test_signals_follow_the_parts_with_points_and_a_confidence_between_0_and_1():
    b = F.family_block(report(), retrieved=DATE)
    assert {s["kind"] for s in b["signals"]} == {"BAIT_PHRASING", "NO_OR_INFERRED_SOURCE", "CLAIM_CHECKS"}
    for s in b["signals"]:
        assert 0.0 <= s["confidence"] <= 1.0 and s["modality"] == "text" and set(s) == {"kind", "confidence", "modality", "evidence", "note"}


def test_limits_always_say_it_is_a_meme_scale_and_name_what_was_not_checked():
    b = F.family_block(report(claim_checks={"points": 50, "benchmarks": {"claims": [{"span": "x", "status": "UNCHECKED"}], "shbf": {"status": "NOT_CONFIGURED", "called": 0}}}), retrieved=DATE)
    assert any("meme scale" in x for x in b["limits"]) and any("SHBF is not configured" in x for x in b["limits"])


def test_no_secret_no_private_path_no_poster_address_in_the_block():
    key = "sk-" + "Zy9x" * 7
    win = "C:" + chr(92) + "Users" + chr(92) + "someone" + chr(92) + "x" + chr(92) + "file"        # assembled: no path of this kind is written out in the repository
    r = report(parts=[{"part": "source not confirmed", "points": 0, "evidence": [f"cannot read {win} and " + "/" + "home/someone/y; token " + key]}],
               notes=[f"{key}"], input=[f"https://social.example/p/1?token={key}#frag"])
    text = json.dumps(F.family_block(r, retrieved=DATE))
    assert key not in text and ("Users" + chr(92) * 2 + "someone") not in text and ("home" + "/someone") not in text and "token=" not in text and "#frag" not in text


def test_the_block_is_json_and_does_not_change_with_the_same_report():
    r = report()
    a = F.family_block(r, retrieved=DATE)
    assert json.loads(json.dumps(a)) == a and F.family_block(r, retrieved=DATE) == a


def test_a_wrapper_result_never_leaks_a_key_through_the_block():
    key = "sk-" + "A1b2" * 7
    res = W.classify({"package.json": '{"dependencies":{"openai":"1"}}', "dist/app.min.js": f'k="{key}";fetch("https://api.openai.com/v1/x")',
                      "README.md": "Our proprietary AI."})
    b = F.family_block(report(claim_checks={"points": 80, "wrapper": res}), retrieved=DATE)
    assert key not in json.dumps(b) and key[:10] not in json.dumps(b)
