"""给还没有「类型:」二级标签的图补上自动分类。

用库里的 w/h 算宽高比、用已有特征标签做映射，不读原图，几秒跑完。
只处理没有类型标签的图，已经有的不动，避免把原版结果改坏。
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
        rows = conn.execute(
            "SELECT id,tags,w,h FROM images WHERE deleted=0 AND tags NOT LIKE '%类型:%'"
        ).fetchall()
    print("缺类型标签:", len(rows), flush=True)
    upd = []
    hit = 0
    for r in rows:
        tags = (r["tags"] or "").split()
        aspect = (r["w"] / r["h"]) if r["h"] else 1.0
        new = autocat.merge(tags, aspect)
        if new and new[0].startswith("类型:"):
            hit += 1
        if new != tags:
            upd.append((" ".join(new), time.time(), r["id"]))
    with db.connect() as conn:
        conn.executemany("UPDATE images SET tags=?, updated=? WHERE id=?", upd)
    print("已更新 %d 张，其中成功归类 %d 张" % (len(upd), hit), flush=True)
    with db.connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM images WHERE deleted=0 AND tags NOT LIKE '%类型:%'"
        ).fetchone()["c"]
    print("仍无类型标签:", left)


if __name__ == "__main__":
    main()
