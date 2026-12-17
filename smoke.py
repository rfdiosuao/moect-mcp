"""Verify the installed stdio entry point without reading chats or starting collection."""
import asyncio
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TOOLS = {"list_conversations", "read_messages", "read_updates", "set_sync",
         "sync_status", "history_status", "analyze_history", "refresh_history"}


async def check():
    server = StdioServerParameters(command=sys.executable,
                                  args=["-B", str(Path(__file__).with_name("mcp_server.py"))])
    async with stdio_client(server) as streams, ClientSession(*streams) as client:
        await client.initialize()
        names = {item.name for item in (await client.list_tools()).tools}
        if names != TOOLS:
            raise RuntimeError(f"Unexpected MCP tool set: {names}")
        print(f"Moect MCP ready: {len(names)} tools")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(check(), timeout=40))
