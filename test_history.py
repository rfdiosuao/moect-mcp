import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
import zstandard

from mcp_server import create_server, timestamp, ToolError, open_snapshot
from refresh import refresh, snapshot
from wx4.reader import Wx4Data


def make_archive(root, n=3):
    root.mkdir()
    base = timestamp("2026-01-01")
    for shard in (0, 1):
        with closing(sqlite3.connect(root / f"message_{shard}.db")) as db, db:
            db.execute("CREATE TABLE Name2Id(user_name TEXT)")
            db.executemany("INSERT INTO Name2Id VALUES(?)", [("alice",), ("room@chatroom",)])
            for user in ("alice", "room@chatroom"):
                table = Wx4Data.msg_table_for(user)
                db.execute(f"CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, server_id INT, "
                           "create_time INT, real_sender_id INT, local_type INT, message_content BLOB)")
                message = "Price price 价格" if user == "alice" else "alice:\nPrice"
                packed = zstandard.ZstdCompressor().compress(message.encode())
                db.executemany(f"INSERT INTO {table} VALUES(?,?,?,1,1,?)",
                               ((i, 10**16 + i + shard*n, base+i-1, packed if i%2 else message)
                                for i in range(n)))


class HistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cfg = self.home / "config.json"
        make_archive(self.home / "one")
        self.select("one")
        self.tools = create_server(self.home)._tool_manager

    def select(self, root, account="user"):
        self.cfg.write_text(json.dumps({"library":dict(root=str(self.home / root),
                             wxid=account, account_dir=account)}), "utf8")

    def call(self, name, **kwargs):
        return self.tools.get_tool(name).fn(**kwargs)

    def test_counts(self):
        report = self.call("analyze_history", refresh_first=False, start="2026-01-01",
                           end="2026-01-01", keywords=["price","价格","alice"], samples=1, top=1)
        self.assertEqual(report["messages"], 8)
        self.assertEqual(report["matched"], 8)
        self.assertEqual(report["by_keyword"], {"price":8, "价格":4, "alice":0})
        self.assertEqual(report["omitted"], 1)
        self.assertEqual(len(report["top_sessions"][0]["samples"]), 1)
        plain = self.call("analyze_history", refresh_first=False, category="friend")
        self.assertEqual(plain["matched"], 6)
        with self.assertRaises(ToolError):
            self.call("analyze_history", refresh_first=False, session_ids=["missing"])

    def test_paging_and_revision(self):
        args = dict(session_id="alice", limit=1)
        ids = set()
        for _ in range(6):
            page = self.call("read_messages", **args)
            ids.add(page["messages"][0]["message_id"])
            args["cursor"] = page["next_cursor"]
        self.assertEqual(len(ids),6)
        self.assertIsNone(args["cursor"])
        make_archive(self.home / "two", 1)
        self.select("two")
        with self.assertRaises(ToolError):
            self.call("list_conversations", revision=page["revision"])

    def test_fresh_only(self):
        make_archive(self.home / "two", 1)
        with patch("refresh.wx.run_script") as invoke:
            invoke.side_effect = lambda *_: (self.select("two"), type("Done",(),{"returncode":0}))[1]
            result = self.call("analyze_history")
            self.assertEqual(result["messages"],4)
            invoke.assert_called_once()
        with patch("refresh.wx.run_script") as invoke:
            invoke.return_value.returncode = 12
            with self.assertRaises(ToolError):
                self.call("analyze_history")
        with patch("refresh.wx.run_script") as invoke:
            invoke.return_value.returncode = 0
            with self.assertRaises(ToolError):
                refresh(self.cfg, timeout=0)
        with self.assertRaises(ToolError):
            with open_snapshot(self.cfg):
                self.select("one")

    def test_switch_and_backup(self):
        with patch("refresh.wx.run_script") as invoke:
            invoke.side_effect = lambda *_: (self.select("one","other"),type("Done",(),{"returncode":0}))[1]
            with self.assertRaises(ToolError):
                refresh(self.cfg)
        self.select("one", "")
        with self.assertRaises(ToolError):
            refresh(self.cfg)
        self.assertTrue(snapshot(self.cfg)["revision"])

    def test_restricted(self):
        server = create_server(self.home, frozenset(["alice"]))
        self.assertEqual({t.name for t in server._tool_manager.list_tools()}, {"read_messages","list_conversations"})
