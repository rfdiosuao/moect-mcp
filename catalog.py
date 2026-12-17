"""Account-scoped derived data. Source databases are opened read-only.

A writer publishes the message index, full-text changes and derived summaries
in one transaction. Readers pin a single revision. Never infer an account from
a display name, or reuse a backup's cache for a different source.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import marshal
import os
from pathlib import Path
import sqlite3
import time
import uuid

from mcp.server.fastmcp.exceptions import ToolError

from core.data import Archive, message_projection
from core.paths import app_data_root
from delta import blocks, reusable_groups, intervals
from refresh import snapshot
from wx4.reader import decode_content, normalize_local_type

SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE sessions(
    session_id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
    last_time INTEGER NOT NULL, sort_time INTEGER NOT NULL, pos INTEGER NOT NULL,
    total INTEGER NOT NULL DEFAULT 0);
CREATE TABLE sources(
    shard TEXT, session_id TEXT, context BLOB, segments TEXT,
    PRIMARY KEY(shard,session_id));
CREATE TABLE messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL, shard TEXT NOT NULL, local_id INTEGER NOT NULL,
    digest BLOB NOT NULL, message_id TEXT NOT NULL, ts INTEGER NOT NULL,
    kind TEXT NOT NULL, sender_id TEXT NOT NULL, sender TEXT NOT NULL, direction TEXT NOT NULL,
    body TEXT NOT NULL, extra TEXT NOT NULL DEFAULT '', media_status TEXT, engine TEXT,
    reason TEXT, vector_key BLOB, attempted INTEGER, UNIQUE(session_id,shard,local_id));
CREATE INDEX by_chat ON messages(session_id,ts DESC,shard DESC,local_id DESC);
CREATE INDEX by_time ON messages(ts DESC,id DESC);
CREATE INDEX by_kind ON messages(kind,media_status,ts DESC) WHERE kind IN ('voice','image');
CREATE INDEX by_vector ON messages(vector_key) WHERE vector_key IS NOT NULL;
CREATE VIRTUAL TABLE hits USING fts5(tokens, content='', tokenize='ascii', columnsize=0);
CREATE TRIGGER hits_insert AFTER INSERT ON messages BEGIN
    INSERT INTO hits(rowid,tokens) VALUES(new.id,wc_tokens(new.body,new.extra));
END;
CREATE TRIGGER hits_delete AFTER DELETE ON messages BEGIN
    INSERT INTO hits(hits,rowid,tokens) VALUES('delete',old.id,wc_tokens(old.body,old.extra));
END;
CREATE TRIGGER hits_update AFTER UPDATE OF body,extra ON messages
WHEN old.body<>new.body OR old.extra<>new.extra BEGIN
    INSERT INTO hits(hits,rowid,tokens) VALUES('delete',old.id,wc_tokens(old.body,old.extra));
    INSERT INTO hits(rowid,tokens) VALUES(new.id,wc_tokens(new.body,new.extra));
END;
CREATE TABLE embeddings(model TEXT, key BLOB, vec BLOB NOT NULL, PRIMARY KEY(model,key)) WITHOUT ROWID;
CREATE INDEX embedding_lookup ON embeddings(model,key);
CREATE TABLE profiles(session_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE preferences(session_id TEXT PRIMARY KEY, stage TEXT NOT NULL, note TEXT NOT NULL,
                         follow_at INTEGER, updated INTEGER NOT NULL);
CREATE TABLE reports(key BLOB PRIMARY KEY, data TEXT NOT NULL);
PRAGMA user_version=4;
"""
ROOT = Path(os.environ["LOCALAPPDATA"]) / "MoectMCP" / "indexes"


def location(config, lib):
    identity = [lib["wxid"], os.path.normcase(lib["account"])] if (
        lib["account"] and lib["wxid"]) else ["backup", os.path.normcase(lib["root"]), lib["wxid"]]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
    base = ROOT if config.parent == app_data_root() else config.parent / "mcp-indexes"
    return base / (key + ".db")


