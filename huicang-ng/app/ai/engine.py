"""四级识别融合引擎（提准 + 提速的核心）。

优先级（高 → 低），命中即停，绝不低可信度覆盖高可信度：
  L1 文件夹名    —— 用户手工整理，最可信，零算力
  L2 GPU 分类器  —— 298 类，阈值 0.70 时准确率 97.3%，批量推理
  L3 向量 kNN    —— 用已标注图当参照，认出模型没收录的新角色
  L4 wd3 批量    —— 兜底标签（系列/特征），批量推理

相对原件的改进：
- 原件每张图串行跑 5 个模型；这里按批次并行，文件夹图零推理
- 原件逐张 GPU 调用；这里 predict_batch 一次喂 64 张
- 原件 wd3 逐张；这里一次喂 32 张
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from ..core.config import settings
from ..core.logging import get_logger
from . import legacy
from .wd3_batch import wd3

log = get_logger("ai.engine")

# 文件夹名 → 角色名。复用原件的思路：中文目录优先，英文名过滤。
_IGNORE_DIRS = {
    "原创角色", "识别不了", "壁纸", "散图", "pending", "inbox",
    "trash", "thumbs", "downloads", "wallpaper_now", "所有角色合并库",
}
_ENGLISH_RE = re.compile(r"^[a-zA-Z0-9_\-\s]+$")


# 分类器的 class 里混进了「所有角色合并库」这类目录名（训练时被当角色），
# 必须拉黑，否则批量识别会把散图错误归到这个伪角色下。
_BLACKLIST_CHARS = {
    "所有角色合并库", "原创角色", "识别不了", "散图", "壁纸",
    "所有角色", "合并库", "未分类", "默认", "other", "misc",
}


_KNOWN_DIRS = {"ts": 0.0, "set": set()}


def _known_char_dirs() -> set[str]:
    """角色库里真实存在的目录名（628 个），5 分钟缓存。"""
    now = time.time()
    if _KNOWN_DIRS["set"] and now - _KNOWN_DIRS["ts"] < 300:
        return _KNOWN_DIRS["set"]
    got: set[str] = set()
    for root in (r"D:\解压缩\所有角色合并库",):
        try:
            if os.path.isdir(root):
                got |= {d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))}
        except OSError:
            pass
    if got:
        _KNOWN_DIRS["set"] = got
        _KNOWN_DIRS["ts"] = now
    return got


def folder_char(path: str) -> str:
    """从父目录名提取角色。文件夹是用户手工整理的最高可信信号。

    但只认「角色库里真实存在的目录」——否则群相册那种按月份/作者分的目录
    （月玄-202609、凛——每日搬运）会被当成角色名，一夜之间多出几十个假角色。
    """
    parent = os.path.basename(os.path.dirname(path))
    if not parent or parent in _IGNORE_DIRS or parent in _BLACKLIST_CHARS:
        return ""
    if parent.startswith(".") or parent.startswith("_"):
        return ""
    # 中文目录直接采纳；纯英文裸名不采纳（原件踩过 saren/sayu 的坑）
    if _ENGLISH_RE.match(parent):
        return ""
    known = _known_char_dirs()
    if known and parent not in known:
        return ""
    return parent.strip()[:40]


def clean_clf_char(name: str) -> str:
    """分类器输出过滤：丢弃被目录名污染的伪角色。"""
    if not name or name in _BLACKLIST_CHARS or name in _IGNORE_DIRS:
        return ""
    if _ENGLISH_RE.match(name):
        return ""
    return name.strip()[:40]


class RecognitionEngine:
    def __init__(self) -> None:
        self._clf = None
        self.knn = None
        self._clf_ready = False

    def load(self) -> dict:
        status = {"clf": False, "wd3": False, "knn": False}
        try:
            self._clf = legacy.get_clf()
            self._clf_ready = bool(self._clf.load())
            status["clf"] = self._clf_ready
        except Exception as e:
            log.warning("分类器加载失败: %s", e)
        status["wd3"] = wd3.load()
        status["knn"] = self._load_knn()
        return status

    def unload(self) -> None:
        """释放模型占用的显存/内存。

        扫描或校对结束后必须调用：wd3（约 1.7GB 显存）+ DINO 分类器
        常驻的话，6GB 的笔记本显卡会被吃掉一大块，桌面合成、浏览器
        视频都可能因显存不足卡顿甚至黑屏。下次要用时 load() 会重新加载
        （约 3 秒），这个代价远小于长期占着显存。
        """
        try:
            wd3.unload()
        except Exception as e:
            log.warning("wd3 卸载失败: %s", e)
        try:
            if self._clf is not None:
                self._clf.unload()
        except Exception as e:
            log.warning("分类器卸载失败: %s", e)
        self._clf_ready = False
        self.knn = None
        import gc
        gc.collect()
        log.info("AI 模型已卸载，显存/内存已释放")

    def _load_knn(self) -> bool:
        """从原件数据库只读加载已标注图的向量指纹，用于认新角色。"""
        try:
            from ..core.config import LEGACY_DB
            if not LEGACY_DB.exists():
                return False
            import charembed  # noqa: E402  (legacy sys.path 已注入)
            idx = charembed.INDEX
            if not idx.built:
                idx.load(str(LEGACY_DB))
            self.knn = idx if idx.built else None
            return self.knn is not None
        except Exception as e:
            log.warning("kNN 索引加载失败: %s", e)
            return False

    def recognize(self, paths: list[str], aspects: dict[str, float] | None = None) -> dict[str, dict]:
        """批量识别。返回 {path: {char, char_conf, series, tags, source, cands}}。

        aspects: 可选 {path: 宽高比}，由扫描器在解码时顺带算出，
        避免这里为了判「横版壁纸」再开一次图（每张图多一次全量解码）。
        """
        aspects = aspects or {}
        result: dict[str, dict] = {}
        need_clf: list[str] = []
        clf_guess: dict[str, dict] = {}  # 分类器对散图的猜测，仅作候选展示，不定为标签

        # L1: 文件夹名 —— 零成本，直接采纳
        for p in paths:
            fc = folder_char(p)
            if fc:
                result[p] = {
                    "char": fc, "char_conf": 1.0, "series": "",
                    "tags": [f"角色:{fc}"], "source": "folder", "cands": [],
                }
            else:
                need_clf.append(p)

        # L2: GPU 分类器批量 —— 高可信自动采纳，中等可信留候选
        need_wd3: list[str] = []
        if need_clf and self._clf_ready:
            try:
                preds = self._clf.predict_batch(need_clf) or []
            except Exception as e:
                log.warning("分类器批量推理失败: %s", e)
                preds = []
            pred_map = {r["path"]: r for r in preds}
            for p in need_clf:
                pr = pred_map.get(p)
                char = clean_clf_char(pr["char"]) if pr else ""
                if pr and pr.get("auto") and char:
                    # 关键修复：分类器对「散图 / 分布外图」会高置信度误认
                    # （实测：月城柳被认成冰之女皇 conf=0.97，黑发猫耳被认成胡桃 conf=0.79），
                    # 而 DINO 相似度、margin、第二模型交叉验证均无法可靠区分这类误认。
                    # 因此：没有文件夹名兜底的图，分类器结果一律降级为「候选」，
                    # 不作为确定角色标签；继续走 wd3 拿通用标签，按标签浏览。
                    # 角色文件夹里的图在 L1 已被文件夹名采纳，不受影响。
                    need_wd3.append(p)
                    clf_guess[p] = {
                        "char": char, "conf": pr["conf"],
                        "cands": pr.get("cands", []),
                    }
                else:
                    need_wd3.append(p)
        else:
            need_wd3.extend(need_clf)

        # L3 向量 kNN —— 以前在 wd3 之前每张图单独跑一次推理拿指纹，
        # 等于每张图算两遍；现在改为复用 wd3 的输出向量，且只对
        # wd3 也没认出角色的图做，默认关闭（HC_KNN=1 开启）。
        need_wd3_final: list[str] = need_wd3

        # L4: wd3 批量兜底 —— 拿系列/特征标签；角色仅在中高置信采纳
        if need_wd3_final:
            parsed = wd3.predict(need_wd3_final)
            for p in need_wd3_final:
                r = parsed.get(p, {})
                char = r.get("char", "")
                score = r.get("top_char_score", 0.0)
                tags = list(r.get("tags", []))
                if not (char and score >= 0.55):
                    tags = [t for t in tags if not t.startswith("角色:")]
                    char = ""
                guess = clf_guess.get(p)
                # 分类器猜测作为候选透出，供人工核对；但绝不写进 char 标签。
                cands = list(guess["cands"]) if guess else []
                if guess and not any(c.get("char") == guess["char"] for c in cands):
                    cands.insert(0, {"char": guess["char"], "p": guess["conf"]})
                result[p] = {
                    "char": char,
                    "char_conf": score,
                    "series": r.get("series", ""),
                    "tags": tags,
                    "source": "wd3" if char else "tags_only",
                    "cands": cands,
                }

        # L3' 可选的 kNN 兜底：只处理仍无角色的图，向量直接复用 wd3 输出
        if settings.knn_enabled and self.knn:
            for p, hit in self._knn_fill(result):
                result[p].update({
                    "char": hit["char"],
                    "char_conf": round(hit.get("score", 0), 4),
                    "series": "",
                    "tags": [f"角色:{hit['char']}"],
                    "source": "embed",
                    "cands": hit.get("cands", []),
                })

        # 统一补「二级标签」：类型:泳装 / 类型:兔女郎 / 类型:横版壁纸…
        # 走的是数据驱动的标签族映射（app/data/categories_auto.json），
        # 所以新图只要特征标签认出来，分类就是自动的，不用改代码。
        try:
            from . import autocat
            for p, r in result.items():
                ar = aspects.get(p)
                if ar is None:
                    ar = self._aspect(p)
                r["tags"] = autocat.merge(r.get("tags") or [], ar)
        except Exception as e:
            log.warning("自动分类失败（不影响识别）: %s", e)
        return result

    def _aspect(self, path: str) -> float:
        """宽高比，给「横版壁纸」这类构图规则用。失败按 1.0。"""
        try:
            from PIL import Image
            with Image.open(path) as im:
                w, h = im.size
            return (w / h) if h else 1.0
        except Exception:
            return 1.0

    def _knn_fill(self, result: dict[str, dict]):
        """用 wd3 已算出的向量做 kNN，只补「还没有角色」的图。

        旧实现每张图单独跑一次 ONNX 取指纹，等于把推理成本翻倍；
        这里直接复用批量推理的结果，零额外算力。
        """
        probs_map = getattr(wd3, "last_probs", None) or {}
        if not probs_map:
            return
        import numpy as np

        for p, r in result.items():
            if r.get("char"):
                continue
            vec = probs_map.get(p)
            if vec is None:
                continue
            try:
                v = np.asarray(vec, dtype=np.float32)
                n = float(np.linalg.norm(v))
                if n > 1e-8:
                    v = v / n
                res = self.knn.identify(v, k=7)
            except Exception:
                continue
            if res.get("auto") and res.get("char"):
                yield p, res

    def stats(self) -> dict:
        return {
            "clf": legacy.status(),
            "wd3": wd3.stats(),
            "knn_ready": bool(self.knn),
        }


engine = RecognitionEngine()
