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
