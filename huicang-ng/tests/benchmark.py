"""基准：对比原件逐张 wd3 与 NG 批量识别的吞吐。只读，不改原件。"""
from __future__ import annotations

import glob
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.ai.engine import engine  # noqa: E402
from app.ai.legacy import get_tagger  # noqa: E402


def find_pics(n: int) -> list[str]:
    roots = [
        r"D:\解压缩\所有角色合并库",
        r"D:\好看\绘藏\app\demo_pics",
    ]
    for root in roots:
        pics = glob.glob(os.path.join(root, "**", "*.jpg"), recursive=True)[:n]
        if pics:
            return pics
    return []


def main() -> None:
    pics = find_pics(32)
    if not pics:
        print("未找到测试图片，跳过基准")
        return
    print(f"基准图片: {len(pics)} 张")
    engine.load()

    # NG 批量
    t0 = time.time()
    res = engine.recognize(pics)
    dt_ng = time.time() - t0
    rate_ng = len(pics) / dt_ng
    chars = sum(1 for v in res.values() if v.get("char"))
    print(f"[NG 批量融合]   {dt_ng:.2f}s  {rate_ng:.1f} 张/秒  认出角色 {chars}/{len(pics)}")

    # 原件逐张 wd3
    tagger = get_tagger()
    t0 = time.time()
    for p in pics:
        try:
            tagger.predict(p)
        except Exception:
            pass
    dt_old = time.time() - t0
    rate_old = len(pics) / dt_old
    print(f"[原件逐张wd3]   {dt_old:.2f}s  {rate_old:.1f} 张/秒")
    print(f"\n提速约 {rate_ng / max(rate_old, 0.01):.1f}×")

    # 估算全库
    est_ng = 49022 / rate_ng / 60
    est_old = 49022 / rate_old / 60
    print(f"49022 张估算: 原版 {est_old:.0f} 分钟 → NG {est_ng:.0f} 分钟")


if __name__ == "__main__":
    main()
