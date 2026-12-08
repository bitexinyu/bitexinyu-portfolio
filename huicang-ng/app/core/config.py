"""集中配置：所有设置来自环境变量，启动时 fail-fast 校验。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 代码根 = app/core/config.py 的三级父目录。
# 收纳布局下它是 <安装目录>/_core；开发布局下就是项目根。
BASE_DIR = Path(__file__).resolve().parents[2]
# 安装根：用户看到的那一层（放 exe、data、说明）。_core 的上一级即安装根。
ROOT_DIR = BASE_DIR.parent if BASE_DIR.name.lower() == "_core" else BASE_DIR
APP_DIR = BASE_DIR / "app"
DATA_DIR = ROOT_DIR / "data"
STATIC_DIR = APP_DIR / "static"

# 独立内嵌环境：模型/分类器/运行环境均已复制进本项目，不依赖原件。
# 仅当 HC_LEGACY_ROOT 显式指定时才回退到外部原件（兼容高级用法）。
LEGACY_APP = BASE_DIR / "legacy_app"
LEGACY_WD3 = LEGACY_APP / "models" / "wd3"
LEGACY_CLFDIR = LEGACY_APP / "data" / "charclf"
LEGACY_DB = LEGACY_APP / "data" / "huicang.db"


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        raise ConfigError(f"{name} 必须是整数")


class ConfigError(RuntimeError):
    pass


class Settings:
    def __init__(self) -> None:
        self.host = os.environ.get("HC_HOST", "127.0.0.1")
        self.port = _int("HC_PORT", 8766)  # 避开原件的 8765
        # 认证：留空则首次启动自动生成到 data/auth.json
        self.password = os.environ.get("HC_PASSWORD", "")
        self.jwt_secret = os.environ.get("HC_SECRET", "")
        # 本设备登录一次即长期有效（默认 10 年），无需反复登录。
        # 可用 HC_SESSION_TTL 覆盖（单位：秒）。
        self.session_ttl = _int("HC_SESSION_TTL", 10 * 365 * 24 * 3600)
        # 推理批处理大小
        self.clf_batch = _int("HC_CLF_BATCH", 64)
        self.wd3_batch = _int("HC_WD3_BATCH", 32)
        # 解码线程数：解码是纯 CPU 的带宽活，线程开太多反而互相抢核。
        # i5-8300H 这类 4 核 8 线程的笔记本上，8 个线程会让整机卡死，
        # 而吞吐并不会提高，所以默认压到物理核的一半。
        _logical = os.cpu_count() or 4
        self.scan_workers = _int("HC_SCAN_WORKERS", max(2, min(4, _logical // 2)))
        self.wd3_workers = _int("HC_WD3_WORKERS", max(1, min(3, _logical // 4)))
        # 向量 kNN 兜底：每张图都要拿 1 万多维向量和参考矩阵做乘法，
        # 且结果只覆盖「分类器不认识的角色」，收益远小于开销，默认关闭。
        self.knn_enabled = os.environ.get("HC_KNN", "0") == "1"
        # 扫描时把进程降到「低于正常」优先级，保证整机还能正常用
        self.nice = os.environ.get("HC_NICE", "1") == "1"
        # 是否允许把图库暴露到非本机（配合内网穿透）；关闭时仅 127.0.0.1
        self.allow_remote = os.environ.get("HC_ALLOW_REMOTE", "0") == "1"
        # 本机免密开关：默认关闭（本机也要登录，保证认证真实有效）。
        # 仅当明确设为 1 且未开放远程时，本机访问才免密。
        self.local_bypass = os.environ.get("HC_LOCAL_BYPASS", "0") == "1"
        self.cors_origins = [o for o in os.environ.get("HC_CORS_ORIGINS", "").split(",") if o]
        self.db_path = DATA_DIR / "huicang_ng.db"

    def validate(self) -> None:
        if not (0 < self.port < 65536):
            raise ConfigError(f"端口非法: {self.port}")
        if self.clf_batch < 1 or self.wd3_batch < 1:
            raise ConfigError("批大小必须 >= 1")
        for p in (DATA_DIR, STATIC_DIR):
            p.mkdir(parents=True, exist_ok=True)
        if self.allow_remote and not self.jwt_secret:
            # 远程暴露必须有持久密钥，否则重启后所有会话失效且强度不可控
            raise ConfigError("HC_ALLOW_REMOTE=1 时必须设置 HC_SECRET")


settings = Settings()


def require_legacy_models() -> None:
    """启动 AI 前校验内嵌模型存在，缺失则给出明确指引。"""
    missing = []
    if not (LEGACY_WD3 / "model.onnx").exists():
        missing.append(str(LEGACY_WD3 / "model.onnx"))
    if not (LEGACY_WD3 / "selected_tags.csv").exists():
        missing.append(str(LEGACY_WD3 / "selected_tags.csv"))
    if not (LEGACY_CLFDIR / "head.pt").exists():
        missing.append(str(LEGACY_CLFDIR / "head.pt"))
    if not (LEGACY_CLFDIR / "classes.json").exists():
        missing.append(str(LEGACY_CLFDIR / "classes.json"))
    if missing:
        raise ConfigError("内嵌模型文件缺失（应与本软件一起分发，请勿单独移动）:\n  " + "\n  ".join(missing))


def python_exe() -> str:
    return sys.executable
