"""Verify the installed stdio entry point without reading chats or starting collection."""
import asyncio
import json
import hashlib
import sqlite3
import tempfile
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TOOLS = {"list_conversations", "read_messages", "read_updates", "set_sync",
         "sync_status", "history_status", "analyze_history", "refresh_history",
         "sync_index","search_history","customer_profile","update_customer",
         "follow_up_today","index_status","analyze_media"}


async def check(home):
    # A real stdio call catches Windows native imports blocking after the
    # SDK reader starts. Never inspect the operator's archive in this check.
    root = home / "example"
    root.mkdir()
    (home / "config.json").write_text(json.dumps({"library":{"root":str(root)}}), encoding="utf8")
    db = sqlite3.connect(root / "message_0.db")
    try:
        table = "Msg_" + hashlib.md5(b"sample").hexdigest()
        db.execute("CREATE TABLE Name2Id(user_name TEXT)")
        db.execute("INSERT INTO Name2Id VALUES('sample')")
        db.execute(f"CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, local_type INT, create_time INT, message_content TEXT)")
        db.execute(f"INSERT INTO {table} VALUES(1,1,1234567890,'请问怎么收费')")
        db.commit()
    finally:
        db.close()
    server = StdioServerParameters(command=sys.executable,
                                  args=["-B", str(Path(__file__).with_name("mcp_server.py")), "--data-dir",str(home)])
    async with stdio_client(server) as streams, ClientSession(*streams) as client:
        await client.initialize()
        names = {item.name for item in (await client.list_tools()).tools}
        if names != TOOLS:
            raise RuntimeError(f"Unexpected MCP tool set: {names}")
        import embedding
        for mode in (["exact","semantic"] if embedding.readiness()["ready"] else ["exact"]):
            r = await client.call_tool("search_history", {"query":"收费","mode":mode,"refresh_first":False})
            if r.isError or not r.structuredContent or len(r.structuredContent["items"]) != 1:
                raise RuntimeError(f"Failed {mode} search on a synthetic snapshot")
        print(f"Moect MCP ready: {len(names)} tools")


if __name__ == "__main__":
    if sys.argv[1:] == ["--prepare"]:
        import embedding
        import media
        if not embedding.prepare_models()["ready"]:
            raise RuntimeError("Semantic model not ready")
        status = media.prepare_models()
        if not status["voice"]["ready"]:
            raise RuntimeError("Voice model not ready")
        print("Local models ready. Windows OCR languages:", status["image"]["languages"])
    else:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(asyncio.wait_for(check(Path(tmp)), timeout=50))
