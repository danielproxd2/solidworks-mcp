import asyncio
import json
import os

os.environ["SOLIDWORKS_HARNESS_USE_MOCK"] = "1"

import pytest

from solidworks_harness import server
from solidworks_harness.guarded_mcp import RunLimits
from solidworks_harness.solidworks import MockSolidWorksClient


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
