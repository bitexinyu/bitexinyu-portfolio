"""修正存量「类型:多人图」误判。

旧规则把"没有 1girl"的图全判成多人图，导致 1892 张（风景/空标签/识别失败）
被误标。新规则只认明确证据（2girls / 3girls / multiple_girls …）。

做法：只处理带 类型:多人图 的记录，逐条检查特征标签里有没有明确多人证据：
  - 有  -> 保留（并重新算一遍分类，补齐其他分类）
  - 没有 -> 去掉多人图，用其余标签重新算分类（本地计算，不跑模型，秒级）
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.ai import autocat  # noqa: E402
from app.core.config import settings  # noqa: E402

DB = str(settings.db_path)
MULTI = {"2girls", "3girls", "4girls", "5girls", "6+girls", "multiple_girls"}


def main() -> None:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, tags, w, h FROM images WHERE deleted=0 AND tags LIKE '%类型:多人图%'"
    ).fetchall()
    print(f"待检查 类型:多人图 共 {len(rows)} 张")

    keep = fix = 0
    upd = []
    for r in rows:
        words = (r["tags"] or "").split()
        feats = [w[3:] for w in words if w.startswith("特征:")]
        aspect = (r["w"] / r["h"]) if (r["w"] and r["h"]) else 1.0

        if MULTI & set(feats):
            # 确属多人：保留，但顺带补齐其他分类（例如泳装/坐姿）
            new_types = autocat.tags_for(words, aspect)
            rest = [w for w in words if not w.startswith("类型:")]
            upd.append((" ".join(new_types + rest), r["id"]))
            keep += 1
        else:
            rest = [w for w in words if not w.startswith("类型:")]
            new_types = autocat.tags_for(rest, aspect)
            upd.append((" ".join(new_types + rest), r["id"]))
            fix += 1

    if not upd:
        print("无需修改")
        return
    with conn:
        conn.executemany("UPDATE images SET tags=? WHERE id=?", upd)
    print(f"已更新 {len(upd)} 张：真实多人保留并补齐分类 {keep} 张，误判纠正 {fix} 张")

    for label, sql in [
        ("多人图", "SELECT COUNT(*) c FROM images WHERE deleted=0 AND tags LIKE '%类型:多人图%'"),
        ("风景/无人物", "SELECT COUNT(*) c FROM images WHERE deleted=0 AND tags LIKE '%类型:风景/无人物%'"),
        ("有分类总数", "SELECT COUNT(*) c FROM images WHERE deleted=0 AND tags LIKE '%类型:%'"),
    ]:
        print(f"  {label}: {conn.execute(sql).fetchone()['c']}")


if __name__ == "__main__":
    main()
