"""Analyze a snapshot once. Count in SQLite or stream decoded matches without exporting."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
import heapq

from core.data import time_bounds, message_projection
from wx4 import WECHAT_TIME_ZONE
from wx4.reader import decode_content, normalize_local_type


STATIC_TEXT = {3: "[图片]", 43: "[视频]", 62: "[视频]", 50: "[音视频通话]"}


def iso(value):
    try:
        return datetime.fromtimestamp(value, WECHAT_TIME_ZONE).isoformat(timespec="seconds") if value else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def stats(data, session, terms, first, last, sample_limit):
    table = data.msg_table_for(session)
    clauses, args = time_bounds(first, last)
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    total = matched = latest = 0
    hits = Counter()
    samples = []
    for shard, con in enumerate(data.msg_dbs):
        if table not in data.tables_of(con):
            continue
        source = f' FROM "{table}"{where}'
        if not terms:
            count, stamp = con.execute('SELECT COUNT(*), MAX(create_time)' + source, args).fetchone()
            total += count
            matched += count
            latest = max(latest, stamp or 0)
            continue
        columns, fields = message_projection(con, table)
        if not {'local_id', 'create_time', 'message_content'} <= columns:
            raise ValueError("不支持的消息表结构")
        names = data._name2id(con)
        # No ORDER BY, LIMIT or OFFSET. Each matching shard is traversed only once.
        with closing(con.execute('SELECT ' + fields + source, args)) as rows:
            for row in rows:
                total += 1
                kind = normalize_local_type(row["local_type"])
                if kind in STATIC_TEXT:
                    body = STATIC_TEXT[kind]
                elif kind == 1:
                    body = decode_content(row["message_content"], row["compress_content"])
                    if session.endswith("@chatroom") and "\n" in body[:256]:
                        body = data._build_msg(row, names, session, shard)["text"]
                else:
                    body = data._build_msg(row, names, session, shard)["text"]
                text = body.casefold()
                found = [label for label, needle in terms.items() if needle in text]
                if not found:
                    continue
                hits.update(found)
                matched += 1
                stamp = row["create_time"] or 0
                latest = max(latest, stamp)
                if sample_limit and (len(samples) < sample_limit or stamp >= samples[0][0]):
                    item = (stamp, shard, row["local_id"], total, row, names)
                    heapq.heappush(samples, item)
                    if len(samples) > sample_limit:
                        heapq.heappop(samples)
    examples = []
    for stamp, shard, _, _, row, names in sorted(samples, reverse=True):
        msg = data._build_msg(row, names, session, shard)
        examples.append(dict(time=iso(stamp), message_id=msg["server_id"],
                             sender=msg["sender"], excerpt=msg["text"][:240]))
    return total, matched, latest, hits, examples


def analyze(archive, sessions, keywords, start, end, top, samples):
    terms = {s.strip(): s.strip().casefold() for s in keywords}
    if not all(terms) or len(set(terms.values())) != len(keywords):
        raise ValueError("关键词不能为空或重复")
    if samples and not terms:
        raise ValueError("获取命中样本需要指定关键词")
    hits = Counter({label: 0 for label in terms})
    total = matched = active = latest = 0
    ranked = []
    for i, row in enumerate(sessions):
        sid = row["username"]
        n, count, stamp, grouped, examples = stats(archive.data, sid, terms, start, end, samples)
        total += n
        if not count:
            continue
        matched += count
        active += 1
        hits.update(grouped)
        latest = max(latest, stamp)
        info = dict(session_id=sid, name=row["display"], category=row["category"],
                    messages=n, matched=count, latest_match=iso(stamp))
        if terms:
            info["by_keyword"] = dict(grouped)
        if samples:
            info["samples"] = examples
        heapq.heappush(ranked, (count, stamp, -i, info))
        if len(ranked) > top:
            heapq.heappop(ranked)
    return dict(sessions_scanned=len(sessions), sessions_matched=active, messages=total,
                matched=matched, by_keyword=dict(hits), latest_match=iso(latest),
                top_sessions=[r[-1] for r in sorted(ranked, reverse=True)], omitted=active-len(ranked))
