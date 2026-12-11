"""MCP server: tool listing and check_post, offline with pasted text. Skipped when the optional SDK is missing."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from conftest import SCRIPT

pytest.importorskip("mcp")

SCRIPTS = SCRIPT.parent


def _load():
    if "aibf_mcp" in sys.modules:
        return sys.modules["aibf_mcp"]
    spec = importlib.util.spec_from_file_location("aibf_mcp", SCRIPTS / "aibf_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aibf_mcp"] = mod
    spec.loader.exec_module(mod)
    return mod


M = _load()


def _result_dict(res):
    if getattr(res, "structured_content", None):
        return res.structured_content
    return json.loads(res.content[0].text)


EXPECTED_TOOLS = ["benchmarks", "check_post", "gate_check", "read_public", "research_add_text", "research_evidence", "research_fetch",
                  "research_gaps", "research_init", "research_plan", "research_read", "research_results", "research_status", "wrapper"]


def test_mcp_lists_the_check_the_research_steps_the_gate_and_the_readers(aibf):
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            tools = await c.list_tools()
            return [t.name for t in tools.tools]

    assert sorted(asyncio.run(go())) == EXPECTED_TOOLS


def test_mcp_check_post_returns_json_and_markdown(aibf, capsys):
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            return await c.call_tool("check_post", {"text": "Comment AI and I will DM you the link. https://github.com/psf/requests"})

    res = asyncio.run(go())
    data = _result_dict(res)
    assert "report" in data and "markdown" in data
    assert "BULLSHIT LEVEL" in data["markdown"]


def test_check_post_needs_input_and_valid_browser(aibf):
    assert "error" in M.check_post()
    assert "error" in M.check_post(text="x", browser="nope")


def test_check_post_refuses_a_local_file_path_in_url_or_text(aibf, tmp_path):
    f = tmp_path / "shot.png"
    f.write_bytes(b"not really a picture")
    for kw in ({"url": str(f)}, {"text": str(f)}, {"url": str(f).replace("\\", "/"), "offline": True}):
        r = M.check_post(**kw)
        assert "not a local file path" in r.get("error", ""), kw
        assert "report" not in r
    ok = M.check_post(text="A post that mentions shot.png in its words", offline=True)
    assert "error" not in ok


def test_check_post_offline_text(aibf):
    out = M.check_post(text="Comment AI and I will DM you the link.", offline=True)
    assert "report" in out and "markdown" in out
    assert out["report"].get("executed") is not True


# ------------------------------------------------------------------ audit L9: stealth and cross-examination are the operator's switches

def test_tool_schema_has_no_stealth_or_cross_exam_argument(aibf):
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            return next(t for t in (await c.list_tools()).tools if t.name == "check_post")

    props = set(asyncio.run(go()).input_schema["properties"])
    assert props == {"url", "text", "browser"}, props


def test_the_calling_model_cannot_switch_on_stealth_or_cross_exam(aibf, monkeypatch):
    from mcp.client import Client
    seen = {}
    T = M._load("aibf_trace")
    monkeypatch.setattr(T, "pipeline", lambda inputs, **kw: seen.update(kw) or {"bullshit_level": 0, "verdict": "x", "parts": []})
    monkeypatch.setattr(T, "render_markdown", lambda r: "md")
    monkeypatch.delenv("AIBF_MCP_CROSS_EXAM", raising=False)

    async def go(args):
        async with Client(M.build_server()) as c:
            return await c.call_tool("check_post", args)

    asyncio.run(go({"text": "x", "stealth": True, "cross_exam": True}))
    assert seen["stealth"] is False and seen["cross_exam"] is None
    monkeypatch.setenv("AIBF_MCP_CROSS_EXAM", "1")
    asyncio.run(go({"text": "x"}))
    assert seen["cross_exam"] == "auto"


def test_missing_sdk_message_does_not_point_at_an_unpublished_package(monkeypatch):
    """`aibf` is not on PyPI, so the hint must not tell people to pip install a name from the registry."""
    monkeypatch.setitem(sys.modules, "mcp.server", None)   # makes "from mcp.server import MCPServer" raise ImportError
    with pytest.raises(SystemExit) as e:
        M.build_server()
    msg = str(e.value)
    assert 'aibf[mcp]' not in msg and '.[mcp]' in msg and "clone" in msg
    from conftest import ROOT
    for f in (SCRIPTS / "aibf.py", SCRIPTS / "aibf_mcp.py", ROOT / "skills" / "ai-influencer-bullshit-firewall" / "SKILL.md",
              ROOT / "CHANGELOG.md", ROOT / "README.md", ROOT / "AGENTS.md"):
        assert 'aibf[mcp]' not in f.read_text(encoding="utf-8"), f


# ------------------------------------------------------------------ phase 2: research steps, gate and readers over MCP

def _tools():
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            return (await c.list_tools()).tools
    return asyncio.run(go())


def test_mcp_has_no_username_check_no_third_party_flag_and_no_path_argument(aibf):
    tools = _tools()
    names = {t.name for t in tools}
    assert not any(k in n for n in names for k in ("handle", "username", "account", "sherlock", "youtube", "reddit"))
    banned = {"acknowledge_opt_in", "acknowledge", "purpose", "allow_third_party", "third_party", "via", "yt_dlp", "ytdlp", "tool",
              "tool_path", "path", "file", "report_file", "text_file", "plan_file", "items_file", "out", "out_report", "http_get", "judges",
              "cross_exam", "env", "stealth"}
    for t in tools:
        props = set(t.input_schema.get("properties", {}))
        assert not props & banned, (t.name, props & banned)
        assert not any(p.endswith(("_path", "_file", "_dir")) for p in props), (t.name, props)


def test_run_names_are_names_not_paths(aibf):
    for bad in ("../x", "a/b", "C:/x", "/etc", "", "x" * 80, "-x", ".hidden"):
        out = M.research_step("status", bad)
        assert "error" in out and "name" in out["error"], bad
    assert "error" in M.gate_check("../x", "A sentence here.")


def test_research_over_mcp_end_to_end_and_the_gate(aibf):
    page = ("The Harbor Bridge in Marlowe Bay opened on 12 March 2024 after four years of building. "
            "The city council said the ferry service would continue to run during the summer months. ") * 3
    assert M.research_step("init", "mcp-run", question="When did the Harbor Bridge open?")["exit_code"] == 0
    added = M.research_step("add_text", "mcp-run", url="https://news.example.com/bridge", text=page)
    assert added["exit_code"] == 0 and added["result"]["source"] == "S1" and added["result"]["origin"] == "agent-supplied"
    ev = M.research_step("evidence", "mcp-run", items=[{"source": "S1", "claim": "opening",
                                                       "span": "The Harbor Bridge in Marlowe Bay opened on 12 March 2024"}])
    assert ev["exit_code"] == 0 and ev["result"]["accepted"]
    rej = M.research_step("evidence", "mcp-run", items=[{"source": "S1", "claim": "x", "span": "it opened in May 1999 without a ceremony"}])
    assert rej["exit_code"] == 1 and rej["result"]["rejected"]
    g = M.gate_check("mcp-run", "The Harbor Bridge in Marlowe Bay opened on 12 March 2024. [S1:e1]\n\nThe bridge carried 9,000 vehicles a day in 2025.\n")
    labels = g["result"]["header"]["labels"]
    assert g["exit_code"] == 0 and labels["UNSUPPORTED"] == 1 and "UNSUPPORTED" in g["result"]["gated_report"]
    s = M.gate_check("mcp-run", "The bridge carried 9,000 vehicles a day in 2025.\n", strict=True)
    assert s["result"]["header"]["removed"] == 1
    assert M.research_step("read", "mcp-run", source="S1")["result"]["block"].rstrip().endswith("<<<END DATA source=S1>>>")


def test_research_fetch_and_read_public_go_through_the_guard(aibf):
    M.research_step("init", "g-run", question="q?")
    out = M.research_step("fetch", "g-run", urls=["http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data/"])
    assert out["exit_code"] == 1 and all("refused" in f for f in out["result"]["fetched"])
    r = M.read_public("web", "http://169.254.169.254/latest/meta-data/")
    assert r["exit_code"] == 1 and "REFUSED_BY_GUARD" in json.dumps(r["result"])


def test_read_public_refuses_other_kinds_and_option_lookalikes(aibf):
    assert "error" in M.read_public("youtube", "https://example.com/v")
    assert "error" in M.read_public("reddit", "x")
    assert "error" in M.read_public("web", "--allow-third-party")
    assert "error" in M.read_public("github", "psf/requests", action="delete")
    assert "error" in M.research_step("fetch", "g-run2", urls=["file:///etc/passwd"])
    assert "error" in M.research_step("init", "g-run3", question="--run=/tmp/x")


def test_research_fetch_over_mcp_has_no_switch_to_skip_robots_txt(aibf, monkeypatch):
    from mcp.client import Client

    async def schema():
        async with Client(M.build_server()) as c:
            tools = await c.list_tools()
            return next(t for t in tools.tools if t.name == "research_fetch").input_schema

    props = set(asyncio.run(schema())["properties"])
    assert props == {"run", "urls", "subq", "kind"}, props

    seen = []
    monkeypatch.setattr(M, "_command", lambda argv: seen.append(list(argv)) or {"exit_code": 0, "result": {}, "error": ""})
    M.research_step("fetch", "r-run", urls=["https://a.example/x"], subq="--ignore-robots", ignore_robots=True, respect_robots=False)
    argv = seen[0]
    assert "--ignore-robots" not in argv and not any(a.startswith("--ignore") for a in argv)
    assert "--subq=--ignore-robots" in argv                  # a value that looks like the switch is one argument of --subq
    from aibf_research import build_parser
    ns = build_parser().parse_args(argv[1:])
    assert ns.ignore_robots is False


def test_gate_check_over_mcp_has_the_strict_untagged_boolean_and_passes_it_through(aibf, monkeypatch):
    from mcp.client import Client

    async def schema():
        async with Client(M.build_server()) as c:
            tools = await c.list_tools()
            return next(t for t in tools.tools if t.name == "gate_check").input_schema

    props = asyncio.run(schema())["properties"]
    assert props["strict_untagged"]["type"] == "boolean" and props["strict_untagged"]["default"] is False
    seen = []
    monkeypatch.setattr(M, "_command", lambda argv: seen.append(list(argv)) or {"exit_code": 0, "result": {}, "error": ""})
    M.research_step("init", "gc-run", question="q?")
    M.gate_check("gc-run", "The company went bankrupt.\n")
    M.gate_check("gc-run", "The company went bankrupt.\n", strict_untagged=True)
    assert "--strict-untagged" not in seen[-2] and "--strict-untagged" in seen[-1]


# ------------------------------------------------------------------ a local path is refused whatever its length

def _long_file(tmp_path, length: int):
    """A real file whose path is longer than ``length``, or None where the system cannot make one."""
    import os
    p = str(tmp_path)
    while len(p) < length:
        p = os.path.join(p, "d" * 60)
    try:
        os.makedirs(p)
        f = os.path.join(p, "shot.png")
        Path(f).write_bytes(b"not really a picture")
    except OSError:
        return None
    return f if Path(f).is_file() else None


def test_check_post_refuses_a_real_file_with_a_very_long_path(aibf, tmp_path):
    f = _long_file(tmp_path, 1100)
    if f is None:
        pytest.skip("this system cannot make a path of that length")
    assert len(f) > 1024
    for kw in ({"url": f}, {"text": f}):
        assert "not a local file path" in M.check_post(**kw).get("error", ""), kw


def test_a_path_of_any_length_that_cannot_be_looked_up_counts_as_a_path(monkeypatch):
    import errno

    class FakePath:
        outcome = True

        def __init__(self, s):
            self.s = s

        def is_file(self):
            if isinstance(FakePath.outcome, BaseException):
                raise FakePath.outcome
            return FakePath.outcome

    monkeypatch.setattr(M, "Path", FakePath)
    long_name = "/srv/" + "d/" * 2000 + "shot.png"
    assert M._names_a_local_file(long_name) is True                        # no length short cut before the lookup
    FakePath.outcome = False
    assert M._names_a_local_file(long_name) is False
    FakePath.outcome = PermissionError(errno.EACCES, "denied")
    assert M._names_a_local_file(long_name) is True                        # cannot tell: refused
    FakePath.outcome = ValueError("embedded null byte")
    assert M._names_a_local_file(long_name) is True
    FakePath.outcome = OSError(errno.ENAMETOOLONG, "name too long")
    assert M._names_a_local_file("word " * 2000) is False                  # a name no system can hold is no file: long pasted text passes
    assert M._names_a_local_file("a\x00b") is True


def test_a_post_link_and_a_multi_line_text_are_never_taken_for_a_path():
    assert M._names_a_local_file("https://example.com/" + "a" * 3000) is False
    assert M._names_a_local_file("a post\nwith two lines") is False
