"""加载内嵌的已训练模型与词表（独立软件，不依赖原件）。

模型权重、分类器、Python 运行环境均已复制进本项目 legacy_app/ 与 runtime/，
模块内的 __file__ 路径解析天然指向本项目目录。完全不读写原绘藏目录。
"""
from __future__ import annotations

import sys
from pathlib import Path

from ..core.config import LEGACY_APP

_loaded = False


def ensure_legacy_importable() -> None:
    global _loaded
    if _loaded:
        return
    p = str(LEGACY_APP.resolve())
    if p not in sys.path:
        sys.path.insert(0, p)
    _loaded = True


def get_clf():
    """返回原件的全局分类器单例（CharClassifier，含已训练 head.pt）。"""
    ensure_legacy_importable()
    import charclf  # noqa: E402
    return charclf.CLF


def get_tagger():
    """返回原件的 wd3 模块（用于 session / 词表 / 阈值逻辑）。"""
    ensure_legacy_importable()
    import ai_tagger  # noqa: E402
    return ai_tagger


def status() -> dict:
    ensure_legacy_importable()
    import charclf  # noqa: E402
    return charclf.CLF.stats()
