"""docs/shared-rules.md states the real version and sha256 of each rule pack, and the family block fields it lists exist."""
import hashlib
import json
import re
from pathlib import Path

from conftest import ROOT

DOC = (ROOT / "docs" / "shared-rules.md").read_text(encoding="utf-8")
RULES = ROOT / "skills" / "ai-influencer-bullshit-firewall" / "scripts" / "aibf_rules"


def _row(name):
    rows = [ln for ln in DOC.splitlines() if ln.startswith("|") and name in ln.split("|")[1]]
    assert len(rows) == 1, f"{name}: {len(rows)} rows in docs/shared-rules.md"
    return [c.strip().strip("`") for c in rows[0].strip().strip("|").split("|")]


def test_the_table_has_the_real_version_and_hash_of_each_pack():
    for name in ("wrapper-signals.json", "benchmarks.json"):
        cells = _row(name)
        data = (RULES / name).read_bytes()
        assert cells[1].isdigit() and int(cells[1]) == json.loads(data)["version"], name
        assert cells[3] == hashlib.sha256(data).hexdigest(), f"{name}: the hash in docs/shared-rules.md is stale"


def test_the_shared_pack_is_stated_as_identical_to_its_source_and_owned_by_shbf_and_aibf():
    cells = _row("wrapper-signals.json")
    assert cells[2] == cells[3] and re.fullmatch(r"[0-9a-f]{64}", cells[2])
    assert cells[4] == "SHBF and AIBF"


def test_the_family_block_fields_in_the_doc_are_the_ones_the_block_has(aibf):
    F = aibf._sibling("family")
    block = F.family_block({"input": ["x"], "bullshit_level": 300, "verdict": "UNVERIFIABLE", "parts": []})
    documented = set(re.findall(r"^\| `([a-z_, `]+)` \|", DOC.split("## The family block")[1].split("## The sister tool")[0], re.M))
    names = {n for cell in documented for n in re.findall(r"[a-z_]+", cell)}
    assert set(block) <= names | {"schema"}, sorted(set(block) - names)
