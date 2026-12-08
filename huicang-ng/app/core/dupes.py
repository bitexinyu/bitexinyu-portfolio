"""重复图检测与清理。

判定依据：dhash（64bit 感知哈希，扫描入库时已算好并建了索引）。
dhash 对缩放/重新压缩不敏感，所以「dhash 完全相同」= 同一画面，
包括「同一张图存了 4 份」和「同一张图有 1080p / 720p 两个版本」。

安全策略（重要）：
  · 扫描只读，不动任何文件
  · 清理不是删除，而是 move 到 data/dupes_trash/<批次>/ ，清单落 json，可整批还原
  · 每组强制保留至少一张（后端二次校验，前端传错也删不成全组）
  · DB 只做 deleted=1 软删，原路径与元信息都还在
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections import defaultdict

from . import db
from .config import DATA_DIR

TRASH_DIR = DATA_DIR / "dupes_trash"

# 文件名以 _1 _2 _3 结尾 = 典型的「复制副本」，同组里优先淘汰
_COPY_RE = re.compile(r"_\d+$")
_LIB_HINT = "所有角色合并库"

# 近似重复（汉明距离）目前不启用：dhash 相同已覆盖同画面，
# 再放宽会开始误伤「同角色不同构图」的图，风险大于收益。
NEAR_BITS = 0


def _rows() -> list:
    with db.connect() as conn:
        return conn.execute(
            "SELECT id,path,name,folder,size,w,h,dhash,char,rating,source "
            "FROM images WHERE deleted=0 AND dhash IS NOT NULL AND dhash!=''"
        ).fetchall()


def _keep_key(row, is_copy: bool = False) -> tuple:
    """越大越该保留。顺序即优先级：
    文件真实存在 > 不是副本名 > 分辨率高 > 字节大 > 在角色库 > 有角色标注 > 星级 > 先入库。
    """
    path = row["path"] or ""
    area = (row["w"] or 0) * (row["h"] or 0)
    return (
        1 if os.path.isfile(path) else 0,
        0 if is_copy else 1,
        area,
        row["size"] or 0,
        1 if _LIB_HINT in path else 0,
        1 if (row["char"] or "").strip() else 0,
        row["rating"] or 0,
        -(row["id"] or 0),
    )


def _copy_flags(arr: list) -> dict[int, bool]:
    """判断组内哪些是「复制副本」。

    只认同目录 + 同名主干 + 纯数字后缀（2007.png → 2007_1.png），
    因为这是 Windows 复制/批量另存的典型特征。
    不能只看 ``_\\d+$``：B 站视频抽帧叫 ``BV号_cid_7``，那是不同来源的同画面，
    文件反而可能更大更清晰，误判会把好图清掉。
    """
    names = {}
    for r in arr:
        stem, ext = os.path.splitext(r["name"] or "")
        names.setdefault((os.path.dirname(r["path"] or ""), ext.lower()), set()).add(stem)

    flags: dict[int, bool] = {}
    for r in arr:
        stem, ext = os.path.splitext(r["name"] or "")
        m = _COPY_RE.search(stem)
        key = (os.path.dirname(r["path"] or ""), ext.lower())
        flags[r["id"]] = bool(m and m.group(0)[1:] != "" and stem[:m.start()] in names.get(key, ()))
    return flags


def _item(row, keep_id: int, is_copy: bool = False) -> dict:
    path = row["path"] or ""
    return {
        "id": row["id"],
        "name": row["name"],
        "dir": os.path.dirname(path),
        "w": row["w"],
        "h": row["h"],
        "size": row["size"] or 0,
        "char": row["char"] or "",
        "rating": row["rating"] or 0,
        "exists": os.path.isfile(path),
        "copy": is_copy,
        "keep": row["id"] == keep_id,
        # 角色库里的图有正确角色标注（文件夹名），提示用户别误清
        "in_lib": _LIB_HINT in path,
    }


def scan(mode: str = "all", limit: int = 200, offset: int = 0) -> dict:
    """按 dhash 分组返回重复项。mode: all | exact（字节级）| visual（同画面不同分辨率）。"""
    rows = _rows()
    buckets: dict[str, list] = defaultdict(list)
    for r in rows:
        buckets[r["dhash"]].append(r)

    groups = []
    for dh, arr in buckets.items():
        if len(arr) < 2:
            continue
        sizes = {x["size"] or 0 for x in arr}
        kind = "exact" if len(sizes) == 1 else "visual"
        if mode == "exact" and kind != "exact":
            continue
        if mode == "visual" and kind != "visual":
            continue

        flags = _copy_flags(arr)
        arr.sort(key=lambda r: _keep_key(r, flags.get(r["id"], False)), reverse=True)
        keep = arr[0]
        waste = sum((x["size"] or 0) for x in arr[1:])
        groups.append({
            "key": dh,
            "kind": kind,
            "count": len(arr),
            "waste": waste,
            "items": [_item(x, keep["id"], flags.get(x["id"], False)) for x in arr],
        })

    # 省空间最多的排前面：先清大文件，收益最直观
    groups.sort(key=lambda g: (g["waste"], g["count"]), reverse=True)

    total_waste = sum(g["waste"] for g in groups)
    total_redundant = sum(g["count"] - 1 for g in groups)
    exact_groups = sum(1 for g in groups if g["kind"] == "exact")
    page = groups[offset:offset + limit]

    return {
        "mode": mode,
        "scanned": len(rows),
        "groups_total": len(groups),
        "groups_exact": exact_groups,
        "groups_visual": len(groups) - exact_groups,
        "redundant": total_redundant,
        "waste": total_waste,
        "groups": page,
        "has_more": offset + len(page) < len(groups),
        "offset": offset,
        "limit": limit,
        "trash": trash_list(limit=1),
    }


# ------------------------------------------------------------------ 清理
def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name)[:120]


def trash(ids: list[int], note: str = "") -> dict:
    """把选中的图移到回收站目录（不是删除），并软删 DB 记录。"""
    ids = [int(i) for i in (ids or []) if str(i).isdigit()]
    if not ids:
        return {"moved": 0, "failed": 0, "bytes": 0, "batch": "", "errors": ["没有选中任何图"]}

    # —— 二次校验：同一 dhash 组内至少留一张，避免前端算错把整组送进来
    rows = _rows()
    by_hash: dict[str, list] = defaultdict(list)
    want = set(ids)
    id2hash = {}
    for r in rows:
        by_hash[r["dhash"]].append(r["id"])
        id2hash[r["id"]] = r["dhash"]

    blocked = []
    for dh, members in by_hash.items():
        picked = [m for m in members if m in want]
        if picked and len(picked) >= len(members):
            # 整组都被选中 → 强制留下最该留的那张
            keep = max((r for r in rows if r["dhash"] == dh), key=_keep_key)["id"]
            blocked.append(keep)
    if blocked:
        want -= set(blocked)

    if not want:
        return {"moved": 0, "failed": 0, "bytes": 0, "batch": "",
                "errors": ["每组至少要保留一张，选中的是整组，已全部取消"]}

    with db.connect() as conn:
        qs = ",".join("?" * len(want))
        targets = conn.execute(
            f"SELECT id,path,name,size FROM images WHERE id IN ({qs})", tuple(want)
        ).fetchall()

    batch = time.strftime("%Y%m%d_%H%M%S")
    root = TRASH_DIR / batch
    root.mkdir(parents=True, exist_ok=True)

    manifest = {"batch": batch, "ts": time.time(), "note": note[:200], "items": []}
    moved_ids, errors, freed = [], [], 0

    for r in targets:
        src = r["path"] or ""
        if not src or not os.path.isfile(src):
            errors.append(f"文件已不存在：{r['name']}")
            continue
        dst = root / f'{r["id"]}_{_safe(r["name"] or "image")}'
        n = 1
        while dst.exists():
            stem, ext = os.path.splitext(dst.name)
            dst = root / f"{stem}_{n}{ext}"
            n += 1
        try:
            shutil.move(src, str(dst))
        except Exception as e:
            errors.append(f"{r['name']}：{type(e).__name__} {str(e)[:60]}")
            continue
        manifest["items"].append({
            "id": r["id"], "from": src, "to": str(dst), "size": r["size"] or 0,
        })
        moved_ids.append(r["id"])
        freed += r["size"] or 0

    if moved_ids:
        now = time.time()
        with db.write_tx() as conn:
            conn.executemany(
                "UPDATE images SET deleted=1, updated=? WHERE id=?",
                [(now, i) for i in moved_ids],
            )
        (root / "_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        db.log_event("dupes_trash", f"{len(moved_ids)} 张 / {freed // 1048576}MB")

    return {
        "batch": batch if moved_ids else "",
        "moved": len(moved_ids),
        "failed": len(errors),
        "bytes": freed,
        "errors": errors[:8],
    }


def trash_list(limit: int = 20) -> list[dict]:
    """回收站批次列表（按时间倒序）。"""
    if not TRASH_DIR.is_dir():
        return []
    out = []
    for p in sorted(TRASH_DIR.iterdir(), key=lambda x: x.name, reverse=True):
        mf = p / "_manifest.json"
        if not p.is_dir() or not mf.is_file():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = m.get("items") or []
        out.append({
            "batch": m.get("batch") or p.name,
            "ts": m.get("ts") or 0,
            "count": len(items),
            "bytes": sum(int(i.get("size") or 0) for i in items),
        })
        if len(out) >= limit:
            break
    return out


def restore(batch: str) -> dict:
    """把某一批从回收站搬回原位，并恢复 DB 记录。"""
    batch = re.sub(r"[^0-9_]", "", batch or "")
    root = TRASH_DIR / batch
    mf = root / "_manifest.json"
    if not batch or not mf.is_file():
        return {"restored": 0, "failed": 0, "errors": ["找不到这一批记录"]}

    m = json.loads(mf.read_text(encoding="utf-8"))
    ok_ids, errors = [], []
    for it in m.get("items") or []:
        src, dst = it.get("to"), it.get("from")
        if not src or not dst or not os.path.isfile(src):
            errors.append(f"回收站文件缺失：{os.path.basename(str(src))}")
            continue
        if os.path.exists(dst):
            errors.append(f"目标位置已有同名文件，跳过：{os.path.basename(dst)}")
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            ok_ids.append(it["id"])
        except Exception as e:
            errors.append(f"{os.path.basename(dst)}：{type(e).__name__}")

    if ok_ids:
        now = time.time()
        with db.write_tx() as conn:
            conn.executemany(
                "UPDATE images SET deleted=0, updated=? WHERE id=?",
                [(now, i) for i in ok_ids],
            )
        db.log_event("dupes_restore", f"{len(ok_ids)} 张")

    if not errors:
        try:
            shutil.rmtree(root, ignore_errors=True)
        except Exception:
            pass
    return {"restored": len(ok_ids), "failed": len(errors), "errors": errors[:8]}
