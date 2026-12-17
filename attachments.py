"""Local OCR / speech ingestion. No network, no UI controls, no media bytes in responses."""
from collections import Counter
import json
from pathlib import Path
import time

from mcp.server.fastmcp.exceptions import ToolError

from catalog import (invalidate, location, meta, prune_vectors, update_profiles, vector_key)
from queries import limits, scope
from vectors import commit_batch


def export_dir(index):
    return location(index.config, index.lib).with_suffix(".media")


def summary(db, where="1", args=()):
    out = {"image": {}, "voice": {}}
    for kind, status, n in db.execute(
            "SELECT kind,coalesce(media_status,'pending'),count(*) FROM messages "
            "WHERE kind IN ('image','voice') AND " + where + " GROUP BY kind,media_status",args):
        out[kind][status] = n
    return out


def _store(db, batch):
    dirty = set()
    for row, result in batch:
        if result["status"] == "ok":
            text = result["text"][:50000]
            if not text.strip():
                continue
            db.execute("""UPDATE messages SET media_status='ok',extra=?,vector_key=?,engine=?,reason=''
                          WHERE id=?""",
                       (text, vector_key(row["kind"],row["body"],text), result["engine"],row["id"]))
            dirty.add(row["session_id"])
        else:
            db.execute("UPDATE messages SET media_status=?,engine=?,reason=?,attempted=? WHERE id=? AND extra=''",
                       (result["status"],result["engine"],result["reason"],time.time_ns(),row["id"]))
    if dirty:
        invalidate(db)
        update_profiles(db, dirty)


def ingest(index, session_ids, kind, first, last, limit, seconds, retry=False, category="all"):
    import media
    start = time.monotonic()
    scope(index.db,session_ids,category)
    where, args = limits(session_ids,category,first,last)
    if kind != "all":
        where += " AND kind=?"
        args.append(kind)
    test = "media_status IS NULL" if not retry else "extra=''"
    db = index.db
    # Populate a work queue once. Retrying a missing file cannot starve newer
    # pending files or loop forever inside this call.
    db.execute("DROP TABLE IF EXISTS temp.media_work")
    db.execute("""CREATE TEMP TABLE media_work AS SELECT id FROM messages
                  WHERE kind IN ('voice','image') AND """ + test + " AND " + where +
               " ORDER BY attempted,kind DESC,ts DESC,id DESC LIMIT ?", [*args,limit])
    library = json.loads(index.config.read_text(encoding="utf-8-sig"))["library"]
    index.verify()
    lib = {k:library[k] for k in ("root","wxid","storage_root") if k in library}
    directory = export_dir(index)
    if directory.is_dir():
        lib["media_export_dir"] = str(directory)
    reasons, statuses = Counter(), Counter()
    offset = 0
    with media.MediaReader(lib) as reader:
        while time.monotonic()-start < seconds:
            rows = db.execute("""SELECT w.rowid AS seq,m.* FROM media_work w JOIN messages m ON m.id=w.id
                                WHERE w.rowid>? ORDER BY w.rowid LIMIT 64""",(offset,)).fetchall()
            if not rows:
                break
            version = meta(db,"content_id")
            batch = []
            for row in rows:
                result = reader.recognize(dict(row))
                statuses[result["status"]] += 1
                if result["reason"]:
                    reasons[result["reason"]] += 1
                batch.append((row,result))
                offset = row["seq"]
                if time.monotonic()-start >= seconds:
                    break
            commit_batch(index,version,lambda: _store(db,batch))
    db.execute("DROP TABLE media_work")
    return dict(processed=sum(statuses.values()), results=dict(statuses), reasons=dict(reasons),
                coverage=summary(db,where,args), elapsed_ms=round(1000*(time.monotonic()-start)))
