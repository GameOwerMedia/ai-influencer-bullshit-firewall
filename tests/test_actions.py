"""Phase-6 actions: REJECT / QUARANTINE / REWRITE FOR US / ABSORB next to the truth verdict, in report.json,
report.md, the MCP tool and the ledger, and the meme stamps mapped to actions."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def T(aibf):
    return _load("aibf_trace")


def test_decision_table_rows():
    S = _load("aibf_score")
    d = S.decide_action
    assert d(0, blocklisted=True)["stamp"] == "BLOCK"
    assert d(900, malware=True) == {"action": "REJECT", "stamp": "MALWARE", "rule": "malware", "why": d(900, malware=True)["why"]}
    assert d(10, dup_of_have=True)["stamp"] == "WE HAVE IT"
    assert d(650)["action"] == "REJECT" and d(650)["stamp"] == "BULLSHIT"
    assert d(350)["action"] == "QUARANTINE" and d(649)["stamp"] == "OVERSOLD"
    assert d(300, source="none")["action"] == "QUARANTINE"
    assert d(100, audit_verdict="CAUTION")["stamp"] == "READ FIRST" and d(100, audit_verdict="CAUTION")["action"] == "QUARANTINE"
    assert d(100, audit_verdict="BLOCK")["stamp"] == "READ FIRST"          # without the malware flag, audit flags mean read first
    assert d(100, audit_verdict="CAUTION", licence_ok=False)["stamp"] == "READ FIRST"
    assert d(100, audit_verdict="CLEAN", licence_ok=False)["stamp"] == "REWRITE"
    assert d(50, source="inferred")["stamp"] == "REVERSE ENGINEER"
    assert d(0, coverage="PARTIAL", audit_verdict="CLEAN")["stamp"] == "EXTRACT"
    assert d(0, coverage="PARTIAL", audit_verdict="CLEAN")["action"] == "ABSORB"
    assert d(0, audit_verdict="CLEAN")["stamp"] == "OK" and d(0, audit_verdict="CLEAN")["action"] == "ABSORB"
    # nothing is ABSORBed that no audit has looked at, whatever the coverage
    assert d(0)["stamp"] == "NOT AUDITED" and d(0)["action"] == "QUARANTINE"
    assert d(0, coverage="PARTIAL")["action"] == "QUARANTINE"
    # could not check: QUARANTINE with its own stamp, never an ABSORB, whatever else is clean
    assert d(None, unreachable=True)["stamp"] == "UNREACHABLE" and d(None, unreachable=True)["action"] == "QUARANTINE"
    assert d(0, audit_verdict="CLEAN", unverified=True)["stamp"] == "UNVERIFIED"
    assert d(0, audit_verdict="CLEAN", unverified=True)["action"] == "QUARANTINE"
    # the order matters: a blocklisted repeat of something we have is still BLOCK, malware beats WE HAVE IT
    assert d(999, blocklisted=True, malware=True, dup_of_have=True)["stamp"] == "BLOCK"
    assert d(900, malware=True, dup_of_have=True)["stamp"] == "MALWARE"


def test_every_meme_stamp_maps_to_an_action_and_matches_the_table():
    S = _load("aibf_score")
    assert set(S.MEME_ACTION.values()) == set(S.ACTIONS)
    assert set(S.MEME_ACTION) == {"BLOCK", "MALWARE", "WE HAVE IT", "BULLSHIT", "OVERSOLD", "REVERSE ENGINEER", "REWRITE", "EXTRACT", "OK"}
    assert set(S.STATUS_ACTION) == {"UNREACHABLE", "UNVERIFIED", "NOT AUDITED", "READ FIRST"} and set(S.STATUS_ACTION.values()) == {"QUARANTINE"}
    for _rule, stamp, action, _why in S.DECISION_TABLE:
        assert {**S.MEME_ACTION, **S.STATUS_ACTION}[stamp] == action


def test_pipeline_reports_action_separately_from_the_verdict(T, tmp_path):
    r = T.pipeline(["Comment AI and I'll DM you the link"], offline=True, out_dir=tmp_path / "o")
    assert r["verdict"] == "OVERSOLD" and r["action"] == "QUARANTINE" and r["action_detail"]["stamp"] == "OVERSOLD"
    saved = json.loads((tmp_path / "o" / "report.json").read_text(encoding="utf-8"))
    assert saved["action"] == "QUARANTINE"
    md = (tmp_path / "o" / "report.md").read_text(encoding="utf-8")
    assert "Action: **QUARANTINE**" in md and "/ 999**" in md


def test_we_have_it_rejects_without_touching_the_verdict(aibf, T, tmp_path):
    aibf.capabilities_file().write_text(json.dumps({"capabilities": [{"name": "prompt lib", "keywords": ["magic-prompt"]}]}), encoding="utf-8")
    r = T.pipeline(["new tool github.com/acme-fictional-dev/magic-prompt"], offline=True, out_dir=tmp_path / "o")
    assert r["action"] == "REJECT" and r["action_detail"]["stamp"] == "WE HAVE IT"
    # offline nothing confirms that the linked repository exists, so the verdict is not LIKELY REAL
    assert r["verdict"] == "UNVERIFIABLE"


def test_block_report_has_action(aibf, T, tmp_path):
    aibf.main(["accounts", "ban", "bait.farm"])
    r = T.pipeline(["https://www.tiktok.com/@bait.farm/video/1"], offline=True, out_dir=tmp_path / "o")
    assert r["action"] == "REJECT" and "Action: **REJECT**" in T.render_markdown(r)


def test_ledger_keeps_and_validates_the_action(aibf, T, tmp_path, capsys):
    f = tmp_path / "v.json"
    f.write_text(json.dumps([{"url": "https://example.com/1", "verdict": "BULLSHIT", "action": "REJECT"}]), encoding="utf-8")
    aibf.main(["ledger", "add", str(f)])
    assert aibf.ledger_rows()[-1]["action"] == "REJECT"
    f.write_text(json.dumps([{"url": "https://example.com/2", "verdict": "REAL", "action": "YOLO"}]), encoding="utf-8")
    with pytest.raises(SystemExit):
        aibf.main(["ledger", "add", str(f)])
    assert len(aibf.ledger_rows()) == 1
    capsys.readouterr()
    aibf.main(["check", "Comment AI and I'll DM you the link", "--offline", "--record", "--account", "hype", "--out", str(tmp_path / "c")])
    row = aibf.ledger_rows()[-1]
    assert row["action"] == "QUARANTINE" and row["verdict"] == "OVERSOLD" and row["account"] == "hype" and row["level"] == 400


def test_mcp_returns_the_action(aibf):
    M = _load("aibf_mcp")
    out = M.check_post(text="Comment AI and I will DM you the link.", offline=True)
    assert out["action"] == "QUARANTINE" and 0 <= out["bullshit_level"] <= 999
