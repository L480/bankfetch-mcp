import asyncio
import json
import sys
from contextlib import closing
from datetime import date

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from bankfetch import __version__, cli, db, demo, mcp_server

TOOLS = {
    "list_accounts",
    "search_transactions",
    "summarize",
    "query",
    "categorization_list_rules",
    "categorization_test_rule",
    "categorization_unassigned",
}


@pytest.fixture
def demo_dir(tmp_path):
    with closing(db.connect(tmp_path)) as conn:
        demo.build(conn, date.today(), demo.DEFAULT_SEED)
    return tmp_path


async def _session(out_dir):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bankfetch.cli", "mcp", "--stdio", "--output-dir", str(out_dir)],
        env={"PATH": "", "BANKFETCH_MCP_TOKEN": ""},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.server_info.version == __version__
        tools = {t.name for t in (await session.list_tools()).tools}
        result = await session.call_tool("list_accounts", {})
        return tools, result


def test_stdio_subprocess_lists_tools_and_accounts(demo_dir):
    tools, result = asyncio.run(_session(demo_dir))
    assert tools == TOOLS
    payload = result.structured_content or json.loads(result.content[0].text)
    ids = {a["id"] for a in payload["accounts"]}
    assert "c24/giro-0042" in ids and len(ids) == 7
    descs = {a["id"]: a["description"] for a in payload["accounts"]}
    assert descs["c24/pocket-household"].startswith("Shared household")


def test_stdio_needs_no_token(demo_dir, monkeypatch):
    called = {}
    monkeypatch.delenv("BANKFETCH_MCP_TOKEN", raising=False)
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda d, r=None: called.update(dir=d, rules=r))
    assert cli.main(["mcp", "--stdio", "--output-dir", str(demo_dir)]) == 0
    assert called["dir"] == str(demo_dir)


def test_http_mode_still_requires_token(demo_dir, monkeypatch):
    monkeypatch.delenv("BANKFETCH_MCP_TOKEN", raising=False)
    assert cli.main(["mcp", "--output-dir", str(demo_dir)]) == 2
