"""Fast exact full-text queries and bounded rollups over the local index."""
from __future__ import annotations

import hashlib
import json

from mcp.server.fastmcp.exceptions import ToolError

from analysis import iso
from catalog import phrase, meta


def scope(db, session_ids, category):
    if session_ids is not None and not session_ids:
        raise ToolError("会话范围不能为空。")
    where, args = [], []
    if session_ids:
        where.append("session_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(session_ids))
    if category != "all":
        where.append("category=?")
        args.append(category)
    conditions = " WHERE " + " AND ".join(where) if where else ""
    rows = db.execute("SELECT * FROM sessions" + conditions + " ORDER BY pos", args)
    result = {r["session_id"]: r for r in rows}
    if session_ids and set(session_ids) != result.keys():
        raise ToolError("有会话不存在或不属于该分类，请先核对 list_conversations。")
    return result


def limits(ids, category, first, last, direction="all"):
    clauses, args = [], []
    if ids:
        clauses.append("session_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(ids))
    if category != "all":
        clauses.append("session_id IN (SELECT session_id FROM sessions WHERE category=?)")
        args.append(category)
    if first is not None:
        clauses.append("ts>=?")
        args.append(first)
    if last is not None:
        clauses.append("ts<=?")
        args.append(last)
    if direction != "all":
        clauses.append("direction=?")
        args.append(direction)
    return " AND ".join(clauses) or "1", args


def counts(db, where, args):
    return {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT session_id,count(*),max(ts) FROM messages WHERE " + where + " GROUP BY session_id", args)}


def matched_filter(keywords):
    return "id IN (SELECT rowid FROM hits WHERE hits MATCH ?)", " OR ".join(map(phrase, keywords))


def snippet(text, terms):
    folded = text.casefold()
    start = min((found for term in terms if (found := folded.find(term.casefold())) >= 0), default=0)
    lo = max(0, start - 60)
    return ("…" if lo else "") + text[lo:lo+240] + ("…" if len(text) > lo+240 else "")


def as_message(row, name, terms=()):
    text = row["body"]
    source = "message"
    if row["extra"] and (not terms or not any(term.casefold() in text.casefold() for term in terms)):
        text = row["extra"]
        source = "ocr" if row["kind"] == "image" else "asr"
    return dict(session_id=row["session_id"], name=name, message_id=row["message_id"],
                time=iso(row["ts"]), sender=row["sender"], direction=row["direction"],
                kind=row["kind"], source=source, excerpt=snippet(text, terms))


def aggregate(db, session_ids, category, labels, first, last, top, samples, direction):
    key = hashlib.sha256(json.dumps([session_ids,category,labels,first,last,top,samples,direction]).encode()).digest()
    cached = db.execute("SELECT data FROM reports WHERE key=?", (key,)).fetchone()
    if cached:
        return dict(**json.loads(cached[0]), cached=True)
    sessions = scope(db,session_ids,category)
    where, args = limits(session_ids,category,first,last,direction)
    if first is None and last is None and direction == "all" and labels:
        totals = {sid: (r["total"],None) for sid,r in sessions.items()}
    else:
        totals = counts(db,where,args)
    per_term = {}
    selected, values = where, args
    if labels:
        for label in labels:
            condition, match = matched_filter([label])
            per_term[label] = counts(db,condition+" AND "+where,[match,*args])
        condition, match = matched_filter(labels)
        selected, values = condition+" AND "+where,[match,*args]
        results = per_term[labels[0]] if len(labels)==1 else counts(db,selected,values)
    else:
        results = totals
    ranked = sorted(results, key=lambda sid: (-results[sid][0], -results[sid][1], sessions[sid]["pos"]))
    items = []
    for sid in ranked[:top]:
        row = sessions[sid]
        n, stamp = results[sid]
        item = dict(session_id=sid,name=row["name"],category=row["category"],
                    messages=totals[sid][0],matched=n,latest_match=iso(stamp))
        if labels:
            item["by_keyword"] = {label: group[sid][0] for label,group in per_term.items() if sid in group}
        if samples:
            rows = db.execute("SELECT * FROM messages WHERE session_id=? AND " + selected +
                              " ORDER BY ts DESC,shard DESC,local_id DESC LIMIT ?",[sid,*values,samples])
            item["samples"] = [as_message(r,row["name"],labels) for r in rows]
        items.append(item)
    summary = dict(sessions_scanned=len(sessions),sessions_matched=len(results),
                   messages=sum(t[0] for t in totals.values()),matched=sum(t[0] for t in results.values()),
                   by_keyword={k:sum(t[0] for t in group.values()) for k,group in per_term.items()},
                   latest_match=iso(max((t[1] for t in results.values()),default=0)),
                   top_sessions=items,omitted=len(results)-len(items))
    db.execute("DELETE FROM reports WHERE rowid IN (SELECT rowid FROM reports ORDER BY rowid DESC LIMIT -1 OFFSET 63)")
    db.execute("INSERT OR REPLACE INTO reports VALUES(?,?)",(key,json.dumps(summary,ensure_ascii=False)))
    return dict(**summary, cached=False)


def exact_search(db, query, session_ids, category, first, last, direction, limit, before=None):
    rows = scope(db,session_ids,category)
    where, args = limits(session_ids,category,first,last,direction)
    hit, match = matched_filter([query])
    if before:
        where += " AND (ts,id)<(?,?)"
        args.extend(before)
    matches = db.execute("SELECT * FROM messages WHERE " + hit + " AND " + where +
                         " ORDER BY ts DESC,id DESC LIMIT ?",[match,*args,limit+1]).fetchall()
    key = [matches[limit-1]["ts"],matches[limit-1]["id"]] if len(matches)>limit else None
    return [as_message(r, rows[r["session_id"]]["name"], [query]) for r in matches[:limit]], key
