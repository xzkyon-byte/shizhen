# -*- coding: utf-8 -*-
"""拾帧 · 素材库 / 订阅 存储层（SQLite）。

参考 Captae 的 library/subscriptions 逻辑：
- assets：下载完成的视频自动入库，按标题/作者/平台/标签搜索；
- tags：给素材打标签；
- subs / sub_items：订阅频道与播放列表，记录发现的新作品（new/queued/done/failed/skipped/old）。
"""
import os
import sys
import time
import sqlite3
import threading
from pathlib import Path


def _config_dir():
    """与 app.py 保持一致：Windows %APPDATA%\\Shizhen，macOS ~/Library/Application Support/Shizhen，Linux ~/.config/Shizhen。"""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "Shizhen"


CONFIG_DIR = _config_dir()
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = CONFIG_DIR / "library.db"
THUMB_DIR = CONFIG_DIR / "library_thumbs"
THUMB_DIR.mkdir(parents=True, exist_ok=True)

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT UNIQUE NOT NULL,
  url TEXT DEFAULT '',
  title TEXT DEFAULT '',
  uploader TEXT DEFAULT '',
  platform TEXT DEFAULT '',
  duration REAL DEFAULT 0,
  width INTEGER DEFAULT 0,
  height INTEGER DEFAULT 0,
  size INTEGER DEFAULT 0,
  thumb TEXT DEFAULT '',
  file_format TEXT DEFAULT '',
  live INTEGER DEFAULT 0,
  clip INTEGER DEFAULT 0,
  parent_id INTEGER DEFAULT 0,
  section TEXT DEFAULT '',
  task_id TEXT DEFAULT '',
  created_at REAL DEFAULT 0,
  updated_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tags (
  asset_id INTEGER NOT NULL,
  tag TEXT NOT NULL,
  PRIMARY KEY (asset_id, tag)
);
CREATE TABLE IF NOT EXISTS subs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT NOT NULL,
  list_key TEXT UNIQUE,
  title TEXT DEFAULT '',
  kind TEXT DEFAULT 'channel',
  platform TEXT DEFAULT '',
  auto_download INTEGER DEFAULT 0,
  quality TEXT DEFAULT 'best',
  created_at REAL DEFAULT 0,
  last_check REAL DEFAULT 0,
  fail_count INTEGER DEFAULT 0,
  last_error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sub_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sub_id INTEGER NOT NULL,
  item_key TEXT NOT NULL,
  url TEXT DEFAULT '',
  title TEXT DEFAULT '',
  duration REAL DEFAULT 0,
  views INTEGER DEFAULT 0,
  thumb TEXT DEFAULT '',
  status TEXT DEFAULT 'new',
  task_id TEXT DEFAULT '',
  asset_id INTEGER DEFAULT 0,
  error TEXT DEFAULT '',
  seen_at REAL DEFAULT 0,
  UNIQUE(sub_id, item_key)
);
CREATE INDEX IF NOT EXISTS idx_assets_created ON assets(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sub_items_status ON sub_items(status);
"""


def _conn():
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=6000")
    except Exception:
        pass
    return c


def init_db():
    with _LOCK:
        c = _conn()
        try:
            c.executescript(SCHEMA)
            c.commit()
        finally:
            c.close()


def _rows(rows):
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 素材库
# ---------------------------------------------------------------------------
def add_asset(data):
    """插入或更新素材（按 path 唯一）；返回 asset id。"""
    path = str(data.get("path") or "").strip()
    if not path:
        return 0
    now = time.time()
    fields = {
        "path": path,
        "url": str(data.get("url") or "")[:2048],
        "title": str(data.get("title") or "")[:500],
        "uploader": str(data.get("uploader") or "")[:200],
        "platform": str(data.get("platform") or "")[:100],
        "duration": float(data.get("duration") or 0),
        "width": int(data.get("width") or 0),
        "height": int(data.get("height") or 0),
        "size": int(data.get("size") or 0),
        "thumb": str(data.get("thumb") or "")[:64],
        "file_format": str(data.get("file_format") or "")[:20],
        "live": 1 if data.get("live") else 0,
        "clip": 1 if data.get("clip") else 0,
        "parent_id": int(data.get("parent_id") or 0),
        "section": str(data.get("section") or "")[:60],
        "task_id": str(data.get("task_id") or "")[:40],
    }
    with _LOCK:
        c = _conn()
        try:
            row = c.execute("SELECT id FROM assets WHERE path=?", (path,)).fetchone()
            if row:
                aid = int(row["id"])
                sets = ", ".join(f"{k}=?" for k in fields if k != "path")
                vals = [fields[k] for k in fields if k != "path"] + [now, aid]
                c.execute(f"UPDATE assets SET {sets}, updated_at=? WHERE id=?", vals)
            else:
                cols = list(fields.keys()) + ["created_at", "updated_at"]
                vals = [fields[k] for k in fields] + [now, now]
                cur = c.execute(
                    f"INSERT INTO assets ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", vals)
                aid = int(cur.lastrowid)
            c.commit()
            return aid
        finally:
            c.close()


def update_asset(asset_id, **fields):
    allowed = {"title", "uploader", "platform", "duration", "width", "height", "size",
               "thumb", "file_format", "live", "clip", "parent_id", "section", "url"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals += [time.time(), int(asset_id)]
    with _LOCK:
        c = _conn()
        try:
            c.execute(f"UPDATE assets SET {', '.join(sets)}, updated_at=? WHERE id=?", vals)
            c.commit()
        finally:
            c.close()


def get_asset(asset_id):
    c = _conn()
    try:
        row = c.execute("SELECT * FROM assets WHERE id=?", (int(asset_id),)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["tags"] = [r["tag"] for r in c.execute("SELECT tag FROM tags WHERE asset_id=? ORDER BY tag", (d["id"],))]
        return d
    finally:
        c.close()


def find_by_url(url):
    """素材库里是否已有同一链接的完整视频（不含切片/直播录像）。"""
    url = str(url or "").strip()
    if not url:
        return None
    base = url.split("#")[0].rstrip("/")
    c = _conn()
    try:
        row = c.execute(
            "SELECT * FROM assets WHERE clip=0 AND live=0 AND url!='' AND (url=? OR url=? OR url LIKE ?) "
            "ORDER BY id DESC LIMIT 1",
            (url, base, base + "?%"),
        ).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def list_assets(q="", platform="", limit=120, offset=0, sort="new"):
    where, args = [], []
    q = str(q or "").strip()
    if q:
        like = f"%{q}%"
        where.append(
            "(a.title LIKE ? OR a.uploader LIKE ? OR a.platform LIKE ? OR a.path LIKE ? "
            "OR EXISTS (SELECT 1 FROM tags t WHERE t.asset_id=a.id AND t.tag LIKE ?))")
        args += [like, like, like, like, like]
    if platform:
        where.append("a.platform=?")
        args.append(platform)
    w = (" WHERE " + " AND ".join(where)) if where else ""
    order = "a.created_at DESC, a.id DESC" if sort != "old" else "a.created_at ASC, a.id ASC"
    with _LOCK:
        c = _conn()
        try:
            total = c.execute(f"SELECT COUNT(*) n FROM assets a{w}", args).fetchone()["n"]
            rows = c.execute(f"SELECT a.* FROM assets a{w} ORDER BY {order} LIMIT ? OFFSET ?",
                             args + [int(limit), int(offset)]).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                d["tags"] = [t["tag"] for t in c.execute("SELECT tag FROM tags WHERE asset_id=? ORDER BY tag", (d["id"],))]
                items.append(d)
            return items, int(total)
        finally:
            c.close()


def list_asset_platforms():
    c = _conn()
    try:
        rows = c.execute(
            "SELECT platform, COUNT(*) n FROM assets WHERE platform!='' GROUP BY platform ORDER BY n DESC").fetchall()
        return [{"platform": r["platform"], "count": int(r["n"])} for r in rows]
    finally:
        c.close()


def find_by_path(path):
    c = _conn()
    try:
        r = c.execute("SELECT id FROM assets WHERE path=?", (str(path),)).fetchone()
        return int(r["id"]) if r else None
    finally:
        c.close()


def delete_asset(asset_id):
    """只从素材库移除记录，不动磁盘文件。返回被移除的素材。"""
    asset = get_asset(asset_id)
    if not asset:
        return None
    with _LOCK:
        c = _conn()
        try:
            c.execute("DELETE FROM tags WHERE asset_id=?", (int(asset_id),))
            c.execute("DELETE FROM assets WHERE id=?", (int(asset_id),))
            c.commit()
        finally:
            c.close()
    return asset


def add_tag(asset_id, tag):
    tag = str(tag or "").strip()[:40]
    if not tag:
        return []
    with _LOCK:
        c = _conn()
        try:
            c.execute("INSERT OR IGNORE INTO tags (asset_id, tag) VALUES (?,?)", (int(asset_id), tag))
            c.commit()
            return [r["tag"] for r in c.execute("SELECT tag FROM tags WHERE asset_id=? ORDER BY tag", (int(asset_id),))]
        finally:
            c.close()


def remove_tag(asset_id, tag):
    with _LOCK:
        c = _conn()
        try:
            c.execute("DELETE FROM tags WHERE asset_id=? AND tag=?", (int(asset_id), str(tag or "").strip()))
            c.commit()
            return [r["tag"] for r in c.execute("SELECT tag FROM tags WHERE asset_id=? ORDER BY tag", (int(asset_id),))]
        finally:
            c.close()


# ---------------------------------------------------------------------------
# 订阅
# ---------------------------------------------------------------------------
def _sub_with_counts(c, row):
    d = dict(row)
    try:
        counts = {r["status"]: r["n"] for r in c.execute(
            "SELECT status, COUNT(*) n FROM sub_items WHERE sub_id=? GROUP BY status", (d["id"],))}
    except Exception:
        counts = {}
    d["counts"] = counts
    d["new_count"] = counts.get("new", 0) + counts.get("failed", 0)
    d["total"] = sum(counts.values())
    return d


def add_sub(url, list_key, title, kind, platform, items, auto_download=False, quality="best"):
    """新增订阅：当前列表里的条目全部记为 old（看过），返回 (sub_id, added)。"""
    now = time.time()
    with _LOCK:
        c = _conn()
        try:
            if list_key:
                row = c.execute("SELECT id FROM subs WHERE list_key=?", (list_key,)).fetchone()
                if row:
                    return int(row["id"]), False
            cur = c.execute(
                "INSERT INTO subs (url, list_key, title, kind, platform, auto_download, quality, created_at, last_check) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, list_key or url, str(title or "")[:300], kind or "channel", platform or "",
                 1 if auto_download else 0, quality if quality in ("best", "1080", "720", "540") else "best", now, now))
            sid = int(cur.lastrowid)
            for it in items or []:
                key = str(it.get("key") or it.get("url") or "")
                if not key:
                    continue
                c.execute(
                    "INSERT OR IGNORE INTO sub_items (sub_id, item_key, url, title, duration, views, thumb, status, seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (sid, key[:300], str(it.get("url") or "")[:2048], str(it.get("title") or "")[:400],
                     float(it.get("duration") or 0), int(it.get("views") or 0), str(it.get("thumb") or "")[:2048],
                     "old", now))
            c.commit()
            return sid, True
        finally:
            c.close()


def list_subs():
    c = _conn()
    try:
        rows = c.execute("SELECT * FROM subs ORDER BY id DESC").fetchall()
        return [_sub_with_counts(c, r) for r in rows]
    finally:
        c.close()


def get_sub(sub_id):
    c = _conn()
    try:
        row = c.execute("SELECT * FROM subs WHERE id=?", (int(sub_id),)).fetchone()
        return _sub_with_counts(c, row) if row else None
    finally:
        c.close()


def update_sub(sub_id, **fields):
    allowed = {"title", "auto_download", "quality", "last_check", "fail_count", "last_error", "platform", "kind", "url", "list_key"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            if k == "auto_download":
                v = 1 if v else 0
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals.append(int(sub_id))
    with _LOCK:
        c = _conn()
        try:
            c.execute(f"UPDATE subs SET {', '.join(sets)} WHERE id=?", vals)
            c.commit()
        finally:
            c.close()


def delete_sub(sub_id):
    with _LOCK:
        c = _conn()
        try:
            c.execute("DELETE FROM sub_items WHERE sub_id=?", (int(sub_id),))
            c.execute("DELETE FROM subs WHERE id=?", (int(sub_id),))
            c.commit()
        finally:
            c.close()


def add_sub_items(sub_id, entries):
    """登记一次检查发现的新条目；已存在的不动。返回新插入的条目列表。"""
    now = time.time()
    new_rows = []
    with _LOCK:
        c = _conn()
        try:
            for it in entries or []:
                key = str(it.get("key") or it.get("url") or "")
                if not key:
                    continue
                cur = c.execute(
                    "INSERT OR IGNORE INTO sub_items (sub_id, item_key, url, title, duration, views, thumb, status, seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (int(sub_id), key[:300], str(it.get("url") or "")[:2048], str(it.get("title") or "")[:400],
                     float(it.get("duration") or 0), int(it.get("views") or 0), str(it.get("thumb") or "")[:2048],
                     "new", now))
                if cur.rowcount:
                    new_rows.append(dict(c.execute("SELECT * FROM sub_items WHERE id=?", (cur.lastrowid,)).fetchone()))
            c.commit()
            return new_rows
        finally:
            c.close()


def list_sub_items(status=None, sub_id=None, limit=300):
    where, args = [], []
    if status:
        where.append("i.status=?")
        args.append(status)
    if sub_id:
        where.append("i.sub_id=?")
        args.append(int(sub_id))
    w = (" WHERE " + " AND ".join(where)) if where else ""
    c = _conn()
    try:
        rows = c.execute(
            f"SELECT i.*, s.title AS sub_title, s.platform AS sub_platform, s.quality AS sub_quality "
            f"FROM sub_items i LEFT JOIN subs s ON s.id=i.sub_id {w} "
            f"ORDER BY i.id DESC LIMIT ?", args + [int(limit)]).fetchall()
        return _rows(rows)
    finally:
        c.close()


def get_sub_item(item_id):
    c = _conn()
    try:
        row = c.execute("SELECT * FROM sub_items WHERE id=?", (int(item_id),)).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def set_sub_item(item_id, **fields):
    allowed = {"status", "task_id", "asset_id", "error", "title", "url", "thumb"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals.append(int(item_id))
    with _LOCK:
        c = _conn()
        try:
            c.execute(f"UPDATE sub_items SET {', '.join(sets)} WHERE id=?", vals)
            c.commit()
        finally:
            c.close()


def count_new_sub_items():
    c = _conn()
    try:
        row = c.execute("SELECT COUNT(*) n FROM sub_items WHERE status IN ('new','failed')").fetchone()
        return int(row["n"]) if row else 0
    finally:
        c.close()


def reset_stale_queued():
    """启动时把没有对应任务在跑的 queued 条目改回 new。"""
    with _LOCK:
        c = _conn()
        try:
            c.execute("UPDATE sub_items SET status='new', task_id='' WHERE status='queued'")
            c.commit()
        finally:
            c.close()


init_db()
