"""Bounded, read-only media lookups within a single published Moect library."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path, PureWindowsPath

from core.paths import app_data_root

_LIMIT = {"image": 32 << 20, "voice": 16 << 20}
_EXT = {
    "image": (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"),
    "voice": (".silk", ".wav", ".opus", ".opusraw"),
}
_RESOURCE = {"image": "image", "voice": "audio"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class MediaError(Exception):
    """Only fixed, non-sensitive codes cross the recognition boundary."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE


def local_path(value) -> Path:
    """Reject remote drives and junctions before descending into a configured path."""
    path = Path(value)
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")) or ".." in path.parts:
        raise MediaError("failed", "invalid_local_path")
    if os.name == "nt":
        from ctypes import windll

        if not re.fullmatch("[A-Za-z]:", path.drive) or windll.kernel32.GetDriveTypeW(path.anchor) not in (
            2,
            3,
            5,
            6,
        ):
            raise MediaError("failed", "invalid_local_path")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            if _is_link(current.lstat()):
                raise MediaError("failed", "linked_path")
        except FileNotFoundError:
            break
    return path


def _child(folder: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise MediaError("failed", "invalid_resource_path")
    name = PureWindowsPath(relative)
    if (
        name.anchor
        or not name.parts
        or name.is_reserved()
        or any(p == ".." or p.endswith((" ", ".")) or ":" in p for p in name.parts)
    ):
        raise MediaError("failed", "invalid_resource_path")
    return local_path(folder.joinpath(*name.parts))


def _read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise MediaError("failed", "invalid_resource_path")
    if info.st_size > limit:
        raise MediaError("unsupported", "file_too_large")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) != info.st_size:
        raise MediaError("failed", "file_changed")
    return data


def _file(folder, relative, kind):
    path = _child(folder, relative)
    if path.suffix.lower() not in _EXT[kind]:
        raise MediaError("unsupported", "unsupported_extension")
    return _read(path, _LIMIT[kind])


def _signed_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?[1-9][0-9]{0,19}", value):
        return None
    n = int(value)
    if -(1 << 63) <= n < (1 << 64):
        return n - (1 << 64) if n >= 1 << 63 else n
    return None


def _manifest(path):
    """Accept a mapping list or a native Moect export with metadata.session."""
    if path.name.lower() == "image-keys.json":
        raise MediaError("failed", "invalid_media_map")
    if path.suffix.lower() == ".json":
        doc = json.loads(_read(path, 8 << 20).decode("utf-8-sig"))
        if isinstance(doc, list):
            yield from doc
        else:
            yield {"metadata": doc["metadata"]}
            yield from doc["messages"]
    elif path.suffix.lower() == ".jsonl" and path.is_file():
        with path.open("rb") as file:
            while line := file.readline(2 << 20):
                if len(line) >= 2 << 20:
                    raise MediaError("unsupported", "map_line_too_large")
                if line.strip():
                    yield json.loads(line.decode("utf-8-sig"))
    else:
        raise MediaError("failed", "invalid_media_map")


def _mapped_file(entry, kind):
    if "path" in entry:
        return entry["path"]
    resources = [
        item
        for item in entry.get("resources", ())
        if item.get("kind") == _RESOURCE[kind]
        and item.get("status") == "available"
        and item.get("role", "main") in ("main", "thumbnail")
    ]
    main = [r for r in resources if r.get("role", "main") == "main"]
    paths = {r["path"] for r in main or resources}
    if len(paths) > 1:
        raise MediaError("failed", "ambiguous_export")
    return next(iter(paths), None)


def _hash_dirs(folder: Path):
    """Index only safe hash directories once per batch. Recheck actual hits on use."""
    local_path(folder)
    try:
        with os.scandir(folder) as entries:
            return {
                entry.name.lower()
                for entry in entries
                if re.fullmatch("[a-fA-F0-9]{64}", entry.name)
                and entry.is_dir(follow_symlinks=False)
                and not _is_link(entry.stat(follow_symlinks=False))
            }
    except FileNotFoundError:
        return set()


def _exports(lib):
    """Do not infer a session from a filename or a bare resource-report.jsonl."""
    directory = lib.get("media_export_dir")
    folder = local_path(directory) if directory else None
    entries = lib.get("media_map")
    if entries is None and folder:
        maps = [
            p for p in (folder / "media-map.json", folder / "media-map.jsonl") if local_path(p).is_file()
        ]
        if len(maps) > 1:
            raise MediaError("failed", "ambiguous_media_map")
        entries = next(iter(maps), None)
    if isinstance(entries, (str, os.PathLike)):
        path = (
            local_path(entries)
            if Path(entries).is_absolute() or not folder
            else _child(folder, str(entries))
        )
        folder = folder or path.parent
        entries = _manifest(path)
    index = {}
    session = None
    for item in entries or ():
        if "metadata" in item:
            session = item["metadata"]["session"]
            continue
        kind = item.get("kind")
        if kind not in _RESOURCE:
            continue
        sid = item.get("session_id", item.get("session", session))
        if not isinstance(sid, str) or not sid or (session and session != sid):
            raise MediaError("failed", "unbound_export")
        number = _signed_id(item.get("message_id", item.get("server_id")))
        if number is None or item.get("wxid", lib.get("wxid")) != lib.get("wxid"):
            continue
        name = _mapped_file(item, kind)
        if name is None:
            continue
        if not folder:
            # Absolute paths are only allowed for an explicit in-memory selection.
            target = local_path(name)
            parent, name = target.parent, target.name
        else:
            parent = folder
        key = (sid, number, kind)
        value = parent, name, item.get("ts", item.get("create_time"))
        if index.setdefault(key, value) != value:
            index[key] = None
        if len(index) > 100_000:
            raise MediaError("unsupported", "media_map_too_large")
    layout = _hash_dirs(folder) if folder and entries is None else set()
    return folder, index, layout


