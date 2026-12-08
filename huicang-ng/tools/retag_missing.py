"""给"有记录但没有任何标签"的图补打标签。

原库里有 890 张图只入了库、没跑过 tagger（tags 为空），在 NG 里既不能按角色
也不能按标签检索。这个脚本只处理这批，不动其它数据。
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.core import db  # noqa: E402


def main() -> None:
    from app.ai.engine import engine

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id,path FROM images WHERE deleted=0 AND (tags IS NULL OR tags='')"
        ).fetchall()
    todo = [(r["id"], r["path"]) for r in rows if os.path.isfile(r["path"])]
    print("待补标签:", len(todo), flush=True)
    if not todo:
        return

    engine.load()
    BATCH = 32
    done = 0
    t0 = time.time()
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        paths = [p for _, p in chunk]
        try:
            res = engine.recognize(paths)
        except Exception as e:
            print("批次失败:", e, flush=True)
            continue
        upd = []
        for iid, p in chunk:
            r = res.get(p) or {}
            tags = r.get("tags") or []
            tags = [t for t in tags if not t.startswith("角色:")]
            upd.append((" ".join(tags), iid))
        with db.connect() as conn:
            conn.executemany("UPDATE images SET tags=?, updated=? WHERE id=?",
                             [(t, time.time(), i) for t, i in upd])
        done += len(chunk)
        el = time.time() - t0
        print("  %d/%d  已用 %.0fs  预计剩余 %.0fs" % (
            done, len(todo), el, el / done * (len(todo) - done)), flush=True)

    with db.connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM images WHERE deleted=0 AND (tags IS NULL OR tags='')"
        ).fetchone()["c"]
    print("完成，仍未打标签:", left)


if __name__ == "__main__":
    main()
