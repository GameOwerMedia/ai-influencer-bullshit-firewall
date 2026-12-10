import json

from conftest import EXAMPLES


def test_bait_phrases(aibf):
    s = aibf.signals('Comment "MOTION" and I\'ll send you the full guide. Link in bio! It is in your DMs.')
    # Matches do not overlap: "I'll send you the" counts once.
    assert s["bait"] == sorted({'Comment "MOTION', "I'll send", "full guide", "Link in bio", "in your DMs"})
    assert aibf.signals("we send you the link")["bait"] == ["send you the"]


def test_code_word_must_be_upper_case(aibf):
    s = aibf.signals("Leave a comment below and type here if you agree. First comment 11 years later.")
    assert s["bait"] == []


def test_type_and_follow_bait(aibf):
    s = aibf.signals("Type AGENT to get it. Follow @acme.studio for part 2.")
    assert "Type AGENT" in s["bait"]
    assert "Follow @acme.studio for" in s["bait"]


def test_extra_bait_patterns_from_argument(aibf):
    s = aibf.signals("Kommentiere KIT", extra_bait=[r"(?i:kommentiere)\s+[A-Z0-9]{2,}"])
    assert s["bait"] == ["Kommentiere KIT"]


def test_extra_bait_patterns_from_config(aibf, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "config.json").write_text(json.dumps({"bait_patterns": [r"(?i:comenta)\s+[A-Z0-9]{2,}"]}),
                                       encoding="utf-8")
    assert aibf.signals("comenta GUIA")["bait"] == ["comenta GUIA"]


def test_github_links_and_owner_repo_candidates(aibf):
    s = aibf.signals("Repo: https://github.com/acme-fictional/acme-motion-demo.git and also acme-fictional/motion-core, "
                     "see example.com/page, 2026/report, and github.com/acme-fictional/acme-motion-demo again")
    assert s["github"] == ["acme-fictional/acme-motion-demo"]
    assert "acme-fictional/motion-core" in s["owner_repo_candidates"]
    # Already a GitHub link, a domain path, a numeric owner: none of them are candidates.
    assert "acme-fictional/acme-motion-demo" not in s["owner_repo_candidates"]
    assert not any(c.startswith(("com/", "2026/")) for c in s["owner_repo_candidates"])


def test_install_commands(aibf):
    s = aibf.signals("Run npx -y acme-motion-demo@latest init, or pip install acme-ocr, npm i @acme/tool, "
                     "uvx acme-cli, brew install acme, cargo install acme-rs")
    assert s["installs"] == sorted(["acme-motion-demo@latest", "acme-ocr", "@acme/tool", "acme-cli", "acme", "acme-rs"])


def test_handles_hashtags_urls(aibf):
    s = aibf.signals("by @acme.studio and @Second_Acct #ClaudeCode #claudecode "
                     "https://example.com/a?x=1. https://www.instagram.com/explore/tags/ai/ mail me@example.com")
    assert s["handles"] == ["Second_Acct", "acme.studio"]
    assert s["hashtags"] == ["claudecode"]
    assert s["urls"] == ["https://example.com/a?x=1"]


def test_sample_post(aibf):
    s = aibf.signals((EXAMPLES / "sample-post.txt").read_text(encoding="utf-8"))
    assert s["github"] == ["acme-fictional/acme-motion-demo"]
    assert s["owner_repo_candidates"] == ["acme-fictional/motion-core"]
    assert s["installs"] == ["acme-motion-demo@latest"]
    assert 'Comment "MOTION' in s["bait"]
    assert s["handles"] == ["acme.studio"]
