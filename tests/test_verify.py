"""Verify step (source independence and citation check), offline: the cases are built from in-memory texts."""
import importlib.util
import sys

from conftest import ROOT

TOOL = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts" / "aibf_verify.py"
spec = importlib.util.spec_from_file_location("aibf_verify_under_test", TOOL)
v = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = v  # dataclasses resolve their module through sys.modules
spec.loader.exec_module(v)


def test_selftest():
    assert v.selftest() == 0


def test_syndicated_copies_are_one_origin():
    body = " ".join(f"word{i}" for i in range(80))
    a = v.Source("https://one.example/story", text="Intro. " + body)
    b = v.Source("https://two.example/copy", text=body + " Outro.")
    c = v.Source("https://three.example/own", text="Our own measurement found something else entirely here.")
    groups = sorted(sorted(g["members"]) for g in v.independence([a, b, c]))
    assert groups == [[0, 1], [2]]


def test_missing_number_is_not_supported():
    s = v.Source("https://x.example/post", text="The model has 6.8 trillion parameters according to the counter.")
    r = v.support("The model has 14 trillion parameters", s)
    assert r["verdict"] != "supported" and r["numbers_missing"] == ["14T"]