def tokens(body, extra=""):
    # One token per Unicode codepoint. FTS phrase positions enforce exact
    # casefolded substrings, including one/two-character Chinese words.
    value = body + "\n" + extra if extra else body
    return " ".join(map(hex, map(ord, value.casefold())))


def phrase(text):
    return '"' + tokens(text) + '"'


def semantic_text(kind, body, extra=""):
    if kind in ("image", "voice"):
        text = extra
    elif kind in ("text", "quote", "link", "file", "appmsg", "miniprogram", "location", "chatrecord"):
        text = body
    else:
        return ""
    return " ".join(text.split())[:512]


def vector_key(kind, body, extra=""):
    text = semantic_text(kind, body, extra)
    if len(text) < 2:
        return None
    return hashlib.sha256(text.encode()).digest()[:20]


def open_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=45, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.create_function("wc_tokens", 2, tokens, deterministic=True)
        db.create_function("wc_fold", 1, str.casefold, deterministic=True)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA temp_store=MEMORY")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # Serialize the initial DDL too. executescript would implicitly
            # commit a pending transaction before running the schema.
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                statement = ""
                for line in SCHEMA.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        db.execute(statement)
                        statement = ""
            db.commit()
        elif version in (2,3):
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                db.execute("ALTER TABLE messages ADD COLUMN attempted INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS embedding_lookup ON embeddings(model,key)")
            db.execute("PRAGMA user_version=4")
            db.commit()
        elif version != 4:
            raise ToolError("本地索引版本不兼容，请先更新 Moect MCP。")
        return db
    except BaseException:
        db.close()
        raise


def meta(db, key):
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))


def invalidate(db):
    db.execute("DELETE FROM reports")
    set_meta(db, "content_id", uuid.uuid4().hex)


def direction(sid, sender_id, owner, kind):
    if kind == "system":
        return "system"
    if not sender_id:
        return "unknown"
    if owner and sender_id == owner:
        return "outgoing"
    if sender_id == sid or (owner and sid.endswith("@chatroom")):
        return "incoming"
    return "unknown"


def _decoded(data, row, names, sid, shard):
    kind = normalize_local_type(row["local_type"])
    sender_id = names.get(row["real_sender_id"]) or ""
    if kind == 1 and not sid.endswith("@chatroom"):
        return ("text", decode_content(row["message_content"], row["compress_content"]),
                sender_id, data.name_of(sender_id) if sender_id else "未知发送者")
    if kind == 3 and not sid.endswith("@chatroom"):
        return "image", "[图片]", sender_id, data.name_of(sender_id) if sender_id else "未知发送者"
    msg = data._build_msg(row, names, sid, shard)
    return msg["kind"], msg["text"], msg["sender_wxid"], msg["sender"]


def _range_sql(lower, upper):
    parts, args = [], []
    for op, bound in ((">", lower), ("<", upper)):
        if bound is not None:
            parts.append("local_id" + op + "?")
            args.append(bound)
    return " AND ".join(parts) or "1", args


