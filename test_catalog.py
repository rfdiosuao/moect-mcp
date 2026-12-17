import json
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from analysis import analyze
from catalog import indexed, location, meta, snapshot, ToolError
from mcp_server import create_server, open_snapshot, timestamp
from queries import exact_search
from test_history import make_archive
from wx4.reader import Wx4Data


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "config.json"
        self.root = self.home / "one"
        make_archive(self.root, 4)
        self.point(self.root)
        self.tools = create_server(self.home)._tool_manager
        self.db = self.root / "message_0.db"
        self.table = Wx4Data.msg_table_for("alice")

    def point(self, root, owner="me"):
        self.config.write_text(json.dumps({"library":{"root":str(root),"account_dir":"abc" if owner else "","wxid":owner}}))

    def call(self,name,**kwargs):
        return self.tools.get_tool(name).fn(**kwargs)

    def write(self, *statements):
        with closing(sqlite3.connect(self.db)) as db, db:
            for statement,args in statements:
                db.execute(statement.replace("TABLE_NAME", self.table),args)

    def text(self,text,number=101,sender=1,ts=None):
        self.write(("INSERT INTO TABLE_NAME VALUES(?,?,?, ?,1,?)",
                    (number,number,ts or timestamp("2026-11-01")+number,sender,text)))

    def query(self,q,**kwargs):
        return self.call("search_history",query=q,refresh_first=False,**kwargs)

    def aggregate(self,**kwargs):
        return self.call("analyze_history",refresh_first=False,**kwargs)


