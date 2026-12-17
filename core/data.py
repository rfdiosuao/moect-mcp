"""Read-only, bounded message access across WeChat 4.x database shards."""
import heapq
import itertools
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from wx4.reader import Wx4Data

FIELDS = ('local_id', 'server_id', 'local_type', 'sort_seq', 'real_sender_id',
          'create_time', 'message_content', 'compress_content')


def message_projection(connection, table):
    with closing(connection.execute(f'PRAGMA table_info("{table}")')) as schema:
        columns = {row[1] for row in schema}
    return columns, ','.join(f'"{name}"' if name in columns else f'NULL AS "{name}"' for name in FIELDS)


def time_bounds(start, end):
    conditions, args = [], []
    if start is not None:
        conditions.append('create_time >= ?')
        args.append(start)
    if end is not None:
        conditions.append('create_time <= ?')
        args.append(end)
    return conditions, args


class Archive:
    def __init__(self, library, *, cache_root=None, identity_from=None, session_ids=None):
        self.session_ids = session_ids
        self.data = Wx4Data(library['root'], library.get('wxid', ''),
                            account_dir=library.get('account_dir'), identity_from=identity_from)
        try:
            self.data.cache_root = cache_root or library.get('storage_root')
            for con in self.data._conns.values():
                if con:
                    con.execute('PRAGMA query_only=ON')
        except BaseException:
            self.data.close()
            raise

    def close(self):
        self.data.close()

    def sessions(self):
        rows = []
        for row in self.data.sessions():
            username = row['username']
            if self.data.has_messages(username):
                row['category'] = self.data.session_category(username)
                row['has_messages'] = True
                rows.append(row)
        return rows

    def has_session(self, username):
        if not isinstance(username, str) or not username:
            return False
        if self.session_ids is not None and username in self.session_ids:
            return self.data.has_messages(username)
        return any(row['username'] == username and self.data.has_messages(username)
                   for row in self.data.sessions())

    def _raw(self, session, descending=False, before=None, start=None, end=None):
        table = self.data.msg_table_for(session)
        streams = []
        with ExitStack() as cursors:
            for shard, con in enumerate(self.data.msg_dbs):
                if table not in self.data.tables_of(con):
                    continue
                cols, select = message_projection(con, table)
                if not {'local_id', 'create_time', 'message_content'} <= cols:
                    raise ValueError('消息表结构不受支持，请保留原始数据并更新适配层。')
                clauses, args = time_bounds(start, end)
                if before is not None:
                    ts, old_shard, local_id = before
                    clauses.append('(create_time < ? OR (create_time = ? AND (? < ? OR (? = ? AND local_id < ?))))')
                    args.extend([ts, ts, shard, old_shard, shard, old_shard, local_id])
                where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
                order = 'DESC' if descending else 'ASC'
                cursor = cursors.enter_context(closing(con.execute(
                    f'SELECT {select} FROM "{table}"{where} ORDER BY create_time {order}, local_id {order}', args)))
                names = self.data._name2id(con)
                def stream(cur=cursor, s=shard, ns=names):
                    for row in cur:
                        yield ((row['create_time'] or 0, s, row['local_id'] or 0), row, ns)
                streams.append(stream())
            yield from heapq.merge(*streams, key=lambda item: item[0], reverse=descending)

    def messages(self, session, options=None, descending=False, before=None, cancel=None, on_scan=None):
        options = options or {}
        query = options.get('query', '').strip().casefold()
        kind = options.get('kind', 'all')
        rows = self._raw(session, descending, before, options.get('start'), options.get('end'))
        for scanned, (sort_key, row, names) in enumerate(rows):
            if cancel:
                cancel()
            if on_scan is not None:
                on_scan(scanned)
            msg = self.data._build_msg(row, names, session, sort_key[1])
            if kind != 'all' and msg.get('kind') != kind:
                continue
            if query and query not in (msg.get('text', '') + ' ' + msg.get('sender', '')).casefold():
                continue
            msg['_cursor'] = list(sort_key)
            yield msg

    def page(self, session, options=None, before=None, limit=60):
        with closing(self.messages(session, options, descending=True, before=before)) as messages:
            rows = list(itertools.islice(messages, limit + 1))
        more = len(rows) > limit
        rows = rows[:limit]
        return {'messages': list(reversed(rows)), 'more': more,
                'cursor': rows[-1]['_cursor'] if rows else None}
