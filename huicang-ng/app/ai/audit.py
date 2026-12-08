"""角色标签校对：用 wd3 复核「文件夹名推出来的角色」，找出混装目录。

背景：engine.folder_char() 把文件夹名当作 100% 可信来源（用户手工整理的
628 个角色目录确实总体可靠），但一个目录混进别角色的图，整批都会被写错，
而且置信度显示 1.0，看起来最可信。

策略：不自动改写。复核后发现 AI 高置信给出不同结论的，只标 char_flag=1
并把置信度降到 0.5，由用户决定是「按 AI 修正」还是「保留」。
"""
from __future__ import annotations

from ..core import db
from ..core.config import settings

CONFLICT_CONF = 0.70  # AI 置信度到这个线才认为是「真的不一样」，否则算没结论


def _rows(char: str) -> list[dict]:
    with db.connect() as conn:
        return [
            {"id": r["id"], "path": r["path"], "name": r["name"],
             "char": r["char"], "char_conf": r["char_conf"],
             "source": r["source"], "tags": r["tags"], "flag": r["char_flag"]}
            for r in conn.execute(
                "SELECT id,path,name,char,char_conf,source,tags,char_flag "
                "FROM images WHERE deleted=0 AND char=? ORDER BY id", (char,)
            )
        ]


def check(char: str) -> dict:
    """只复核不改库。返回一致/冲突/无结论的明细。"""
    from .wd3_batch import wd3

    try:
        return _check(char, wd3)
    finally:
        # 校对是一次性任务，跑完立刻放显存（下次点校对再加载，约 3 秒）
        try:
            from .engine import engine
            engine.unload()
        except Exception:
            pass


def _check(char: str, wd3) -> dict:
    rows = _rows(char)
    if not rows:
        return {"char": char, "total": 0, "agree": 0, "conflict": 0,
                "unknown": 0, "items": []}
    if not wd3.load():
        raise RuntimeError("AI 模型加载失败，无法复核")

    import os
    paths = [r["path"] for r in rows if os.path.isfile(r["path"])]
    preds = wd3.predict(paths) if paths else {}

    agree = conflict = unknown = 0
    items: list[dict] = []
    for r in rows:
        hit = preds.get(r["path"]) or {}
        wc = (hit.get("char") or "").strip()
        sc = float(hit.get("top_char_score") or 0)
        if wc == char:
            agree += 1
            continue
        if wc and sc >= CONFLICT_CONF:
            conflict += 1
            items.append({"id": r["id"], "name": r["name"], "path": r["path"],
                          "wd3": wc, "score": round(sc, 3),
                          "source": r["source"], "flag": r["flag"]})
        else:
            unknown += 1
    return {"char": char, "total": len(rows), "agree": agree,
            "conflict": conflict, "unknown": unknown, "items": items}


def fix(char: str, ids: list[int], targets: dict[int, tuple[str, float]] | None = None) -> int:
    """按复核结论改写：char 换成 AI 给的，标签同步替换，清掉冲突标记。

    targets 可显式指定 {id: (新角色, 置信度)}，此时不再跑模型（用于批量应用
    已经算好的复核结果，避免重复推理）。
    """
    from .wd3_batch import wd3

    rows = {r["id"]: r for r in _rows(char)}
    want = [i for i in ids if i in rows]
    if not want:
        return 0
    need = [rows[i]["path"] for i in want if not (targets and i in targets)]
    preds = {}
    if need:
        if not wd3.load():
            raise RuntimeError("AI 模型加载失败，无法修正")
        preds = wd3.predict(need)

    n = 0
    with db.write_tx() as conn:
        for i in want:
            r = rows[i]
            t = (targets or {}).get(i)
            if t:
                new, score = t[0], float(t[1] or 0)
            else:
                hit = preds.get(r["path"]) or {}
                new = (hit.get("char") or "").strip()
                score = float(hit.get("top_char_score") or 0)
            if not new or new == char:
                continue
            tags = (r["tags"] or "").replace(f"角色:{char}", f"角色:{new}")
            if f"角色:{new}" not in tags:
                tags = (f"角色:{new} " + tags).strip()
            conn.execute(
                "UPDATE images SET char=?, char_conf=?, tags=?, source='wd3', "
                "char_flag=0 WHERE id=?",
                (new, score, tags, i),
            )
            n += 1
    try:
        from .engine import engine
        engine.unload()
    except Exception:
        pass
    return n


def mark(char: str, ids: list[int]) -> int:
    """只打标记：保留原角色，置信度降到 0.5，前端标黄。"""
    if not ids:
        return 0
    with db.write_tx() as conn:
        conn.executemany(
            "UPDATE images SET char_flag=1, char_conf=MIN(char_conf, 0.5) "
            "WHERE id=? AND char=?",
            [(i, char) for i in ids],
        )
    return len(ids)


def unmark(char: str) -> int:
    with db.write_tx() as conn:
        cur = conn.execute(
            "UPDATE images SET char_flag=0 WHERE char=? AND char_flag<>0", (char,)
        )
    return cur.rowcount or 0


def pending_count() -> int:
    with db.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM images WHERE deleted=0 AND char_flag=1"
        ).fetchone()[0]
