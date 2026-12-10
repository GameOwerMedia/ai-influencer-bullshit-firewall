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
    assert S.is_malware({"trojan_dropper": ["a.ps1:1: x"], "crypto_miner": ["b.conf:1: y"]})
    assert not S.is_malware({"trojan_dropper_mentioned_in_docs": ["x"], "telemetry_phone_home": ["y"]})


def test_one_category_alone_is_never_malware():
    for k in S.STRONG_CATEGORIES:
        assert not S.is_malware({k: ["a.py:1: 'x'"]}), k
    assert not S.is_malware({"credential_stealer": ["a.py:1: 'x'"], "obfuscation": ["a.py:2: 'y'"], "env_harvest": ["a.py:3: 'z'"]})


def test_malware_needs_a_combination_in_context():
    assert S.malware_reasons({"yara": ["Rule: f.bin"]})                                    # a signature engine match
    assert S.malware_reasons({"credential_stealer": ["steal.py:3: 'Login Data'"], "exfiltration": ["steal.py:9: 'post'"]})
    assert not S.is_malware({"credential_stealer": ["cookies.py:3: 'Login Data'"], "exfiltration": ["net.py:9: 'post'"]})   # other file
    assert S.malware_reasons({"obfuscation": ["setup.py:2: 'eval(b64)'"], "install_hooks": ["setup.py: cmdclass"]})
    assert not S.is_malware({"obfuscation": ["lib.py:2: 'eval(b64)'"], "install_hooks": ["setup.py: cmdclass"]})
    assert not S.is_malware({"credential_stealer_in_tests": ["tests/t.py:3: 'x'"], "exfiltration_in_tests": ["tests/t.py:4: 'y'"],
                             "crypto_miner_in_tests": ["tests/t.py:5: 'z'"], "trojan_dropper_in_tests": ["tests/t.py:6: 'w'"]})


def test_scale_as_data():
    sc = S.scale()
    assert sc["max"] == 999 and sc["bands"] == {"OVERSOLD": 350, "BULLSHIT": 650} and sc["floors"] == {"malware": 900, "blocklist": 999}
