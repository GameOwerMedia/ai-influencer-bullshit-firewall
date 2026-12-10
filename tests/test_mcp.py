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


def test_mcp_lists_one_tool_check_post(aibf):
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            tools = await c.list_tools()
            return [t.name for t in tools.tools]

    assert asyncio.run(go()) == ["check_post"]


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


def test_check_post_offline_text(aibf):
    out = M.check_post(text="Comment AI and I will DM you the link.", offline=True)
    assert "report" in out and "markdown" in out
    assert out["report"].get("executed") is not True


# ------------------------------------------------------------------ audit L9: stealth and cross-examination are the operator's switches

def test_tool_schema_has_no_stealth_or_cross_exam_argument(aibf):
    from mcp.client import Client

    async def go():
        async with Client(M.build_server()) as c:
            return (await c.list_tools()).tools[0]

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
