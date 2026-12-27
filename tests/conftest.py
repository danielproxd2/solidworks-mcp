import asyncio
import json
import os

os.environ["MCP_CAD_USE_MOCK"] = "1"

import pytest

from mcp_cad import server
from mcp_cad.guarded_mcp import RunLimits
from mcp_cad.solidworks import MockSolidWorksClient


@pytest.fixture
def call(monkeypatch):
    """Call a tool the way an MCP client does, on a fresh mock and fresh limits."""
    monkeypatch.setattr(server, "client", MockSolidWorksClient())
    monkeypatch.setattr(server.mcp, "limits", RunLimits())

    def _call(name, **arguments):
        result = asyncio.run(server.mcp.call_tool(name, arguments))
        blocks = result[0] if isinstance(result, tuple) else result
        texts = [json.loads(b.text) for b in blocks if b.type == "text"]
        return texts[0] if len(texts) == 1 else texts

    return _call


@pytest.fixture
def tools():
    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}
