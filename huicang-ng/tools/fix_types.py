"""清理类型标签：去掉不在精选白名单里的（单人/长发/看向镜头…），
再给因此变空的图重新归类。

只动 类型: 段，其它标签一律不碰。可重复执行。
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.ai import autocat  # noqa: E402
from app.core import db  # noqa: E402


def main() -> None:
    with db.connect() as conn:
        rows = conn.execute("SELECT id,tags,w,h FROM images WHERE deleted=0").fetchall()
    removed = added = changed = 0
    upd = []
    for r in rows:
        tags = (r["tags"] or "").split()
        old_types = [t for t in tags if t.startswith("类型:")]
        kept = [t for t in tags if not t.startswith("类型:") or autocat.allowed(t[3:])]
        removed += len(old_types) - sum(1 for t in kept if t.startswith("类型:"))
        if not any(t.startswith("类型:") for t in kept):
            aspect = (r["w"] / r["h"]) if r["h"] else 1.0
            new = autocat.merge(kept, aspect)
            added += sum(1 for t in new if t.startswith("类型:")) - sum(
                1 for t in kept if t.startswith("类型:"))
            kept = new
        if kept != tags:
            upd.append((" ".join(kept), time.time(), r["id"]))
            changed += 1
    with db.connect() as conn:
        conn.executemany("UPDATE images SET tags=?, updated=? WHERE id=?", upd)
    print("更新 %d 张：去掉 %d 个属性型类型标签，补回 %d 个分类" % (changed, removed, added))


if __name__ == "__main__":
    main()
