"""One version and one date everywhere, no link to a tag that does not exist, and the test count the README states."""
import json
import re
import subprocess
import sys

import tomllib

from conftest import ROOT, aibf_module


def _version_sources() -> dict:
    out = {
        "pyproject.toml": tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"],
        "plugin.json": json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"],
        "aibf.__version__": aibf_module.__version__,
    }
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    out["marketplace.json metadata"] = market["metadata"]["version"]
    for i, p in enumerate(market["plugins"]):
        out[f"marketplace.json plugin {i}"] = p["version"]
    cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    out["CITATION.cff"] = re.search(r'^version:\s*"?([^"\n]+)"?', cff, re.M).group(1)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    out["README badge"] = re.search(r'alt="Version ([^"]+)"', readme).group(1)
    return out


def test_one_version_everywhere():
    found = _version_sources()
    assert len(set(found.values())) == 1, found


def test_changelog_top_entry_matches_version_and_citation_date():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    top = re.search(r"^## \[([^\]]+)\] - (\d{4}-\d{2}-\d{2})", changelog, re.M)
    assert top, "no released section at the top of CHANGELOG.md"
    version = next(iter(set(_version_sources().values())))
    assert top.group(1) == version
    cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    assert re.search(r'^date-released:\s*"?' + top.group(2) + r'"?\s*$', cff, re.M)


def test_changelog_has_no_links_to_tags_or_releases_that_do_not_exist():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "releases/tag/" not in changelog and "/compare/v" not in changelog
    assert "[Unreleased]" not in changelog, "nothing was released yet: no [Unreleased] section with breaking changes"


def test_readme_states_the_real_number_of_tests_and_modules():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    m = re.search(r"The suite has (\d+) collected tests in (\d+) modules", readme)
    assert m, "README no longer states the size of the suite"
    r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                       capture_output=True, text=True, timeout=300)
    n = re.search(r"(\d+) tests? collected", r.stdout)
    assert n, r.stdout[-500:] + r.stderr[-500:]
    modules = len(list((ROOT / "tests").rglob("test_*.py")))
    assert (int(m.group(1)), int(m.group(2))) == (int(n.group(1)), modules), (m.groups(), n.group(1), modules)
