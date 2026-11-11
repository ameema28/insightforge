"""
Protocol-level MCP test: a real `mcp` client talks JSON-RPC over stdio to
`python -m mcp_server.server` in a subprocess (initialize, list tools, call
one tool). The agents themselves do not use MCP.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = {"data_quality_report_tool", "analyze_csv_tool", "generate_chart_tool"}


async def _round_trip(file_path: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server.server"],
        cwd=str(PROJECT_ROOT),
        # A minimal environment: no API keys, no bytecode files.
        env={"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1",
             "PYTHONPATH": str(PROJECT_ROOT), "MPLCONFIGDIR": tempfile.gettempdir()},
    )
    with tempfile.TemporaryFile("w+") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                tools = await session.list_tools()
                result = await session.call_tool(
                    "data_quality_report_tool", {"file_path": file_path})
    return init, tools, result


def test_mcp_stdio_round_trip(sample_csv):
    init, tools, result = asyncio.run(asyncio.wait_for(_round_trip(sample_csv), timeout=60))
    assert init.serverInfo.name == "insightforge-mcp"
    assert {t.name for t in tools.tools} == EXPECTED_TOOLS
    assert not result.isError
    text = "".join(c.text for c in result.content if getattr(c, "type", "") == "text")
    assert "DATA QUALITY SCORE: 94.0/100" in text
    assert str(PROJECT_ROOT) not in text  # file name only, never the server folder
