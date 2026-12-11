"""The answer gate says what it did not check, and the strict-untagged switch requires a citation or a tag on every sentence.
Offline: one stored page, one evidence item, a report of sentences with no citation."""
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import aibf_cmds as C  # noqa: E402
import aibf_gate as G  # noqa: E402
import aibf_research as cr  # noqa: E402
import aibf_store as cs  # noqa: E402

CITED = "The Harbour Bridge is 1,240 metres long. [S1:e1]"
FACTS = [
    "It was painted green last year.",
    "The bridge was painted green last year.",
    "The mayor resigned after the bridge collapsed.",
    "The company went bankrupt.",
    "Scientists found that the drug cures cancer.",
    "The vaccine causes infertility.",
    "The president signed the law on Tuesday.",
    "The bridge is closed to traffic.",
    "The tool is open source and free.",
    "The app steals your passwords.",
    "He admitted the fraud in court.",
]
WITH_NAMES = ["Police arrested the driver.", "The Harbour Bridge collapsed.", "Nobody was hurt."]    # already UNSUPPORTED at G2 today
OPINIONS = ["This matters for commuters.", "In short, the evidence is thin.", "I think the bridge is beautiful."]
UNCHECKED_FLAG = "not checked: no citation, number, date, name or tag"


@pytest.fixture()
def run(tmp_path):
    st = cs.RunStore.create(tmp_path / "run", "What do we know about the Harbour Bridge?")
    eng = cr.Engine(st, http_get=None)
    eng.add_text("https://bridge.example/facts",
                 "The Harbour Bridge is 1,240 metres long and carries four lanes of traffic. It opened to the public in 1998. " * 3)
    eng.add_evidence("S1", "length", "The Harbour Bridge is 1,240 metres long and carries four lanes of traffic.")
    return st


def report(*parts):
    return "\n\n".join(parts) + "\n"


def by_text(out):
    return {r["text"].strip(): r for r in out["sentences"]}


def test_default_mode_keeps_the_labels_and_counts_the_sentences_it_did_not_check(run):
    out = G.run_gate(run, report(CITED, *FACTS, *WITH_NAMES, *OPINIONS), "mark")
    rows = by_text(out)
    for s in FACTS + OPINIONS:
        r = rows[s]
        assert r["label"] == "NON-FACTUAL" and r["reason"] == G.UNTAGGED_REASON, s
        assert r["checked"] is False and UNCHECKED_FLAG in r["flags"], s
    for s in WITH_NAMES:
        assert rows[s]["label"] == "UNSUPPORTED" and rows[s]["gate"] == "G2" and rows[s]["checked"] is True
    assert rows[CITED]["checked"] is True and UNCHECKED_FLAG not in rows[CITED]["flags"]
    assert out["header"]["unchecked_untagged"] == len(FACTS) + len(OPINIONS) == 14
    assert out["header"]["labels"]["NON-FACTUAL"] == 14


def test_the_header_line_and_the_hint_appear_when_the_count_is_above_zero(run):
    out = G.run_gate(run, report(CITED, *FACTS), "mark")
    text = G.render_header(out["header"])
    assert "> Not checked (no citation or tag): 11." in text
    assert "--strict-untagged" in text and "--strict-untagged" in out["gated_report"]
    assert "Not checked (no citation or tag): 11." in out["gated_report"]


def test_zero_prints_as_zero_without_the_hint(run):
    out = G.run_gate(run, report(CITED, "Police arrested the driver."), "mark")
    assert out["header"]["unchecked_untagged"] == 0
    line = [l for l in G.render_header(out["header"]).splitlines() if "Not checked" in l]
    assert line == ["> Not checked (no citation or tag): 0."]
    assert "--strict-untagged" not in out["gated_report"]


def test_strict_untagged_makes_every_untagged_sentence_unsupported_at_g2(run):
    out = G.run_gate(run, report(CITED, *FACTS, *WITH_NAMES, *OPINIONS), "mark", strict_untagged=True)
    rows = by_text(out)
    for s in FACTS + WITH_NAMES + OPINIONS:
        assert rows[s]["label"] == "UNSUPPORTED" and rows[s]["gate"] == "G2" and rows[s]["checked"] is True, s
    assert out["header"]["unchecked_untagged"] == 0
    assert out["header"]["labels"]["UNSUPPORTED"] == 17


def test_tagged_opinions_stay_non_factual_and_are_not_counted(run):
    tagged = [f"[opinion] {s}" for s in OPINIONS]
    for strict in (False, True):
        out = G.run_gate(run, report(CITED, *tagged), "mark", strict_untagged=strict)
        rows = by_text(out)
        for s in tagged:
            assert rows[s]["label"] == "NON-FACTUAL" and rows[s]["reason"] == "tagged opinion" and rows[s]["checked"] is False
        assert out["header"]["unchecked_untagged"] == 0


