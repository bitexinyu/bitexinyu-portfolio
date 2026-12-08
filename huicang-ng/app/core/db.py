"""SQLite 存储层：连接工厂、schema、迁移、批量写入。

关键优化：WAL + 批量事务。原件每张图一次 DB_LOCK + 多次查询，
这里扫描结束统一 executemany，一次事务落地。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterable, Iterator

from .config import settings

_write_lock = threading.RLock()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS images (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    path        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    folder      TEXT,
    size        INTEGER NOT NULL DEFAULT 0,
    w           INTEGER NOT NULL DEFAULT 0,
    h           INTEGER NOT NULL DEFAULT 0,
    mtime       REAL NOT NULL DEFAULT 0,
    dhash       TEXT,
    feat        TEXT,
    tags        TEXT NOT NULL DEFAULT '',
    char        TEXT NOT NULL DEFAULT '',
    char_conf   REAL NOT NULL DEFAULT 0,
    series      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',   -- folder|clf|embed|wd3|manual
    rating      INTEGER NOT NULL DEFAULT 0,
    deleted     INTEGER NOT NULL DEFAULT 0,
    added       REAL NOT NULL DEFAULT 0,
    updated     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_images_folder ON images(folder);
CREATE INDEX IF NOT EXISTS idx_images_char ON images(char);
CREATE INDEX IF NOT EXISTS idx_images_mtime ON images(mtime);
CREATE INDEX IF NOT EXISTS idx_images_deleted ON images(deleted);
CREATE INDEX IF NOT EXISTS idx_images_dhash ON images(dhash);

CREATE TABLE IF NOT EXISTS folders (
    path      TEXT PRIMARY KEY,
    enabled   INTEGER NOT NULL DEFAULT 1,
    added     REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    kind  TEXT NOT NULL,
    meta  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);

CREATE TABLE IF NOT EXISTS schema_meta (
    version INTEGER PRIMARY KEY
);
"""

# 迁移脚本：按版本顺序执行，幂等
MIGRATIONS: dict[int, str] = {
    # 1: 角色标签冲突标记。文件夹名推出来的角色，被 AI 复核判定不一致时
    #    不自动改写（用户的目录结构总体是可靠的），但要把可疑标出来。
    1: "ALTER TABLE images ADD COLUMN char_flag INTEGER NOT NULL DEFAULT 0;",
}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(settings.db_path), timeout=60, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def init_db() -> None:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock, connect() as conn:
        conn.executescript(SCHEMA)
        row = conn.execute("SELECT MAX(version) v FROM schema_meta").fetchone()
        cur = row["v"] or 0
        for ver in sorted(MIGRATIONS):
            if ver > cur:
                conn.executescript(MIGRATIONS[ver])
                conn.execute("INSERT INTO schema_meta(version) VALUES(?)", (ver,))
                cur = ver


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """写事务：串行化 + 自动提交/回滚。"""
    with _write_lock, connect() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def get_setting(key: str, default: str = "") -> str:
    with connect() as conn:
        row = conn.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_setting(key: str, value: str) -> None:
    with write_tx() as conn:
        conn.execute(
            "INSERT INTO settings(k,v) VALUES(?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, str(value)),
        )


def log_event(kind: str, meta: str = "") -> None:
    import time
    with write_tx() as conn:
        conn.execute(
            "INSERT INTO events(ts,kind,meta) VALUES(?,?,?)",
            (time.time(), kind, meta[:500]),
        )


UPSERT_IMAGE = """
INSERT INTO images(path,name,folder,size,w,h,mtime,dhash,feat,tags,char,char_conf,series,source,added,updated)
VALUES(:path,:name,:folder,:size,:w,:h,:mtime,:dhash,:feat,:tags,:char,:char_conf,:series,:source,:added,:updated)
ON CONFLICT(path) DO UPDATE SET
  name=excluded.name, folder=excluded.folder, size=excluded.size,
  w=excluded.w, h=excluded.h, mtime=excluded.mtime,
  dhash=COALESCE(excluded.dhash, images.dhash),
  feat=COALESCE(excluded.feat, images.feat),
  tags=excluded.tags, char=excluded.char, char_conf=excluded.char_conf,
  series=excluded.series, source=excluded.source, updated=excluded.updated,
  char_flag=0, deleted=0
"""


def upsert_images(rows: Iterable[dict]) -> int:
    """批量写入。rows 是可迭代的 dict。"""
    rows = list(rows)
    if not rows:
        return 0
    with write_tx() as conn:
        conn.executemany(UPSERT_IMAGE, rows)
    return len(rows)


def mark_deleted(paths: Iterable[str]) -> int:
    paths = list(paths)
    if not paths:
        return 0
    with write_tx() as conn:
        conn.executemany(
            "UPDATE images SET deleted=1 WHERE path=?",
            [(p,) for p in paths],
        )
    return len(paths)


def fingerprint_map() -> dict[str, tuple[float, int]]:
    """返回 {path: (mtime, size)}，用于扫描前增量预筛，避免重复推理。"""
    with connect() as conn:
        rows = conn.execute("SELECT path, mtime, size FROM images WHERE deleted=0").fetchall()
    return {r["path"]: (r["mtime"] or 0, r["size"] or 0) for r in rows}


def image_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("feat", "dhash"):
        d.pop(k, None)  # 特征字段不下发前端
    # 中文显示标签：保留英文原值 tags 供筛选/搜索，另给 tags_zh 供展示。
    # 延迟导入避免 core -> ai 的循环依赖。
    tags = d.get("tags") or ""
    if tags:
        try:
            from ..ai.tag_zh import zh_with_raw
            parts = []
            for seg in tags.split():
                if ":" in seg:
                    p, v = seg.split(":", 1)
                    parts.append(f"{p}:{zh_with_raw(v)}")
                else:
                    parts.append(zh_with_raw(seg))
            d["tags_zh"] = " ".join(parts)
        except Exception:
            d["tags_zh"] = tags
    else:
        d["tags_zh"] = ""
    return d
