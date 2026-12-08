"""把「只剩发色/瞳色/发型」这种弱分类重算一遍。

早期补标签时没排优先级，黑发这类属性会压过兔女郎/泳装。现在换成
题材 > 构图 > 场景 > 发色的顺序，只重算弱分类，已经有好分类的不动。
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
    changed = 0
    upd = []
    for r in rows:
        tags = (r["tags"] or "").split()
        types = [t[3:] for t in tags if t.startswith("类型:")]
        if not types:
            continue
        # 弱分类：全部是发色/瞳色/发型这一档
        if any(autocat._TIER.get(t, 3) < 3 for t in types):
            continue
        aspect = (r["w"] / r["h"]) if r["h"] else 1.0
        base = [t for t in tags if not t.startswith("类型:")]
        new_types = autocat.classify(base, aspect)
        if not new_types or sorted(new_types) == sorted(types):
            continue
        new = [f"类型:{t}" for t in new_types] + base
        upd.append((" ".join(new), time.time(), r["id"]))
        changed += 1
    with db.connect() as conn:
        conn.executemany("UPDATE images SET tags=?, updated=? WHERE id=?", upd)
    print("重算弱分类 %d 张" % changed)


if __name__ == "__main__":
    main()
