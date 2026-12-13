import json
import sys
from pathlib import Path

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def probe(url: str, token_path: str, text: str) -> None:
    async with httpx2.AsyncClient(timeout=30, follow_redirects=False) as http:
        anonymous = await http.get(url)
        if anonymous.status_code != 401:
            raise RuntimeError(f"expected 401 without bearer, got {anonymous.status_code}")
        http.headers["X-Knowledge-Probe"] = "1"
        http.headers["Authorization"] = "Bearer " + Path(token_path).read_text().strip()
        async with streamable_http_client(url, http_client=http) as streams, ClientSession(*streams) as mcp:
            await mcp.initialize()
            tools = {t.name for t in (await mcp.list_tools()).tools}
            if not {"read", "search", "status", "resolve_target"} <= tools:
                raise RuntimeError("missing MCP tools")
            status = await mcp.call_tool("status", {})
            search = await mcp.call_tool("search", {"text": text, "limit": 1})
            if status.is_error or search.is_error:
                raise RuntimeError("read-only MCP call failed")
            stats = json.loads(status.structured_content["result"])
            if not stats["notes"] or not json.loads(search.structured_content["result"])["results"]:
                raise RuntimeError("empty index or no search result")
            writer = "enabled" if "drafts" in stats else "disabled"
            print(f"401 anonymous; {len(tools)} tools; {stats['notes']} notes; search OK; writer {writer}")


if __name__ == "__main__":
    anyio.run(probe, *sys.argv[1:])
