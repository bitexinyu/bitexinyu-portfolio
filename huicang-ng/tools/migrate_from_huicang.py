"""把原绘藏的数据库迁移进绘藏 NG。

原库 D:\\好看\\绘藏\\app\\data\\huicang.db 已有 21922 张图的索引、特征、标签，
其中角色文件夹下的图有 652 个角色的正确标注。NG 之前只扫了 1792 张散图，
所以"看起来有的准有的差" —— 其实是大部分图压根没入库。

规则：
  · 角色文件夹（所有角色合并库/<角色名>/...） → char 取文件夹名，source=folder，100% 可信
  · 散图（识别不了/...） → 不硬贴角色，去掉 角色: 标签，保留特征标签，source=tags_only
  · 其他字段（feat/dhash/tags/rating/added）原样保留
按 path 去重 upsert，可重复执行。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time

SRC = r"D:\好看\绘藏\app\data\huicang.db"
DST = r"D:\好看\绘藏NG\data\huicang_ng.db"
LIB_ROOT = r"D:\解压缩\所有角色合并库"
SRC_DIRS = [LIB_ROOT, r"D:\解压缩\识别不了"]


def basename(path: str) -> str:
    return os.path.basename(path.rstrip("\\/"))


def main() -> None:
    if not os.path.exists(SRC):
        raise SystemExit("原库不存在: %s" % SRC)

    char_dirs = {d for d in os.listdir(LIB_ROOT) if os.path.isdir(os.path.join(LIB_ROOT, d))}
    print("角色文件夹数:", len(char_dirs))

    # 备份 NG 库
    if os.path.exists(DST):
        bak = DST + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(DST, bak)
        print("已备份 NG 库 ->", os.path.basename(bak))

    src = sqlite3.connect("file:%s?mode=ro" % SRC.replace("\\", "/"), uri=True)
    src.row_factory = sqlite3.Row
    dst = sqlite3.connect(DST)
    dst.row_factory = sqlite3.Row

    rows = src.execute(
        "select id,path,name,folder,size,w,h,mtime,dhash,rating,tags,deleted,added,feat "
        "from images where deleted=0"
    ).fetchall()

    now = time.time()
    batch = []
    stat = {"folder": 0, "tags_only": 0, "skip_missing": 0, "no_char_dir": 0}

    for r in rows:
        path = r["path"]
        if not path or not os.path.exists(path):
            stat["skip_missing"] += 1
            continue

        folder = (r["folder"] or "").replace("/", "\\")
        name = r["name"] or os.path.basename(path)
        tags = (r["tags"] or "").split()
        series = ""
        char = ""
        source = "tags_only"

        # 系列
        for t in tags:
            if t.startswith("系列:"):
                series = t.split(":", 1)[1]
                break

        # 角色：只有在角色库目录下、且目录名是已知角色时才采纳
        nb = basename(folder)
        if folder.lower().startswith(LIB_ROOT.lower()):
            if nb in char_dirs:
                char = nb
                source = "folder"
                stat["folder"] += 1
            elif nb and nb != basename(LIB_ROOT):
                # 库下的杂项目录（如"流萤的睡颜"）不当角色，保留标签里的角色名
                stat["no_char_dir"] += 1
        if not char:
            # 散图或杂项目录：去掉不可信的角色标签
            tags = [t for t in tags if not t.startswith("角色:")]
            stat["tags_only"] += 1
        else:
            # 角色文件夹的图，标签里的角色名统一成文件夹名
            tags = [t for t in tags if not t.startswith("角色:")]
            tags.insert(0, "角色:" + char)

        batch.append(
            (
                path, name, folder, r["size"] or 0, r["w"] or 0, r["h"] or 0,
                r["mtime"] or 0, r["dhash"], r["feat"], " ".join(tags),
                char, 1.0 if char else 0.0, series, source,
                r["rating"] or 0, 0, r["added"] or now, now,
            )
        )

    print("待写入:", len(batch), "跳过(文件不存在):", stat["skip_missing"])

    with dst:
        dst.executemany(
            """insert into images
               (path,name,folder,size,w,h,mtime,dhash,feat,tags,char,char_conf,series,source,rating,deleted,added,updated)
               values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               on conflict(path) do update set
                 name=excluded.name, folder=excluded.folder, size=excluded.size,
                 w=excluded.w, h=excluded.h, mtime=excluded.mtime, dhash=excluded.dhash,
                 feat=excluded.feat, tags=excluded.tags, char=excluded.char,
                 char_conf=excluded.char_conf, series=excluded.series, source=excluded.source,
                 rating=excluded.rating, deleted=0, updated=excluded.updated""",
            batch,
        )
        # 登记扫描根目录
        for d in SRC_DIRS:
            dst.execute(
                "insert into folders(path,enabled,added) values (?,1,?) "
                "on conflict(path) do update set enabled=1",
                (d, now),
            )
        # 更新 settings.folders，清掉会产生歧义的续扫状态
        dst.execute(
            "insert into settings(k,v) values('folders',?) "
            "on conflict(k) do update set v=excluded.v",
            (json.dumps(SRC_DIRS, ensure_ascii=False),),
        )
        dst.execute("delete from settings where k='scan_resume'")

    total = dst.execute("select count(*) from images where deleted=0").fetchone()[0]
    chars = dst.execute(
        "select count(distinct char) from images where deleted=0 and char!=''"
    ).fetchone()[0]
    by_src = dst.execute(
        "select source,count(*) n from images where deleted=0 group by source order by n desc"
    ).fetchall()
    print("迁移完成：总数 %d 张，角色数 %d" % (total, chars))
    for r in by_src:
        print("  %-10s %d" % (r["source"], r["n"]))
    print("角色库命中文件夹名:", stat["folder"], " 散图按标签:", stat["tags_only"])


if __name__ == "__main__":
    main()
