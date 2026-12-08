import json


def add(aibf, tmp_path, rows, name="verdicts.json"):
    f = tmp_path / name
    f.write_text(json.dumps(rows), encoding="utf-8")
    aibf.main(["ledger", "add", str(f)])


def test_add_then_check_round_trip(aibf, tmp_path, capsys):
    add(aibf, tmp_path, [{"url": "https://www.instagram.com/reel/XYZ/?igsh=track", "account": "acme.studio",
                          "verdict": "OVERSOLD", "value": 4, "finding": "fixture"}])
    capsys.readouterr()
    aibf.main(["ledger", "check", "https://instagram.com/reel/XYZ?utm_source=other"])
    out = json.loads(capsys.readouterr().out)
    assert out["url"] == "https://instagram.com/reel/XYZ/"
    assert [v["verdict"] for v in out["verdicts"]] == ["OVERSOLD"]
    assert out["verdicts"][0]["date"]  # filled in when missing


def test_single_object_is_accepted(aibf, tmp_path):
    add(aibf, tmp_path, {"url": "https://example.com/post/1", "verdict": "UNVERIFIABLE"})
    assert [r["verdict"] for r in aibf.ledger_rows()] == ["UNVERIFIABLE"]


def test_unknown_link_has_no_verdicts(aibf, capsys):
    aibf.main(["ledger", "check", "https://example.com/never-seen"])
    assert json.loads(capsys.readouterr().out)["verdicts"] == []


def test_reputation_and_accounts(aibf, tmp_path, capsys):
    add(aibf, tmp_path, [
        {"url": "https://example.com/1", "account": "acme.studio", "verdict": "BULLSHIT"},
        {"url": "https://example.com/2", "account": "acme.studio", "verdict": "BULLSHIT"},
        {"url": "https://example.com/3", "account": "acme.studio", "verdict": "REAL"},
        {"url": "https://example.com/4", "account": "other.acme", "verdict": "REAL"},
        {"url": "https://example.com/5", "verdict": "REAL"},
    ])
    assert aibf.reputation() == {"acme.studio": "BULLSHIT 2, REAL 1", "other.acme": "REAL 1"}
    capsys.readouterr()
    aibf.main(["accounts"])
    assert capsys.readouterr().out.splitlines() == ["@acme.studio: BULLSHIT 2, REAL 1", "@other.acme: REAL 1"]


def test_damaged_ledger_line_is_skipped(aibf, tmp_path):
    add(aibf, tmp_path, [{"url": "https://example.com/1", "verdict": "REAL"}])
    with open(aibf.ledger_path(), "a", encoding="utf-8") as f:
        f.write("{not json\n")
    assert len(aibf.ledger_rows()) == 1
