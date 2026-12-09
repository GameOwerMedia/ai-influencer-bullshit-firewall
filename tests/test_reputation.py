"""Phase-4 reputation: 180-day decay, forgive and ban, the accounts key in blocklists, the cheap pass and --full."""
import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def ledger(aibf, rows):
    p = aibf.ledger_path()
    with open(p, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


@pytest.fixture()
def T(aibf, monkeypatch):
    monkeypatch.setattr(aibf, "_BANS", None)
    spec = importlib.util.spec_from_file_location("aibf_trace", SCRIPTS / "aibf_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_trace"] = mod
    spec.loader.exec_module(mod)
    assert mod.E is aibf
    return mod


def test_decay_over_180_days(aibf):
    today = dt.date(2026, 12, 9)
    d = lambda n: (today - dt.timedelta(days=n)).isoformat()
    ledger(aibf, [{"url": "u1", "account": "Acme", "verdict": "BULLSHIT", "date": d(0)},
                  {"url": "u2", "account": "acme", "verdict": "BULLSHIT", "date": d(90)},
                  {"url": "u3", "account": "@acme", "verdict": "OVERSOLD", "date": d(0)},
                  {"url": "u4", "account": "acme", "verdict": "BULLSHIT", "date": d(200)},
                  {"url": "u5", "account": "acme", "verdict": "REAL", "date": d(0)}])
    r = aibf.reputation_score("@ACME", today=today)
    assert r["score"] == 2.0 and r["points"] == 100 and not r["cheap_pass"]
    assert r["verdicts"] == {"BULLSHIT": 3, "OVERSOLD": 1, "REAL": 1}


def test_forgive_and_ban(aibf, monkeypatch, capsys):
    monkeypatch.setattr(aibf, "_BANS", None)
    ledger(aibf, [{"url": f"u{i}", "account": "spam.bot", "verdict": "BULLSHIT", "date": dt.date.today().isoformat()} for i in range(4)])
    assert aibf.reputation_score("spam.bot")["cheap_pass"]
    aibf.main(["accounts", "ban", "@Spam.Bot", "--reason", "repeat bait"])
    assert aibf.blocked_account("spam.bot").startswith("BLOCK: @spam.bot")
    assert "local" in aibf.bans()["source"]
    aibf.main(["accounts", "forgive", "spam.bot"])
    assert aibf.blocked_account("spam.bot") is None
    assert aibf.reputation_score("spam.bot")["score"] == 0
    assert "spam.bot" not in aibf.reputation()
    ledger(aibf, [{"url": "u9", "account": "spam.bot", "verdict": "OVERSOLD", "date": dt.date.today().isoformat()}])
    assert aibf.reputation_score("spam.bot")["score"] == 0.5
    capsys.readouterr()
    aibf.main(["accounts", "scores", "spam.bot"])
    assert json.loads(capsys.readouterr().out)["score"] == 0.5
    with pytest.raises(SystemExit):
        aibf.main(["accounts", "ban"])


def test_accounts_key_in_blocklists(aibf):
    b = aibf.normalise_blocklist({"accounts": ["@Bait.Farm", "bad handle!"]})
    assert b["accounts"] == ["bait.farm"]
    with pytest.raises(ValueError):
        aibf.normalise_blocklist({"accounts": "bait.farm"})


def test_account_from_url(T):
    assert T.account_from_url("https://www.tiktok.com/@Bullshit.AI/video/1") == "bullshit.ai"
    assert T.account_from_url("https://x.com/hype_guy/status/123") == "hype_guy"
    assert T.account_from_url("https://www.youtube.com/@chan/shorts") == "chan"
    assert T.account_from_url("https://www.instagram.com/reel/XYZ/") == ""
    assert T.account_from_url("https://www.instagram.com/some.creator/") == "some.creator"


def test_banned_account_is_blocked_at_999(T, tmp_path, monkeypatch):
    T.E.main(["accounts", "ban", "bait.farm"])
    r = T.pipeline(["https://www.tiktok.com/@bait.farm/video/1"], offline=True, out_dir=tmp_path / "o")
    assert r["status"] == "BLOCK" and r["bullshit_level"] == 999 and "@bait.farm" in r["note"]
    assert "999 / 999" in T.render_markdown(r)


def test_cheap_pass_for_a_repeat_offender_and_full(T, tmp_path, monkeypatch):
    ledger(T.E, [{"url": f"u{i}", "account": "hype", "verdict": "BULLSHIT", "date": dt.date.today().isoformat()} for i in range(3)])
    monkeypatch.setattr(T, "clip", lambda *a, **k: pytest.fail("the cheap pass must skip the clip"))
    r = T.pipeline(["Comment AI and I'll DM you the link"], offline=True, out_dir=tmp_path / "o", account="@hype")
    assert r["cheap_pass"]["score"] == 3.0 and r["account"] == "hype"
    parts = {p["part"]: p["points"] for p in r["parts"]}
    assert parts["reputation of the posting account"] == 149
    assert r["bullshit_level"] == 100 + 300 + 149
    full = T.pipeline(["Comment AI and I'll DM you the link"], offline=True, out_dir=tmp_path / "f", account="hype", full=True)
    assert "cheap_pass" not in full and full["bullshit_level"] == r["bullshit_level"]