def _sync_piece(db, data, source, sid, shard, number, table, groups, context, previous, stats):
    columns, fields = message_projection(source, table)
    if not {"local_id", "create_time", "message_content"} <= columns:
        raise ToolError("不支持的消息表结构。")
    groups = reusable_groups(source, table, groups)
    names = data._name2id(source)
    segments = []
    changed = False
    base = "session_id=? AND shard=? AND "
    for same, lower, upper, section in intervals(groups, previous):
        if same:
            stats["skipped"] += same[1]
            segments.append(same)
            continue
        clause, args = _range_sql(lower, upper)
        prior = lower
        sizes = iter(section)
        block = next(sizes, None)
        remaining = block[1] if block else 0
        with closing(source.execute(f'SELECT {fields} FROM "{table}" WHERE {clause} ORDER BY local_id', args)) as cursor:
            while rows := cursor.fetchmany(256):
                hi = rows[-1]["local_id"]
                boundary, params = _range_sql(prior, None)
                existing = {r[0]: (r[1], r[2]) for r in db.execute(
                    "SELECT local_id,id,digest FROM messages WHERE " + base + boundary + " AND local_id<=?",
                    [sid, shard, *params, hi])}
                writes = []
                for row in rows:
                    lid = row["local_id"]
                    if prior is not None and lid <= prior:
                        raise ToolError("消息主键不唯一，已终止更新。")
                    prior = lid
                    if block:
                        if remaining == block[1]:
                            begin = lid
                        remaining -= 1
                        if not remaining:
                            segments.append([*block, begin, lid])
                            block = next(sizes, None)
                            remaining = block[1] if block else 0
                    elif section:
                        raise ToolError("快照页计数不一致，请重新刷新。")
                    stats["checked"] += 1
                    # The raw tuple includes the payload, not just the last ID
                    # and timestamp. Backfills, edits and recalls are visible.
                    uid = names.get(row["real_sender_id"]) or ""
                    identity = (uid, data.name_of(uid), data.wxid)
                    if sid.endswith("@chatroom") or normalize_local_type(row["local_type"]) in (10000, 10002):
                        identity = context
                    fingerprint = hashlib.sha256(marshal.dumps((tuple(row), identity), 2)).digest()[:20]
                    old = existing.pop(lid, None)
                    if old and old[1] == fingerprint:
                        continue
                    if old:
                        db.execute("DELETE FROM messages WHERE id=?", (old[0],))
                    stats["updated" if old else "added"] += 1
                    kind, body, sender_id, sender = _decoded(data, row, names, sid, number)
                    writes.append((sid, shard, lid, fingerprint, str(row["server_id"] or ""),
                                   row["create_time"] or 0, kind, sender_id, sender,
                                   direction(sid, sender_id, data.wxid, kind), body, vector_key(kind, body)))
                if existing:
                    stats["deleted"] += len(existing)
                    db.executemany("DELETE FROM messages WHERE id=?", ((v[0],) for v in existing.values()))
                if writes:
                    db.executemany(
                        "INSERT INTO messages(session_id,shard,local_id,digest,message_id,ts,kind,"
                        "sender_id,sender,direction,body,vector_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", writes)
                changed |= bool(writes or existing)
        if block:
            raise ToolError("快照分页已变化，请重新刷新。")
        tail, params = _range_sql(prior, upper)
        removed = db.execute("DELETE FROM messages WHERE " + base + tail, [sid, shard, *params]).rowcount
        if removed:
            stats["deleted"] += removed
            changed = True
    if segments != previous or changed or not previous:
        db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?)",
                   (shard, sid, context, json.dumps(segments, separators=(",", ":"))))
    return changed


