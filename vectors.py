"""Batched local embedding fill, deduplicated by text; bounded-memory exact cosine retrieval."""
from __future__ import annotations

import heapq
import time

from mcp.server.fastmcp.exceptions import ToolError

from catalog import meta, semantic_text
from queries import as_message, limits, scope


def coverage(db, model, where="1", args=()):
    counts = db.execute("""SELECT count(*),count(e.key) FROM messages m
                           LEFT JOIN embeddings e INDEXED BY embedding_lookup ON e.model=? AND e.key=m.vector_key
                           WHERE m.vector_key IS NOT NULL AND """ + where, [model,*args]).fetchone()
    return dict(eligible=counts[0], indexed=counts[1], remaining=counts[0]-counts[1])


def require_model():
    import embedding
    if not embedding.readiness()["ready"]:
        raise ToolError("本地语义模型未就绪，请重新运行安装脚本下载模型。精确检索仍可用。")
    return embedding


def commit_batch(index, content_id, fn):
    """Do not monopolize the writer during local model inference."""
    db = index.db
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    index.verify()
    if meta(db,"revision") != index.lib["revision"] or meta(db,"content_id") != content_id:
        raise ToolError("索引内容已变化，请接续处理新快照。")
    fn()
    db.commit()
    db.execute("BEGIN")
    if meta(db,"revision") != index.lib["revision"]:
        raise ToolError("快照版本已变化，请重试。")


def fill(index, seconds, where="1", args=()):
    model = require_model()
    db = index.db
    start = time.monotonic()
    added = 0
    version = meta(db, "content_id")
    initial = coverage(db,model.MODEL_ID,where,args)
    if seconds and initial["remaining"]:
        db.execute("DROP TABLE IF EXISTS temp.queue")
        db.execute("""CREATE TEMP TABLE queue AS SELECT max(id) AS id, max(ts) AS latest FROM messages
            WHERE vector_key IS NOT NULL AND NOT EXISTS (SELECT 1 FROM embeddings e INDEXED BY embedding_lookup
            WHERE e.model=? AND e.key=messages.vector_key) AND """ + where +
            " GROUP BY vector_key ORDER BY latest DESC", [model.MODEL_ID,*args])
        offset = 0
        while time.monotonic() < start+seconds:
            rows = db.execute("""SELECT q.rowid,m.vector_key,m.kind,m.body,m.extra
                   FROM queue q JOIN messages m ON m.id=q.id WHERE q.rowid>? ORDER BY q.rowid LIMIT 128""",
                   (offset,)).fetchall()
            if not rows:
                break
            offset = rows[-1][0]
            texts = [semantic_text(r[2],r[3],r[4]) for r in rows]
            values = model.embed(texts)
            pairs = [(model.MODEL_ID, row[1], v.astype("<f2").tobytes()) for row,v in zip(rows,values,strict=True)]
            commit_batch(index, version, lambda: db.executemany("INSERT OR IGNORE INTO embeddings VALUES(?,?,?)", pairs))
            added += len(pairs)
        db.execute("DROP TABLE queue")
    final = coverage(db,model.MODEL_ID,where,args) if added else initial
    return dict(model=model.MODEL_ID, encoded_unique=added, **final,
                elapsed_ms=round((time.monotonic()-start)*1000))


def search(index, query, session_ids, category, first, last, direction, limit, seconds):
    model = require_model()
    import numpy as np
    db = index.db
    sessions = scope(db, session_ids, category)
    where, args = limits(session_ids,category,first,last,direction)
    info = fill(index,seconds,where,args)
    if not info["indexed"]:
        return [],info
    question = model.embed([query],query=True)[0]
    # Retrieve one recent representative per distinct text and conversation.
    # Keep RAM bounded even when the database is larger than physical memory.
    rows = db.execute("""WITH candidates AS (
        SELECT session_id, vector_key, max(ts) AS t, id FROM messages
        WHERE vector_key IS NOT NULL AND """ + where + """ GROUP BY session_id, vector_key)
        SELECT c.id,c.t,e.vec FROM candidates c JOIN embeddings e
        ON e.key=c.vector_key AND e.model=?""",[ *args,model.MODEL_ID])
    best = []
    while batch := rows.fetchmany(1024):
        matrix = np.frombuffer(b"".join(r[2] for r in batch),dtype="<f2").reshape(len(batch),model.DIM)
        scores = np.einsum("ij,j->i",matrix.astype(np.float32),question)
        for j in np.argsort(scores)[-limit:]:
            item = float(scores[j]),batch[j][1],batch[j][0]
            if len(best)<limit:
                heapq.heappush(best,item)
            elif item>best[0]:
                heapq.heapreplace(best,item)
    result = []
    for score,_,key in sorted(best,reverse=True):
        row = db.execute("SELECT * FROM messages WHERE id=?", (key,)).fetchone()
        result.append(dict(**as_message(row,sessions[row["session_id"]]["name"]),similarity=round(score,5)))
    return result,info
