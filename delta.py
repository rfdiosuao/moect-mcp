"""Verified SQLite leaf groups. This is an optimization, not a source of messages.

For a published checkpointed database, dbstat lists leaves in B-tree order.
Hash the complete bytes (including overflow pages) of each group, and remember
its SQL primary-key interval. Unchanged groups can then be skipped even across
snapshot directories. A WAL, unusual schema or missing dbstat disables skipping.
"""
from collections import defaultdict
from hashlib import sha256
import os
from pathlib import Path
import sqlite3

LEAVES = 32


def blocks(con, path: Path):
    wal = Path(str(path) + "-wal")
    if wal.is_file() and wal.stat().st_size:
        return {}
    try:
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        cursor = con.execute(
            "SELECT name, path, pageno, pagetype, ncell FROM dbstat "
            "WHERE name GLOB 'Msg_*' ORDER BY name, path")
    except sqlite3.OperationalError:
        return {}
    result = defaultdict(list)
    bad = set()
    current = None
    leaves = cells = 0
    prev_page = 0
    with path.open("rb", buffering=1024*1024) as file:
        for table, bpath, page, kind, count in cursor:
            if kind == "internal":
                continue
            if table != current or (kind == "leaf" and leaves >= LEAVES):
                if current and cells:
                    result[current].append((checksum.hexdigest(), cells))
                current, checksum, leaves, cells = table, sha256(), 0, 0
            if kind == "leaf":
                cells += count
                leaves += 1
            elif kind != "overflow" or not leaves:
                bad.add(table)
                continue
            if page != prev_page + 1:
                file.seek((page - 1) * page_size, os.SEEK_SET)
            buf = file.read(page_size)
            if len(buf) != page_size:
                return {}
            checksum.update(buf)
            prev_page = page
        if current and cells:
            result[current].append((checksum.hexdigest(), cells))
    for table in bad:
        result.pop(table, None)
    return result


def reusable_groups(con, table, groups):
    if not groups:
        return []
    # Only integer rowid aliases follow the same order as the leaf walk.
    pk = [(r[1], r[2].upper()) for r in con.execute(f'PRAGMA table_info("{table}")') if r[5]]
    if pk != [("local_id", "INTEGER")]:
        return []
    if any(r[3] == "pk" for r in con.execute(f'PRAGMA index_list("{table}")')):
        return []
    return groups


def intervals(groups, previous):
    """Yield (unchanged block or None, lower exclusive, upper exclusive, groups to scan)."""
    if not groups:
        yield None, None, None, []
        return
    known = {entry[0]: entry for entry in previous}
    pending = []
    lower = None
    for digest, count in groups:
        entry = known.get(digest)
        if not entry or entry[1] != count:
            pending.append((digest, count))
            continue
        _, _, first, last = entry
        if lower is not None and first <= lower:
            raise ValueError("分块顺序异常，请重建索引。")
        # Empty gaps also matter: a complete block may have been removed.
        if pending or (lower is not None and first != lower + 1) or lower is None:
            yield None, lower, first, pending
        yield entry, first, last, []
        lower, pending = last, []
    yield None, lower, None, pending
