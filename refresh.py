"""Confirm publication of a different Moect snapshot before opening any database."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import time

from mcp.server.fastmcp.exceptions import ToolError

import wx


_HISTORY = re.compile(r"(?:contact|session|(?:biz_)?message_\d*)(?:\s*\([^)]*\))?\.db(?:-wal)?$", re.I)


def _manifest(root):
    # Portable archives can be updated in place. A zero-byte WAL can be created
    # by a reader and must not invalidate its own cursor.
    items = []
    for directory, _, names in os.walk(root):
        for name in names:
            if _HISTORY.fullmatch(name):
                path = os.path.join(directory, name)
                stat = os.stat(path)
                if stat.st_size or not name.endswith("-wal"):
                    items.append((path, stat.st_size, stat.st_mtime_ns))
    return sorted(items)


def snapshot(config: Path) -> dict:
    try:
        library = json.loads(config.read_text(encoding="utf-8-sig")).get("library")
        root = Path(library["root"])
        if not root.is_absolute() or not root.is_dir():
            raise ValueError()
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise ToolError("快照不可用。请先在 Moect 连接微信或打开本地备份。") from exc
    account = library.get("account_dir") or ""
    wxid = library.get("wxid") or ""
    imported = library.get("imported_at") or None
    try:
        identity = json.dumps([str(root), wxid, account, imported, _manifest(root)]).encode()
    except OSError as exc:
        raise ToolError("快照文件正在更换，请稍后重试。") from exc
    return dict(root=str(root), wxid=wxid, account=account, imported_at=imported,
                revision=hashlib.sha256(identity).hexdigest()[:24])


def public_info(lib: dict) -> dict:
    return dict(revision=lib["revision"], imported_at=lib["imported_at"],
                source="desktop" if lib["account"] else "backup")


def refresh(config: Path, timeout: int = 45) -> dict:
    original = snapshot(config)
    if not original["account"] or not original["wxid"]:
        raise ToolError("当前为离线备份或账号未知。请连接微信，或指定 refresh_first=false 分析现有快照。")
    started = time.monotonic()
    try:
        code = wx.run_script("refresh.ps1", min(15, timeout)).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ToolError("无法确认 Moect 刷新操作，请检查桌面端。") from exc
    if code == 11:
        raise ToolError("请保留一个已连接微信的 Moect 桌面窗口。")
    if code == 12:
        raise ToolError("请打开 Moect 的「会话」页，确保能看到「重新连接并整理微信」按钮。")
    if code not in (0, 13):
        raise ToolError("无法操作 Moect 刷新按钮，请检查桌面端版本与权限。")
    # A disabled button may indicate another refresh is in progress. Join its wait.
    while time.monotonic() - started < timeout:
        current = snapshot(config)
        if any(current[k] != original[k] for k in ("account", "wxid")):
            raise ToolError("账号已切换，已中止本次读取。")
        if current["root"] != original["root"]:
            return current
        time.sleep(0.5)
    raise ToolError("等待新快照超时，未使用旧数据。请检查 Moect 任务和 history_status，确认更新后再读取。")
