# -*- coding: utf-8 -*-
"""微信 4.x 数据读取层。

把解密后的库读成「会话 + 消息」模型：

    session.db           -> SessionTable（会话列表、最后一条消息）
    contact.db           -> contact / stranger / chat_room / chatroom_member
    message_N.db         -> Msg_<md5(会话)>，每个会话一张表，跨分片
    biz_message_N.db     -> 同上（公众号/服务号）
    仅读取会话和消息，不加载媒体文件。
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from pathlib import Path
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal,InvalidOperation
from . import WECHAT_TIME_ZONE
from .game_emojis import describe_game

try:
    import zstandard as zstd
except ImportError:                                     # pragma: no cover
    zstd = None

# zstandard 的解压器实例内部持有一个 ZSTD_DCtx，官方文档明确说明实例不是
# 线程安全的；批量导出会开 2-4 个 worker 并发解压，因此每个线程各建一个。
_ZSTD_LOCAL = threading.local()


def zstd_decompressor():
    if zstd is None:
        return None
    decoder = getattr(_ZSTD_LOCAL, "decoder", None)
    if decoder is None:
        decoder = _ZSTD_LOCAL.decoder = zstd.ZstdDecompressor()
    return decoder

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def decompress_zstd(value, limit):
    """Read a size-limited asset blob, including frames without a stored size."""
    decoder = zstd_decompressor()
    if decoder is None:
        return None
    try:
        with decoder.stream_reader(value) as stream:
            content = stream.read(limit + 1)
        return content if len(content) <= limit else None
    except zstd.ZstdError:
        return None

# ---------------------------------------------------------------------------
# 消息类型表
# ---------------------------------------------------------------------------
TYPE_NAMES = {
    1: "文本", 3: "图片", 34: "语音", 37: "好友请求", 42: "名片", 43: "视频",
    47: "动画表情", 48: "位置", 49: "应用消息", 50: "音视频通话", 51: "状态",
    62: "小视频", 66: "连线", 10000: "系统消息", 10002: "系统消息",
    11000: "动画表情", 11001: "引用消息", 11002: "文件",
}

APPMSG_SUBTYPE = {
    1: "文本", 2: "图片", 3: "音乐", 4: "视频", 5: "链接", 6: "文件",
    7: "合并转发", 8: "动画表情", 9: "小程序", 10: "视频号", 11: "视频号直播",
    13: "卡包", 14: "聊天记录", 15: "位置共享", 16: "音乐", 17: "位置共享",
    19: "合并转发聊天记录", 20: "聊天记录", 21: "卡包", 24: "笔记",
    33: "小程序", 36: "小程序", 44: "微信红包封面", 48: "视频号",
    51: "视频号直播", 53: "接龙", 57: "引用消息", 62: "视频号",
    63: "直播", 87: "群公告", 88: "直播",
    2000: "转账", 2001: "红包", 2003: "红包",
}

KNOWN_BASE_TYPES = set(TYPE_NAMES) | set(range(1, 100)) | {10000, 10002}


def sqlite_text(value: bytes) -> str | bytes:
    """Some WeChat TEXT columns contain binary digests/compressed payloads.

    Keep those bytes intact; decoding with 'ignore' here would corrupt media
    identities. Real UTF-8 text still reaches all callers as normal strings.
    """
    if b'\x00' in value:return value
    try:return value.decode('utf-8')
    except UnicodeDecodeError:return value


def normalize_local_type(t) -> int:
    """4.x 的 local_type 可能是 (subtype << 32) | base_type 的复合值。"""
    try:
        t = int(t)
    except (TypeError, ValueError):
        return 0
    if t <= 0xFFFF:
        return t
    base = t & 0xFFFFFFFF
    if base in KNOWN_BASE_TYPES:
        return base
    return base & 0xFF


def _xml(text: str):
    """容错解析微信 XML（正文里常含裸 & 等非法字符）。"""
    if not text:
        return None
    s = text.strip()
    i = s.find("<")
    if i < 0:
        return None
    s = s[i:]
    try:
        return ET.fromstring(s)
    except ET.ParseError:
        pass
    fixed = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", s)
    try:
        return ET.fromstring(fixed)
    except ET.ParseError:
        return None


def _txt(root, path, default="") -> str:
    """取文本。path 先按绝对路径找，找不到再按「任意深度」找。

    微信的 XML 是 `<msg><appmsg><title>..` 这种嵌套结构，直接 root.find('title')
    是找不到的，因此这里统一用 .// 兜底。
    """
    if root is None:
        return default
    for candidate in (path, ".//" + path.lstrip("./")):
        node = root.find(candidate)
        if node is not None and node.text is not None:
            return node.text
    return default


def _find(root, path):
    if root is None:
        return None
    for candidate in (path, ".//" + path.lstrip("./")):
        node = root.find(candidate)
        if node is not None:
            return node
    return None


def transfer_details(root):
    pay=_find(root,'wcpayinfo')
    subtype=_txt(pay,'paysubtype').strip()
    fee=_txt(pay,'feedesc').strip()
    amount=''
    match=re.fullmatch(r'([¥￥$€£]?)\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)\s*(?:元)?',fee) if len(fee)<=64 else None
    if match:
        try:
            number=Decimal(match.group(2).replace(',',''))
            symbol=match.group(1).replace('￥','¥') or '¥'
            amount=symbol+format(number,'.2f')
        except InvalidOperation:pass
    states={'1':('pending','待收款'),'3':('received','已收款'),'4':('refunded','已被退还')}
    state,label=states.get(subtype,('unknown','转账'))
    if state=='unknown':
        wording=' '.join(_txt(root,field) for field in ('title','des','receivertitle','sendertitle'))
        if any(word in wording for word in ('已被退还','已退还','已退款')):state,label='refunded','已被退还'
        elif '已收款' in wording:state,label='received','已收款'
    return {'amount':amount,'state':state,'status_text':label,'memo':_txt(pay,'pay_memo'),
            'pay_subtype':subtype,'amount_text':fee}


def location_details(root):
    node=_find(root,'location')
    if node is None:return {}
    attrs={name.lower():value for name,value in node.attrib.items()}
    result={'title':attrs.get('poiname') or attrs.get('label') or '位置',
            'description':attrs.get('label',''),'source_name':attrs.get('source') or '位置'}
    coordinates={}
    for name,fields,low,high in [('latitude',('x','latitude'),-90,90),('longitude',('y','longitude'),-180,180)]:
        try:
            value=float(next(attrs[field] for field in fields if field in attrs))
            if low<=value<=high:coordinates[name]=value
        except (ValueError,StopIteration):pass
    result['location']=coordinates
    return result


# ---------------------------------------------------------------------------
# 内容解码
# ---------------------------------------------------------------------------
def to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        b = bytes(value)
        if b[:4] == ZSTD_MAGIC:
            decoder = zstd_decompressor()
            if decoder is None:
                return ""
            try:
                return decoder.decompress(b, max_output_size=4 * 1024 * 1024).decode(
                    "utf-8", "ignore")
            except Exception:                            # noqa: BLE001
                return ""
        txt = b.decode("utf-8", "ignore")
        # 「短容器头 + 明文 + \x01\x00 尾」的裸文本
        start = txt.find("<")
        if 0 < start <= 24 and len(txt) > start:
            txt = txt[start:]
        end = txt.find("\x01\x00")
        if end > 0:
            txt = txt[:end]
        return txt
    return str(value)


def decode_content(message_content, compress_content) -> str:
    """按 4.x 规则取正文：ZSTD 解压 / compress_content / 裸文本。"""
    for blob in (message_content, compress_content):
        if isinstance(blob, (bytes, bytearray)) and bytes(blob)[:4] == ZSTD_MAGIC:
            t = to_text(blob)
            if t:
                return t
    for blob in (compress_content, message_content):
        t = to_text(blob)
        if t and t.strip():
            t = t.strip()
            # ET must decode XML entities after parsing. Unescaping here turns
            # escaped quoted-message XML into child elements and loses content.
            return t
    return ""


def _display_name(row) -> str:
    if not row:
        return ""
    for key in ("remark", "nick_name", "alias", "username"):
        v = row.get(key) if isinstance(row, dict) else None
        if v:
            return v
    return ""


class Wx4Data:
    """解密后数据的统一访问入口。"""

    def __init__(self, decrypted_dir: str, wxid: str = "", progress=None,
                 account_dir: str | None = None, *, identity_from=None):
        self.root = decrypted_dir
        self.wxid = wxid
        self.progress = progress or (lambda m: None)
        # 原始账号目录（含 msg/ 附件）。解密输出与微信数据不在同一棵树时由调用方
        # 显式指定；否则按 <decrypted_dir>/.. 猜。
        self._account_dir = account_dir
        self._conns: dict[str, sqlite3.Connection | None] = {}
        self._db_locations: dict[str, str] = {}
        self._tables: dict[int, set] = {}
        self._names_by_db: dict[sqlite3.Connection, dict] = {}
        self.contacts: dict[str, dict] = {}
        self.room_members: dict[str, list[str]] = {}
        self.rooms: dict[str, dict] = {}
        self.me: dict = {}
        self.msg_dbs: list[sqlite3.Connection] = []
        self.media_dbs: list[sqlite3.Connection] = []
        try:
            self._scan_dbs()
            if identity_from is None or identity_from.root != self.root:
                self._load_contacts()
                self._load_rooms()
            else:
                # Batch workers read the same snapshot. Identity lookups are
                # read-only, while the SQLite connections stay worker-local.
                self.contacts = identity_from.contacts
                self.rooms = identity_from.rooms
                self.room_members = identity_from.room_members
                self.me = identity_from.me
                self.wxid = identity_from.wxid
        except BaseException:
            self.close()
            raise

    # -- 库发现与连接 ------------------------------------------------------
    def _scan_dbs(self):
        msg_found: list[tuple[str, sqlite3.Connection]] = []
        media_found: list[tuple[str, sqlite3.Connection]] = []
        for rel in self._iter_db_rel():
            base = re.sub(r"\s*\([^)]*\)\.db$", ".db", os.path.basename(rel))
            if base not in ("contact.db", "session.db") and not re.fullmatch(r"(?:biz_)?message_\d*\.db", base):
                continue
            self._db_locations.setdefault(base, rel)
            con = self._open(rel)
            if con is None:
                raise sqlite3.DatabaseError("Unreadable snapshot shard")
            if re.fullmatch(r"(?:biz_)?message_\d*\.db", base):
                msg_found.append((rel, con))
            elif re.fullmatch(r"media_\d*\.db", base):
                media_found.append((rel, con))
        msg_found.sort(key=lambda x: x[0])
        media_found.sort(key=lambda x: x[0])
        self.msg_dbs = [c for _rel, c in msg_found]
        self.media_dbs = [c for _rel, c in media_found]
        self.progress("装载 %d 个消息库、%d 个语音库" % (len(self.msg_dbs), len(self.media_dbs)))

    def _open(self, rel: str):
        if rel in self._conns:
            return self._conns[rel]
        path = os.path.join(self.root, rel)
        con = None
        if os.path.exists(path):
            try:
                con = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
                con.text_factory = sqlite_text
                con.row_factory = sqlite3.Row
                self._tables[id(con)] = {
                    r[0] for r in con.execute(
                        "select name from sqlite_master where type='table'")}
            except sqlite3.Error:
                if con is not None:
                    con.close()
                con = None
        self._conns[rel] = con
        return con

    def _db_rel(self, name_no_ext: str) -> str | None:
        """精确匹配（忽略时间戳副本后缀）。"""
        return self._db_locations.get(name_no_ext + ".db")

    def _iter_db_rel(self):
        for root, _dirs, files in os.walk(self.root):
            for f in files:
                if f.endswith(".db"):
                    yield os.path.relpath(os.path.join(root, f), self.root)

    def tables_of(self, con) -> set:
        return self._tables.get(id(con), set())

    def close(self):
        for con in self._conns.values():
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
        self._conns.clear()
        self._db_locations.clear()
        self._tables.clear()
        self._names_by_db.clear()
        self.msg_dbs.clear()
        self.media_dbs.clear()

    # -- 联系人 ------------------------------------------------------------
    def _contact_con(self):
        rel = self._db_rel("contact")
        return self._open(rel) if rel else None

    def _load_contacts(self):
        con = self._contact_con()
        if con is None:
            self.progress("未找到 contact.db")
            return
        for table in ("contact", "stranger"):
            if table not in self.tables_of(con):
                continue
            try:
                # Optional columns differ between 4.x releases. A missing
                # description/avatar column must not discard every contact.
                rows = con.execute('select * from "%s"' % table)
            except sqlite3.Error:
                continue
            for r in rows:
                d = dict(r)
                for field in ('username','user_name','remark','nick_name','alias',
                              'big_head_url','small_head_url','description'):
                    if field in d and isinstance(d[field],bytes):
                        try:d[field]=d[field].decode('utf-8')
                        except UnicodeDecodeError:d[field]=''
                d["_table"] = table
                if d.get("id") is not None:
                    self.contacts.setdefault("#id:%s" % d["id"], d)
                username = d.get('username') or d.get('user_name') or ''
                if username:
                    d['username'] = username
                    self.contacts.setdefault(username, d)
        if self.wxid:
            # Older builds persisted the account-directory suffix as the wxid.
            if self.wxid not in self.contacts:
                actual = re.sub(r'_[0-9a-fA-F]{4}$', '', self.wxid)
                if actual in self.contacts:
                    self.wxid = actual
            self.me = self.contacts.get(self.wxid) or {}
        self.progress("装载 %d 条联系人记录" % len(self.contacts))

    def _load_rooms(self):
        con = self._contact_con()
        if con is None:
            return
        try:
            room_ids = {}
            for row in con.execute('SELECT * FROM chat_room'):
                room = dict(row)
                username = room.get('username') or room.get('user_name')
                if isinstance(username, str) and username.endswith('@chatroom'):
                    self.rooms[username] = room
                    if room.get('id') is not None:room_ids[room['id']] = username
            rows = con.execute("select room_id,member_id from chatroom_member").fetchall()
        except sqlite3.Error:
            return
        for r in rows:
            room = room_ids.get(r["room_id"])
            if not room:
                continue
            m = self.contacts.get("#id:%s" % r["member_id"])
            if m:
                self.room_members.setdefault(room, []).append(m["username"])
        self.progress("装载 %d 个群的成员列表" % len(self.room_members))

    # -- 名字 --------------------------------------------------------------
    def name_of(self, username: str) -> str:
        if not username:
            return ""
        n = _display_name(self.contacts.get(username)) or _display_name(self.rooms.get(username))
        if n:
            return n
        if username == self.wxid:
            return "我"
        return username

    def avatar_of(self, username: str) -> str:
        c = self.contacts.get(username) or {}
        return c.get("big_head_url") or c.get("small_head_url") or ""

    def session_display(self, username: str) -> str:
        n = self.name_of(username)
        if n == username and username.endswith("@chatroom"):
            members = self.room_members.get(username) or []
            if members:
                names = [self.name_of(m) for m in members[:3]]
                return "%s(%d人)" % ("、".join(names), len(members))
            return username.replace("@chatroom", "")
        return n

    # -- 会话 --------------------------------------------------------------
    def session_category(self, username):
        if username.endswith('@chatroom'):
            return 'group'
        contact = self.contacts.get(username) or {}
        try:
            verified = int(contact.get('verify_flag') or contact.get('verifyflag') or 0)
        except (ValueError, TypeError):
            verified = 0
        if username.startswith('gh_') or verified & 8:
            return 'official'
        if username.startswith('local-msg:') or username in {'filehelper', 'fmessage', 'medianote', 'newsapp', 'notification_messages', 'weixin', 'qqmail', 'tmessage'}:
            return 'other'
        return 'friend'

    def sessions(self) -> list[dict]:
        rel = self._db_rel("session")
        con = self._open(rel) if rel else None
        out = []
        rows = []
        if con is not None and "SessionTable" in self.tables_of(con):
            rows = con.execute("select * from SessionTable")
        for r in rows:
            d = dict(r)
            username = d.get("username") or ""
            if not username:
                continue
            out.append({
                "username": username,
                "display": self.session_display(username),
                "avatar_url": self.avatar_of(username),
                "unread": d.get("unread_count") or 0,
                "summary": to_text(d.get("summary"))[:120],
                "last_time": d.get("last_timestamp") or 0,
                "sort_time": d.get("sort_timestamp") or d.get("last_timestamp") or 0,
                "is_group": username.endswith("@chatroom"),
                "last_sender": d.get("last_msg_sender") or "",
                "last_type": d.get("last_msg_type") or 0,
            })
        out.extend(self._retained_sessions({row['username'] for row in out}))
        out.sort(key=lambda x: x["sort_time"], reverse=True)
        return out

    def _retained_sessions(self, existing):
        """Discover retained message tables independently of the current friend list."""
        candidates = {name for name in self.contacts if not name.startswith('#id:')}
        candidates.update(self.rooms)
        candidates.update(existing)
        shards = {}
        for con in self.msg_dbs:
            names = self._name2id(con)
            candidates.update(name for name in names.values() if isinstance(name, str) and name)
            for table in self.tables_of(con):
                if re.fullmatch(r'Msg_[0-9a-f]{32}', table):
                    shards.setdefault(table, []).append((con, names))
        identities = {self.msg_table_for(name): name for name in candidates}
        result = []
        for table, databases in sorted(shards.items()):
            username = identities.get(table, 'local-msg:' + table[4:])
            if username in existing:
                continue
            latest = None
            sender = ''
            for con, names in databases:
                cols = {row[1] for row in con.execute('PRAGMA table_info("' + table + '")')}
                if not {'create_time', 'message_content'} <= cols:
                    continue
                fields = ('create_time', 'local_type', 'message_content', 'compress_content', 'real_sender_id')
                select = ','.join('"' + field + '"' if field in cols else 'NULL AS "' + field + '"' for field in fields)
                order = 'create_time DESC' + (', local_id DESC' if 'local_id' in cols else '')
                row = con.execute('SELECT ' + select + ' FROM "' + table + '" ORDER BY ' + order + ' LIMIT 1').fetchone()
                if row is not None and (latest is None or (row['create_time'] or 0) > (latest['create_time'] or 0)):
                    latest = row
                    sender = names.get(row['real_sender_id'], '')
            if latest is None:
                continue
            timestamp = latest['create_time'] or 0
            kind = normalize_local_type(latest['local_type'])
            content = decode_content(latest['message_content'], latest['compress_content'])
            summary = self._describe({'type': kind, 'raw_type': latest['local_type'], 'content': content}, _xml(content))['text']
            display = self.session_display(username)
            if username.startswith('local-msg:'):
                display = '本地会话 · ' + table[4:12]
            result.append(dict(username=username, display=display, avatar_url=self.avatar_of(username),
                               unread=0, summary=summary[:120], last_time=timestamp, sort_time=timestamp,
                               is_group=username.endswith('@chatroom'), last_sender=sender, last_type=kind))
        return result

    # -- 消息 --------------------------------------------------------------
    @staticmethod
    def msg_table_for(username: str) -> str:
        if re.fullmatch(r'local-msg:[0-9a-f]{32}', username):
            return 'Msg_' + username[10:]
        return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()

    def _name2id(self, con) -> dict:
        if con in self._names_by_db:
            return self._names_by_db[con]
        try:
            self._names_by_db[con] = {r[0]: r[1] for r in con.execute("select rowid,user_name from Name2Id")}
        except sqlite3.Error:
            return {}
        return self._names_by_db[con]

    def has_messages(self, username: str) -> bool:
        t = self.msg_table_for(username)
        for con in self.msg_dbs:
            if t in self.tables_of(con):
                return True
        return False

    def _build_msg(self, r, id2name, session, shard) -> dict:
        raw_type = r["local_type"]
        mtype = normalize_local_type(raw_type)
        content = decode_content(r["message_content"], r["compress_content"])
        sender = id2name.get(r["real_sender_id"], "")
        try:
            time_str = (datetime.fromtimestamp(r['create_time'], WECHAT_TIME_ZONE).strftime('%Y-%m-%d %H:%M:%S')
                        if r['create_time'] else '')
        except (ValueError, OverflowError, OSError, TypeError):
            time_str = ''
        # A group wire body begins with the sender's actual username, which
        # may be a legacy custom ID rather than wxid_*. Strip only a verified
        # identity; ordinary/private text such as "Note:\n..." must survive.
        if session.endswith('@chatroom') and "\n" in content[:256]:
            head,rest=content.split('\n',1);head=head.rstrip('\r')
            if head.endswith(':'):
                maybe=head[:-1]
                if re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]{1,190}',maybe):
                    known=maybe==sender or maybe in self.contacts or maybe in id2name.values() or maybe in self.room_members.get(session,())
                    alias=(self.contacts.get(sender) or {}).get('alias') if sender else ''
                    recognizable=not sender and (maybe.startswith('wxid_') or maybe.endswith('@openim'))
                    if known or maybe==alias or recognizable:
                        if not sender:sender=maybe
                        content=rest
        msg = {
            "local_id": r["local_id"],
            # SQLite IDs exceed JavaScript's safe integer range. Preserve exact
            # strings so reply anchors and resource lookup use the same ID.
            "server_id": str(r["server_id"] or ''),
            "shard": shard,
            "type": mtype,
            "raw_type": raw_type,
            "type_name": TYPE_NAMES.get(mtype, "其他(%s)" % mtype),
            "create_time": r["create_time"] or 0,
            "time_str": time_str,
            "sender_wxid": sender,
            "sender": self.name_of(sender) if sender else ("系统" if mtype in (10000, 10002) else "未知发送者"),
            "avatar_url": self.avatar_of(sender),
            "is_sender": bool(sender) and sender == self.wxid,
            "content": content,
            "session": session,
        }
        root = None if mtype in (1, 3, 43, 62, 50) else _xml(content)
        msg.update(self._describe(msg, root))
        return msg

    # -- 按类型生成可读文本 ------------------------------------------------
    def _describe(self, msg: dict, root) -> dict:
        mtype = msg["type"]
        content = msg["content"]
        out = {"text": content, "extra": {}}
        if mtype == 1:
            out["kind"] = "text"
        elif mtype == 3:
            out["kind"] = "image"
            out["text"] = "[图片]"
        elif mtype in (43, 62):
            out["kind"] = "video"
            out["text"] = "[视频]"
        elif mtype == 34:
            out["kind"] = "voice"
            sec = _txt(root, "voicelength")
            out["extra"]["voice_length"] = sec
            dur = ""
            if sec.isdigit():
                dur = "%d\"" % (int(sec) // 1000)
            out["text"] = "[语音%s]" % dur
        elif mtype in (47, 11000):
            out["kind"] = "emoji"
            out["text"] = "[动画表情]"
            game=describe_game(root)
            if game:
                out['extra']['game_emoji']=game;out['text']='['+game['label']+']'
        elif mtype == 42:
            out["kind"] = "card"
            out["text"] = "[名片] %s" % _txt(root, "nickname")
        elif mtype == 48:
            out["kind"] = "location"
            out['extra'].update(location_details(root))
            out["text"] = "[位置] " + ' · '.join(v for v in (out['extra'].get('title'),out['extra'].get('description')) if v)
        elif mtype == 50:
            out["kind"] = "voip"
            out["text"] = "[音视频通话]"
        elif mtype in (10000,10002):
            out["kind"] = "system"
            out["text"] = self._system_text(root, content, self.name_of)
        elif mtype in (49,11001,11002) or (mtype!=1 and '<appmsg' in content):
            return self._describe_appmsg(msg, out, root)
        else:
            out["kind"] = "other"
            out["text"] = "[%s]" % (msg.get("type_name") or TYPE_NAMES.get(mtype, "其他(%s)" % mtype))
        return out

    @staticmethod
    def _system_text(root, content: str, name_of=None) -> str:
        if root is None:
            if re.match(r'(?:<\?xml[^>]*>\s*)?<sysmsg\b', content.lstrip()):
                return '[系统消息内容不完整]'
            return content or "[系统消息]"

        def readable(node):
            value=''.join(node.itertext()).strip() if node is not None else ''
            # Rich-text CDATA is reduced to text before inserting nicknames,
            # so a nickname containing angle brackets stays literal text.
            fragment=_xml('<root>'+value+'</root>') if '<' in value else None
            return ''.join(fragment.itertext()).strip() if fragment is not None else value

        replacement=readable(_find(root,'replacemsg'))
        if replacement:return replacement
        container=_find(root,'content_template')
        if container is None:container=root
        plain=readable(container.find('plain'))
        if plain:return plain
        template=readable(_find(container,'template'))
        if template:
            values={}
            for link in container.findall('.//link_list/link'):
                name=link.get('name')
                if not name:continue
                members=link.findall('./memberlist/member')
                if members:
                    names=[]
                    for member in members:
                        username=member.findtext('username','')
                        label=member.findtext('nickname') or member.findtext('displayname')
                        names.append(label or (name_of(username) if name_of and username else username) or '群成员')
                    values[name]=link.findtext('separator','、').join(names)
                else:
                    for field in ('plain','title','nickname','text'):
                        value=readable(_find(link,field))
                        if value:
                            values[name]=value
                            break

            def substitute(match):
                name=match.group(1) or match.group(2)
                if name in values:return values[name] or '[未识别内容]'
                # Some system templates (e.g. pats) store names directly,
                # rather than in a profile link list.
                value=container.findtext('.//'+name,'')
                if value and name in ('username','fromusername','pattedusername','tousername') and name_of:
                    value=name_of(value)
                return value or '[未识别内容]'

            return re.sub(r'\$([A-Za-z_][A-Za-z0-9_]*)\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}', substitute, template)
        for name in ('content','plain','text','summary'):
            value=readable(_find(root,name))
            if value:return value
        return '[暂不支持的系统消息]'

    def _describe_appmsg(self, msg: dict, out: dict, root) -> dict:
        content = msg["content"]
        if root is None:
            plain = bool(content.strip()) and not content.lstrip().startswith('<')
            out["kind"] = "text" if plain else "other"
            out["text"] = content if plain else "[应用消息]"
            return out
        appmsg = root if root.tag == 'appmsg' else _find(root, 'appmsg')
        if appmsg is not None:
            root = appmsg
        # Descendant <type>/<url> nodes can belong to a quoted message.
        # Only the outer appmsg determines this message's presentation.
        sub = root.findtext('type', '')
        raw_sub = (int(msg.get('raw_type') or 0) >> 32) & 0xffffffff
        try:
            sub_i = int(sub)
        except (TypeError, ValueError):
            sub_i = raw_sub
        if root.find('refermsg') is not None and (not sub or raw_sub == 57):
            sub_i = 57
        title = root.findtext('title', '')
        desc = root.findtext('des', '')
        url = root.findtext('url', '')
        # WeChat 4.x also stores pats as appmsg 62. Some versions only save a title.
        if sub_i == 62:
            pat = root.find('pat')
            if pat is not None or ('拍了拍' in title and not url.strip() and root.find('finderFeed') is None):
                text = title.strip() or self._system_text(pat, content, self.name_of)
                out.update(kind='system', text=text)
                return out
        if sub_i == 1:
            out.update(kind='text', text=title or desc or content, extra={})
            return out
        kind = APPMSG_SUBTYPE.get(sub_i, "应用消息(%s)" % sub)
        out["extra"].update({"appmsg_type": sub_i, "title": title, "url": url,
                            'description': desc, 'thumbnail_url': _txt(root, 'thumburl'),
                            'source_name': _txt(root, 'sourcedisplayname') or _txt(root, 'appname'),
                            'source_icon_url':_txt(root,'sourceiconurl') or _txt(root,'appinfo/iconurl') or _txt(root,'appinfo/appiconurl') or _txt(root,'weappiconurl')})
        mini = _find(root, 'weappinfo')
        if mini is not None:
            out['extra']['miniprogram'] = {
                k: _txt(mini, p) for k,p in [('username','username'),('appid','appid'),
                ('page_path','pagepath'),('icon_url','weappiconurl'),('version','version')]}

        if sub_i == 57:
            refer = _find(root, "refermsg")
            out["kind"] = "quote"
            if refer is not None:
                rname = _txt(refer, "displayname")
                out["extra"]["refer_from"] = _txt(refer, "fromusr")
                raw_quote=_txt(refer,'content')
                try:quote_type=int(_txt(refer,'type') or 1)
                except ValueError:quote_type=1
                rtext=(self._system_text(_xml(raw_quote),raw_quote,self.name_of) if normalize_local_type(quote_type) in (10000,10002)
                       else self._refer_text(raw_quote))
                msg['_quote']={'sender':rname,'sender_wxid':_txt(refer,'fromusr'),
                    'server_id':_txt(refer,'svrid') or _txt(refer,'msgid'),
                    'type':quote_type,'content':raw_quote,'text':rtext,
                    'create_time':_txt(refer,'createtime')}
                out['extra']['reply']={k:v for k,v in msg['_quote'].items() if k!='content'}
                out["text"] = title or '[引用回复]'
            else:
                out["text"] = title or "[引用消息]"
            return out

        if sub_i in (19, 20, 7, 14):
            rec = _find(root, "recorditem")
            items = []
            if rec is not None:
                payload=rec.text if rec.text and rec.text.strip() else ET.tostring(rec,encoding='unicode')
                msg['_forward_xml']=payload
                inner = _xml(payload)
                if inner is not None:
                    listing=_find(inner,'datalist')
                    items = (listing if listing is not None else inner).findall('dataitem')
            out["kind"] = "chatrecord"
            out['extra']['forward_count']=len(items)
            out['extra']['forward_preview'] = [label[:100] for item in items[:3]
                                               if (label := _txt(item, "datadesc") or _txt(item, "sourcename"))]
            out["text"] = "[聊天记录] " + (title or '转发的聊天记录')
            return out

        if sub_i == 6:
            attach = _find(root, "appattach")
            fname = _txt(attach, "filename") if attach is not None else ""
            size = _txt(attach, "totallen") if attach is not None else ""
            out["kind"] = "file"
            out["extra"].update({"filename": fname or title, "filesize": size})
            out["text"] = "[文件] %s" % (fname or title or desc)
            return out
        if sub_i==8:
            out['kind']='emoji';out['text']=title or '[动画表情]'
            game=describe_game(root)
            if game:out['extra']['game_emoji']=game;out['text']='['+game['label']+']'
            return out

        if sub_i in (2000,2001):
            # Payment action URLs can carry transaction credentials. History
            # cards retain display fields, never an actionable payment ticket.
            out['extra'].pop('url',None)
            transfer=transfer_details(root)
            if sub_i==2000 or transfer['pay_subtype'] or transfer['amount']:
                out['kind']='transfer';out['extra']['transfer']=transfer
                out['text']='[微信转账] '+' · '.join(v for v in (transfer['amount'],transfer['status_text'],transfer['memo']) if v)
            else:
                out['kind']='hongbao';out['text']='[微信红包] '+(title or _txt(root,'sendertitle') or desc)
            return out

        simple = {
            2003: ("hongbao", "[微信红包]"), 5: ("link", "[链接]"),
            33: ("miniprogram", "[小程序]"), 36: ("miniprogram", "[小程序]"),
            44: ("miniprogram", "[小程序]"), 63: ("live", "[直播]"),
            88: ("live", "[直播]"), 51: ("live", "[直播]"),
            11: ("live", "[直播]"), 87: ("announce", "[群公告]"),
        }
        if sub_i in simple:
            k, label = simple[sub_i]
            out["kind"] = k
            tail = ' · '.join(v for v in (title, desc, url) if v)
            if k=='miniprogram':
                mini=out['extra'].get('miniprogram',{})
                tail+='\n'+' · '.join(v for v in (mini.get('appid'),mini.get('username'),mini.get('page_path')) if v)
            out["text"] = "%s %s" % (label, tail)
            return out

        out["kind"] = "appmsg"
        out["text"] = "[%s] %s %s" % (kind, title, desc)
        return out

    @staticmethod
    def _refer_text(rtext: str) -> str:
        if not rtext:
            return ""
        root = _xml(rtext)
        if root is not None:
            t = _txt(root, "title")
            if t:
                return t
            # Never surface raw media XML (which can contain CDN AES keys) in
            # the public reply metadata. Structured resource resolution follows.
            return '[资源消息]'
        return rtext