def _scan(root: Path):
    # Use the exact relative-path sort (including biz shards and numbered copies)
    # used by Moect's Wx4Data when hashing the numeric shard in preview keys.
    messages, media = [], []
    for parent, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not _is_link((Path(parent) / d).lstat())]
        for name in files:
            base = re.sub(r"\s*\([^)]*\)\.db$", ".db", name)
            if re.fullmatch(r"(?:biz_)?message_\d*\.db", base):
                messages.append(os.path.relpath(Path(parent) / name, root))
            elif re.fullmatch(r"media_\d*\.db", base):
                media.append(Path(parent) / name)
    return {rel.replace("\\", "/"): i for i, rel in enumerate(sorted(messages))}, sorted(media)


def _voice_db(path):
    local_path(path)
    # immutable=1 prevents SQLite creating journal/shm files. It ignores WAL
    # frames, so never apply it to an uncheckpointed snapshot.
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        try:
            info = sidecar.lstat()
            if info.st_size or _is_link(info):
                raise MediaError("unavailable", "snapshot_not_checkpointed")
        except FileNotFoundError:
            pass
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA cache_size=-512")
        return db
    except BaseException:
        db.close()
        raise


class MediaSource:
    def __init__(self, lib):
        self.lib = dict(lib)
        self._layout = None
        self._previews = None
        self._export = None
        self._dbs = {}

    def close(self):
        for db in self._dbs.values():
            db.close()
        self._dbs.clear()
        self._layout = self._export = self._previews = None

    def _voice(self, paths, sid, number):
        found = None
        for path in paths:
            if path not in self._dbs:
                self._dbs[path] = _voice_db(path)
            db = self._dbs[path]
            # Never reuse chat_name_id between shards. An orphaned server ID
            # alone cannot prove that a blob belongs to the selected session.
            rows = db.execute(
                """
                SELECT CASE WHEN typeof(voice_data)='blob' AND length(voice_data)<=?
                            THEN voice_data END
                FROM VoiceInfo
                WHERE chat_name_id IN
                    (SELECT rowid FROM Name2Id WHERE user_name COLLATE BINARY=?)
                  AND svr_id=? AND length(voice_data)>0 LIMIT 9
            """,
                (_LIMIT["voice"], sid, number),
            )
            for i, (blob,) in enumerate(rows):
                if blob is None:
                    raise MediaError("unsupported", "invalid_voice_blob")
                if i == 8 or (found is not None and found != blob):
                    raise MediaError("failed", "ambiguous_voice")
                found = blob
        return found

    def _preview(self, row, shards):
        shard = shards.get(str(row.get("shard", "")).replace("\\", "/"))
        local_id = row.get("local_id")
        if shard is None or type(local_id) is not int or local_id <= 0:
            return None
        if self._previews is None:
            directory = Path(self.lib.get("storage_root") or app_data_root()) / "previews"
            self._previews = directory, _hash_dirs(directory)
        directory, known = self._previews
        if not known:
            return None
        key = [str(self.lib["root"]), row["session_id"], shard, local_id, row["message_id"]]
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        if digest not in known:
            return None
        folder = _child(directory, digest)
        try:
            meta = json.loads(_read(folder / "preview.json", 64 << 10))
            kind = row["kind"]
            if meta.get("kind") == _RESOURCE[kind] and meta.get("status", "available") == "available":
                return _file(folder, meta["path"], kind)
        except FileNotFoundError:
            pass
        return None

    def _mapped(self, row, sid, number, kind):
        if self._export is None:
            self._export = _exports(self.lib)
        folder, index, layout = self._export
        key = sid, number, kind
        if key in index:
            if index[key] is None:
                raise MediaError("failed", "ambiguous_export")
            base, name, timestamp = index[key]
            if timestamp is not None and timestamp != row.get("ts"):
                raise MediaError("failed", "export_timestamp_mismatch")
            return _file(base, name, kind)
        if layout:
            # Optional manifest-free layout. No session IDs become path segments.
            session_hash = hashlib.sha256(sid.encode()).hexdigest()
            if session_hash not in layout:
                return None
            stem = f"{session_hash}/{kind}/{row['message_id']}"
            matches = [stem + ext for ext in _EXT[kind] if _child(folder, stem + ext).is_file()]
            if len(matches) > 1:
                raise MediaError("failed", "ambiguous_export")
            if matches:
                return _file(folder, matches[0], kind)
        return None

    def read(self, row) -> bytes:
        sid, mid, kind = row.get("session_id"), row.get("message_id"), row.get("kind")
        if kind not in _RESOURCE:
            raise MediaError("unsupported", "unsupported_kind")
        number = _signed_id(mid)
        if not isinstance(sid, str) or not sid or (number is None and mid not in ("", "0")):
            raise MediaError("missing", "invalid_identity")
        if number is not None and (self.lib.get("media_export_dir") or self.lib.get("media_map")):
            blob = self._mapped(row, sid, number, kind)
            if blob is not None:
                return blob
        if self.lib.get("root"):
            if self._layout is None:
                self._layout = _scan(local_path(self.lib["root"]))
            shards, paths = self._layout
            blob = self._preview(row, shards)
            if blob is not None:
                return blob
            if kind == "voice" and number is not None:
                blob = self._voice(paths, sid, number)
                if blob is not None:
                    return blob
        raise MediaError("missing", "media_not_found")