def test_questions_and_short_lines_are_not_checked_but_not_counted(run):
    out = G.run_gate(run, report(CITED, "Who paid for the bridge in the end?", "No."), "mark")
    rows = by_text(out)
    assert rows["Who paid for the bridge in the end?"]["reason"] == "question"
    assert rows["No."]["reason"] == "too short to be a claim"
    assert all(rows[k]["checked"] is False for k in ("Who paid for the bridge in the end?", "No."))
    assert out["header"]["unchecked_untagged"] == 0


def _switch_help(parser):
    check = parser._subparsers._group_actions[0].choices["check"]
    return [a for a in check._actions if "--strict-untagged" in a.option_strings][0].help


def test_the_command_line_lists_the_switch_with_its_text():
    for parser in (C.build_gate_parser(), G.build_parser()):
        text = _switch_help(parser)
        assert "citation or a tag" in text and "UNSUPPORTED" in text and "not checked" in text


def test_the_command_runs_with_the_switch_and_the_json_summary_has_the_count(run, tmp_path, capsys):
    import json
    rep = tmp_path / "r.md"
    rep.write_text(report(CITED, *FACTS), encoding="utf-8")
    assert C.gate_main(["check", "--run", str(run.root), "--report", str(rep)]) == 0
    assert json.loads(capsys.readouterr().out)["header"]["unchecked_untagged"] == 11
    assert C.gate_main(["check", "--run", str(run.root), "--report", str(rep), "--strict-untagged"]) == 0
    strict = json.loads(capsys.readouterr().out)
    assert strict["header"]["unchecked_untagged"] == 0 and strict["header"]["labels"]["UNSUPPORTED"] == 11


def test_a_sentence_with_a_fraction_or_another_number_character_is_factual_like_any_number(run):
    uncited = ["Of the 40 staff ½ left the harbour office.", "Only ¾ of the pier was repaired.", "Ferry ③ was late again."]
    out = G.run_gate(run, report(CITED, *uncited), "mark")
    rows = by_text(out)
    for s in uncited:
        assert rows[s]["label"] == "UNSUPPORTED" and rows[s]["gate"] == "G2" and rows[s]["checked"] is True, (s, rows[s])
    assert out["header"]["unchecked_untagged"] == 0
    assert "½" in rows[uncited[0]]["anchors"]["numbers"]


def test_a_number_character_must_be_in_the_cited_span(run):
    story = "A third of the harbour staff left in autumn, ½ of the pier crew stayed, and the committee met a week later. " * 2
    cr.Engine(run, http_get=None).add_text("https://bridge.example/staff", story)
    eng = cr.Engine(run, http_get=None)
    half = eng.add_evidence("S2", "staff", "½ of the pier crew stayed", None)
    quarter = eng.add_evidence("S2", "staff", "the committee met a week later", None)
    ok = by_text(G.run_gate(run, report(f"Only ½ of the pier crew stayed. [S2:{half['id']}]"), "mark"))
    assert next(iter(ok.values()))["label"] == "SINGLE-SOURCE"         # the span carries the same number: only the independence is missing
    bad = by_text(G.run_gate(run, report(f"The committee met ¾ of a week later. [S2:{quarter['id']}]"), "mark"))
    row = next(iter(bad.values()))
    assert row["label"] == "UNSUPPORTED" and row["gate"] == "G5" and "¾" in row["reason"], row


def test_a_unit_superscript_or_subscript_after_a_letter_is_not_a_number_character():
    assert G.number_characters("The pier covers 100 m\u00b2 and CO\u2082 rose.") == []
    assert G.number_characters("Only \u00bd and 1\u00bd and \u2462 remain.") == ["\u00bd", "\u00bd", "\u2462"]


SHORT = ["Inflation fell.", "Prices rose.", "The bridge collapsed."]


def test_short_declarative_sentences_stay_non_factual_by_default_and_are_unsupported_when_strict(run):
    out = G.run_gate(run, report(CITED, *SHORT), "mark")
    rows = by_text(out)
    assert rows["Prices rose."]["reason"] == "too short to be a claim" and rows["Prices rose."]["checked"] is False
    strict = by_text(G.run_gate(run, report(CITED, *SHORT, "Why?", "No.", "[opinion] Prices rose."), "mark", strict_untagged=True))
    for s in SHORT:
        assert strict[s]["label"] == "UNSUPPORTED" and strict[s]["gate"] == "G2" and strict[s]["checked"] is True, s
    assert strict["Why?"]["label"] == "NON-FACTUAL" and strict["No."]["label"] == "NON-FACTUAL"
    assert strict["[opinion] Prices rose."]["reason"] == "tagged opinion"
