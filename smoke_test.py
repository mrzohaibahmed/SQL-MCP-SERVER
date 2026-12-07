"""Start server.py over stdio, list its tools and call get_database_info.

Uses the same configuration Claude Desktop would (.env next to server.py, or
environment variables), so it is a quick way to check a setup:

    python smoke_test.py
    python smoke_test.py "SELECT COUNT(*) FROM orders"   # also run one query
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent


async def main(sql: str | None) -> int:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env=dict(os.environ),
        cwd=str(ROOT),
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        print(f"Server exposes {len(tools.tools)} tools:")
        for tool in tools.tools:
            first_line = (tool.description or "").strip().splitlines()[0]
            print(f"  - {tool.name}: {first_line}")

        calls = [("get_database_info", {})]
        if sql:
            calls.append(("run_query", {"sql": sql}))
        failed = False
        for name, args in calls:
            result = await client.call_tool(name, args)
            print(f"\n{name}{' (ERROR)' if result.is_error else ''}:")
            if result.structured_content is not None and not result.is_error:
                print(json.dumps(result.structured_content, indent=2, ensure_ascii=False))
            else:
                print(result.content[0].text)
            failed = failed or bool(result.is_error)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(anyio.run(main, sys.argv[1] if len(sys.argv) > 1 else None))
