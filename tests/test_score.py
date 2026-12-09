"""The BULLSHIT LEVEL scale: one module, 0 to 999, fixed bands and floors."""
import importlib.util
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def _load():
    spec = importlib.util.spec_from_file_location("aibf_score", SCRIPTS / "aibf_score.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_score"] = mod
    spec.loader.exec_module(mod)
    return mod


S = _load()


def test_caps_add_up_past_the_top_so_the_clamp_matters():
    assert S.LEVEL_MAX == 999
    assert S.BAIT_MAX + S.SOURCE_NONE + S.CODE_MAX + S.PROVENANCE_MAX + S.REPUTATION_MAX > S.LEVEL_MAX
    assert (S.BAIT_MAX, S.SOURCE_NONE, S.SOURCE_INFERRED, S.CODE_MAX, S.PROVENANCE_MAX, S.REPUTATION_MAX) == (150, 300, 50, 500, 150, 149)


def test_parts():
    assert [S.bait_points(n) for n in (0, 1, 2, 3, 9)] == [0, 100, 125, 150, 150]
    assert (S.source_points("none"), S.source_points("inferred"), S.source_points("direct")) == (300, 50, 0)
    assert (S.code_points(0), S.code_points(20), S.code_points(100), S.code_points(400), S.code_points("x")) == (0, 100, 500, 500, 0)
    assert S.provenance_points(1000) == 150 and S.reputation_points(1000) == 149 and S.reputation_points(-5) == 0


def test_clamp_and_floors():
    assert (S.clamp(-1), S.clamp(5000), S.clamp(None)) == (0, 999, 0)
    assert S.apply_floors(120, malware=True) == (900, ["malware"])
    assert S.apply_floors(950, malware=True) == (950, [])
    assert S.apply_floors(10, blocklisted=True) == (999, ["blocklist"])
    assert S.apply_floors(10, malware=True, blocklisted=True) == (999, ["malware", "blocklist"])


def test_is_malware_ignores_doc_mentions():
    assert S.is_malware({"trojan_dropper": ["x"]})
    assert not S.is_malware({"trojan_dropper_mentioned_in_docs": ["x"], "telemetry_phone_home": ["y"]})


def test_scale_as_data():
    sc = S.scale()
    assert sc["max"] == 999 and sc["bands"] == {"OVERSOLD": 350, "BULLSHIT": 650} and sc["floors"] == {"malware": 900, "blocklist": 999}
