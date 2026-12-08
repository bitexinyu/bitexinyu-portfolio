"""把散落的程序目录收进 _core，让安装目录只剩「一个图标 + 数据目录」。

用法（必须先停掉服务）：
    整理目录.bat

做三件事：
  1. app/ legacy_app/ runtime/ tools/ tests/ run.py 等 → _core/
  2. 列出未使用的旧模型，确认后删除（默认不删）
  3. 生成「命令行启动(备用).bat」并清理打包临时文件

幂等：已经整理过会直接提示，不会重复搬。
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
from pathlib import Path

PORT = 8766

# 这些是程序本体，搬进 _core
MOVE_INTO_CORE = [
    "app", "legacy_app", "runtime", "tools", "tests",
    "run.py", "requirements.txt", ".env.example", "README.md",
    "launcher.py", "huicang.ico", "启动绘藏NG.bat",
]

# NG 从不引用这些模型（只有 wd14_cv2 / wd3 在候选表里），可删
UNUSED_MODELS = ["wd14", "ccip", "facedetect", "animeface"]

KEEP_AT_ROOT = ["data", "绘藏NG.exe", "使用说明.txt"]


def port_open(timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=timeout):
            return True
    except OSError:
        return False


def dir_size(p: Path) -> int:
    total = 0
    for r, _d, fs in os.walk(p):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(r, f))
            except OSError:
                pass
    return total


def mb(n: int) -> str:
    return f"{n / 1048576:.0f} MB"


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    if root.name.lower() == "_core":   # 从 _core 内部再次运行，不能套娃
        root = root.parent
    core = root / "_core"

    print("=" * 52)
    print("  绘藏 NG · 目录收纳")
    print("=" * 52)

    if port_open():
        print("\n[×] 服务正在运行（端口 8766 被占用）。")
        print("    请先双击任务栏/窗口里的「停止并退出」，")
        print("    或在任务管理器结束 runtime\\pythonw.exe，再运行本脚本。")
        return 1

    if (core / "app").is_dir():
        print("\n[√] 已经是收纳后的布局，无需重复整理。")
        return 0

    todo = [n for n in MOVE_INTO_CORE if (root / n).exists()]
    print(f"\n将把这些搬进 _core\\：\n  " + "  ".join(todo))
    core.mkdir(exist_ok=True)

    moved, failed = 0, []
    for name in todo:
        src, dst = root / name, core / name
        if dst.exists():
            print(f"  - {name} 已存在，跳过")
            continue
        try:
            shutil.move(str(src), str(dst))
            moved += 1
            print(f"  √ {name}")
        except Exception as e:
            failed.append(f"{name}: {e}")
            print(f"  × {name} 失败：{e}")
    print(f"\n搬移完成：{moved} 项" + (f"，失败 {len(failed)} 项" if failed else ""))

    # 备用启动脚本（放在 _core，路径用相对当前目录）
    bat = core / "命令行启动(备用).bat"
    if not bat.exists():
        bat.write_text(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "cd /d \"%~dp0\"\r\n"
            "start \"\" http://127.0.0.1:8766\r\n"
            "\"%~dp0runtime\\python.exe\" run.py\r\n"
            "pause\r\n",
            encoding="ascii", errors="ignore",
        )
        print("  √ 生成 _core\\命令行启动(备用).bat")

    # 清理打包临时目录
    for junk in ("build_tmp", "build_exe", "build_patch"):
        p = root / junk
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            print(f"  √ 清理 {junk}/")

    # 未使用的旧模型
    mroot = core / "legacy_app" / "models"
    cands = [(m, mroot / m) for m in UNUSED_MODELS if (mroot / m).is_dir()]
    if cands:
        total = sum(dir_size(p) for _m, p in cands)
        print(f"\n未使用的旧模型（当前实际用的是 wd14_cv2）：")
        for m, p in cands:
            print(f"  {m:12} {mb(dir_size(p))}")
        print(f"  合计可回收 {mb(total)}")
        ans = input("现在删除吗？输入 y 确认，其他键跳过：").strip().lower()
        if ans == "y":
            for m, p in cands:
                shutil.rmtree(p, ignore_errors=True)
                print(f"  √ 已删除 {m}")
        else:
            print("  已跳过（随时可以手动删 legacy_app\\models\\ 下这几个）")

    left = sorted(x.name for x in root.iterdir()
                  if x.name not in KEEP_AT_ROOT and x.name != "_core")
    if left:
        print("\n安装目录下剩下的其他项：" + "、".join(left))
    print("\n完成。双击 绘藏NG.exe 即可启动；数据都在 data\\，备份直接复制该目录。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