def _sync(db, lib, rebuild):
    stats = dict(added=0, updated=0, deleted=0, skipped=0, checked=0)
    previous = {(r["shard"], r["session_id"]): r for r in db.execute("SELECT * FROM sources")}
    old_sessions = {r["session_id"]: (r["name"],r["category"]) for r in db.execute("SELECT * FROM sessions")}
    dirty = set()
    with closing(Archive(lib)) as archive:
        data = archive.data
        if not data.msg_dbs:
            raise ToolError("快照中找不到消息库。")
        stats["shards"] = len(data.msg_dbs)
        sessions = {s["username"]: s for s in archive.sessions()}
        for i, (sid, row) in enumerate(sessions.items()):
            if old_sessions.get(sid) != (row["display"],row["category"]) or rebuild:
                dirty.add(sid)
            db.execute("""INSERT INTO sessions(session_id,name,category,last_time,sort_time,pos)
                          VALUES(?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET name=excluded.name,
                          category=excluded.category,last_time=excluded.last_time,
                          sort_time=excluded.sort_time,pos=excluded.pos""",
                       (sid,row["display"],row["category"],row["last_time"],row["sort_time"],i))
        relpaths = {c: p.replace("\\", "/") for p, c in data._conns.items()}
        for number, source in enumerate(data.msg_dbs):
            shard = relpaths[source]
            by_table = blocks(source, Path(lib["root"]) / shard)
            labels = sorted((k, uid, data.name_of(uid)) for k, uid in data._name2id(source).items() if uid)
            context = hashlib.sha256(marshal.dumps((data.wxid, labels), 2)).digest()
            for sid in sessions:
                table = data.msg_table_for(sid)
                if table not in data.tables_of(source):
                    continue
                old = previous.pop((shard,sid), None)
                manifest = json.loads(old["segments"]) if old and not rebuild and old["context"] == context else []
                if _sync_piece(db, data, source, sid, shard, number, table,
                               by_table.get(table, []), context, manifest, stats):
                    dirty.add(sid)
        for shard, sid in previous:
            stats["deleted"] += db.execute("DELETE FROM messages WHERE session_id=? AND shard=?", (sid,shard)).rowcount
            db.execute("DELETE FROM sources WHERE shard=? AND session_id=?", (shard,sid))
            dirty.add(sid)
        for sid in old_sessions.keys() - sessions.keys():
            db.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
            db.execute("DELETE FROM profiles WHERE session_id=?", (sid,))
            dirty.add(sid)
    if dirty or not meta(db, "content_id"):
        for sid in dirty:
            db.execute("UPDATE sessions SET total=(SELECT count(*) FROM messages WHERE session_id=?) WHERE session_id=?", (sid,sid))
        invalidate(db)
        if stats["deleted"] or stats["updated"]:
            prune_vectors(db)
        update_profiles(db, dirty)
    stats["changed_sessions"] = len(dirty)
    set_meta(db, "revision", lib["revision"])
    set_meta(db, "stats", json.dumps(stats))
    return stats


def prune_vectors(db):
    db.execute("DELETE FROM embeddings WHERE NOT EXISTS(SELECT 1 FROM messages WHERE vector_key=embeddings.key)")


def update_profiles(db, dirty):
    from customers import refresh_profiles
    refresh_profiles(db, dirty)


@dataclass
class Index:
    config: Path
    lib: dict
    db: sqlite3.Connection
    stats: dict

    def verify(self):
        if snapshot(self.config)["revision"] != self.lib["revision"]:
            raise ToolError("聊天快照已更换，请重新查询。")


@contextmanager
def indexed(config, revision=None, *, rebuild=False, write=False):
    lib = snapshot(config)
    if revision and revision != lib["revision"]:
        raise ToolError("快照已更换，请重新查询。")
    started = time.monotonic()
    try:
        with closing(open_db(location(config, lib))) as db:
            index = Index(config, lib, db, {"mode": "reuse"})
            if rebuild or meta(db,"revision") != lib["revision"]:
                db.execute("BEGIN IMMEDIATE")
                index.verify()
                if rebuild or meta(db,"revision") != lib["revision"]:
                    mode = "rebuild" if rebuild else ("delta" if meta(db,"revision") else "initial")
                    index.stats = dict(mode=mode, **_sync(db, lib, rebuild))
                    index.verify()
                db.commit()
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if meta(db,"revision") != lib["revision"]:
                raise ToolError("另一次查询已更新索引，请重试。")
            index.stats["ms"] = round((time.monotonic()-started)*1000, 2)
            yield index
            index.verify()
            db.commit()
    except (OSError, sqlite3.Error) as exc:
        if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc):
            raise ToolError("另一进程正在更新索引，请稍后重试。") from exc
        raise ToolError("无法读取快照或更新本地索引，已中止。请检查可用空间和快照完整性。") from exc