class IndexTest(Store):
    def test_differential(self):
        for number,text in enumerate(['Foo，￥15 👨‍👩‍👧', 'İstanbul\nStraße','a b " OR "$',
                                      'x x xx','我在想买一台','我在 想买一台','aa\\aa'],100):
            self.text(text,number)
        for keys in (["P","价格","pri"], ["￥","Foo，","👨‍👩‍👧"],["i̇stanbul","STRASSE",' " OR "$'],
                     ["xx","x x","买一"], ['"','\\','👧','a b','在想'], []):
            report = self.aggregate(keywords=keys)
            with open_snapshot(self.config) as (_,archive):
                expected = analyze(archive,archive.sessions(),keys,None,None,20,0)
            self.assertEqual({k:v for k,v in expected.items() if k!="by_keyword"},
                             {k:report[k] for k in expected if k!="by_keyword"})
            self.assertEqual(report["by_keyword"],expected["by_keyword"])
        self.assertTrue(self.aggregate(keywords=[])["cached"])
        self.assertEqual(len(self.query('价格',category='friend',direction='incoming')["items"]),8)
        self.assertFalse(self.query('价格',direction='outgoing')["items"])

    def test_index_delta_replaces_deleted_records(self):
        first=self.aggregate(keywords=["价格"])
        current=self.home/"new"
        shutil.copytree(self.root,current)
        self.root=current
        self.db=current/self.db.name
        self.point(current)
        second=self.aggregate(keywords=["价格"])
        self.assertEqual(second["index"]["skipped"],16)
        self.assertTrue(second["cached"])
        self.assertNotEqual(first["revision"],second["revision"])
        self.write(("DELETE FROM TABLE_NAME WHERE local_id=2",()),
                   ("UPDATE TABLE_NAME SET message_content='更改' WHERE local_id=1",()))
        self.text('补录',ts=4000)
        result=self.aggregate(keywords=["价格"])
        self.assertEqual([result["index"][k] for k in ("updated","deleted","added")],[1,1,1])
        self.assertEqual(result["matched"],6)
        self.assertFalse(result["cached"])
        self.assertEqual(len(self.query("补录")["items"]),1)
        self.assertEqual(self.aggregate(keywords=["更改"])["matched"],1)
        self.db.unlink()
        self.assertEqual(self.aggregate()["messages"],8)
        self.assertFalse(self.query("更改")["items"])

    def test_scoped_exact_pagination(self):
        cursor = None
        old = None
        seen = set()
        while True:
            page = self.query("Price",cursor=cursor,category="friend",limit=2)
            seen.update(m["message_id"] for m in page["items"])
            cursor = page["next_cursor"]
            if not cursor:
                break
            old = cursor
        self.assertEqual(len(seen),8)
        with self.assertRaises(ToolError):
            self.query("Price",cursor=old,category="group")
        self.text("Price")
        with self.assertRaises(ToolError):
            self.query("Price",cursor=old,category="friend")

    def test_user_switch_rolls_back(self):
        self.aggregate()
        self.text("late insert")
        from catalog import _sync
        def switch(*args):
            changes = _sync(*args)
            self.point(self.root,"other")
            return changes
        with patch("catalog._sync",side_effect=switch),self.assertRaises(ToolError):
            self.aggregate()
        self.point(self.root)
        self.assertEqual(self.aggregate()["index"]["added"],1)

    def test_wal_and_overflow(self):
        self.text("A"*30000 + "old")
        self.assertEqual(self.aggregate(keywords=["old"])["matched"],1)
        self.write(("UPDATE TABLE_NAME SET message_content=? WHERE local_id=101",("A"*30000+"end",)))
        self.assertEqual(self.aggregate(keywords=["old"])["matched"],0)
        with closing(sqlite3.connect(self.db)) as live:
            live.execute("pragma journal_mode=wal")
            live.execute(f"UPDATE {self.table} SET message_content=? WHERE local_id=1", ("还在wal",))
            live.commit()
            self.assertEqual(self.aggregate(keywords=["还在wal"])["matched"],1)
            live.execute(f"UPDATE {self.table} SET message_content=? WHERE local_id=1", ("已更新",))
            live.commit()
            self.assertEqual(self.aggregate(keywords=["还在wal"])["matched"],0)

    def test_disabled_session(self):
        old=self.aggregate()
        self.write(("DROP TABLE TABLE_NAME",()))
        with closing(sqlite3.connect(self.root/"message_1.db")) as db,db:
            db.execute("DROP TABLE "+self.table)
        new=self.aggregate()
        self.assertEqual(new["messages"],old["messages"]//2)
        self.assertEqual(new["sessions_scanned"],1)
        with self.assertRaises(ToolError):
            self.call("customer_profile",session_id="alice")

    def test_stable_backup(self):
        self.point(self.root,"")
        self.assertEqual(self.aggregate()["source"],"backup")
        with self.assertRaises(ToolError):
            self.call("analyze_history")

    def test_bad_query(self):
        for term in ["   ", ""]:
            with self.assertRaises(ToolError):
                self.query(term)
        for args in ({"keywords":["  "]},{"session_ids":[]},{"keywords":["ABC","AbC"]}):
            with self.assertRaises(ToolError):
                self.aggregate(**args)

    def test_semantic_reuses_text_and_updates_after_changes(self):
        import embedding
        if not embedding.readiness()["ready"]:
            self.skipTest("Run smoke.py --prepare to install the model")
        self.text("这款产品要花多少银子？")
        opts = dict(mode="semantic",category="friend",direction="incoming")
        first = self.query("询价",**opts)
        self.assertEqual(first["coverage"]["remaining"],0)
        self.assertEqual(first["coverage"]["encoded_unique"],2)
        self.assertEqual(len(first["items"]),2)
        second = self.query("询价",**opts)
        self.assertEqual(second["coverage"]["encoded_unique"],0)
        self.text("麻烦安排明天发货",number=102)
        self.assertEqual(self.query("交付",**opts)["coverage"]["encoded_unique"],1)


class CustomerTest(Store):
    def setUp(self):
        super().setUp()
        self.write(("INSERT INTO Name2Id VALUES(?)",("me",)))
        self.now=timestamp("2026-11-02")

    def today(self):
        with patch("insights.time.time",return_value=self.now):
            return self.call("follow_up_today",refresh_first=False)

    def test_outgoing_and_stage(self):
        self.text("我想做一个小程序，预算三万左右。")
        self.text("看看我这个方案，预算 50000",102,3)
        p = self.call("customer_profile",session_id="alice")
        self.assertEqual(p["evidence"]["budget"]["value"],"预算三万左右")
        self.assertFalse(p["possible_unanswered"])
        self.assertEqual(self.today()["total"],0)
        self.text("可以发合同吗？",103)
        q=self.today()
        self.assertEqual(q["total"],1)
        self.assertEqual(q["items"][0]["suggested_stage"],"order")
        self.call("update_customer",session_id="alice",revision=q["revision"],stage="paused",note="周五联系")
        self.assertEqual(self.today()["total"],0)
        self.text("你好",104)
        self.assertEqual(self.call("customer_profile",session_id="alice")["note"],"周五联系")
        self.assertEqual(self.today()["total"],0)
        self.point(self.root,"another_account")
        self.assertEqual(self.call("customer_profile",session_id="alice")["note"],"")
        with self.assertRaises(ToolError):
            self.call("update_customer",session_id="alice",revision=q["revision"],note="wrong")

    def test_declined_and_scheduled(self):
        self.text("先报个价，预算1000")
        self.text("不要再联系我了",102)
        self.assertEqual(self.today()["total"],0)
        rev=self.today()["revision"]
        self.call("update_customer",session_id="alice",revision=rev,stage="negotiating",follow_at="2026-11-03")
        self.assertEqual(self.today()["total"],0)
        self.now += 86400
        self.assertEqual(self.today()["total"],1)
        self.call("update_customer",session_id="alice",revision=rev,stage="won")
        self.assertEqual(self.today()["total"],0)

    def test_promise(self):
        self.text("稍后给你报价",sender=3)
        self.assertEqual(self.today()["total"],1)
        self.text("这是报价单",number=102,sender=3)
        self.assertEqual(self.today()["total"],0)

    def test_ack_after_reply_does_not_reopen(self):
        self.text("请问多少钱？")
        self.text("500元",102,3)
        self.text("好的，谢谢！",103)
        self.assertEqual(self.today()["total"],0)
        self.text("什么时候能交付？",104)
        self.assertEqual(self.today()["total"],1)

    def test_attachments_integrated(self):
        self.write(("UPDATE TABLE_NAME SET local_type=34 WHERE local_id=1",()))
        self.assertFalse(self.query("照片文字")["items"])
        with patch("media.MediaReader.recognize",return_value=dict(
                status="ok",text="照片文字",engine="unit",reason="")):
            r=self.call("analyze_media",kind="voice",limit=1)
            self.assertEqual(r["results"],{"ok":1})
            self.assertEqual(self.call("analyze_media",kind="voice")["processed"],0)
        self.assertEqual(self.query("照片文字")["items"][0]["source"],"asr")
        self.assertEqual(self.aggregate(keywords=["照片文字"])["matched"],1)
        self.assertEqual(self.call("customer_profile",session_id="alice")["evidence"]["media"]["source"],"asr")
