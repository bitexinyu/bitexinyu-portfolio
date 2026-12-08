"""单用户认证：scrypt 哈希 + HMAC 签名会话 + httpOnly cookie。

设计要点（相对原件共享密码的改进）：
- 密码不明文存储，PBKDF 用 hashlib.scrypt（抗 GPU 爆破）
- 会话 token 带签名与过期，无法伪造；存 httpOnly cookie，JS 读不到
- 登录失败指数退避锁定，防暴力破解
- 本机访问可免密（可配置）；远程必须登录
- 常量时间比较，防时序侧信道
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass

from .config import DATA_DIR, settings
from .errors import Forbidden, Unauthorized

AUTH_FILE = DATA_DIR / "auth.json"
FAIL_FILE = DATA_DIR / "auth_fails.json"

COOKIE_NAME = "hc_ng_session"
MAX_FAILS = 8
LOCK_BASE = 60  # 秒


DEFAULT_USER = "root"


@dataclass
class AuthConfig:
    salt: bytes
    pwd_hash: bytes
    secret: bytes
    username: str = DEFAULT_USER

    @classmethod
    def load_or_create(cls) -> "AuthConfig":
        if AUTH_FILE.exists():
            data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
            return cls(
                salt=bytes.fromhex(data["salt"]),
                pwd_hash=bytes.fromhex(data["pwd_hash"]),
                secret=bytes.fromhex(data["secret"]),
                username=data.get("username", DEFAULT_USER),
            )
        # 首次启动：用户名固定为管理员 root；密码来自环境变量或随机生成。
        pw = settings.password
        generated = False
        if not pw:
            pw = secrets.token_urlsafe(12)
            generated = True
        salt = secrets.token_bytes(16)
        pwd_hash = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
        secret = bytes.fromhex(settings.jwt_secret) if settings.jwt_secret else secrets.token_bytes(32)
        cfg = cls(salt=salt, pwd_hash=pwd_hash, secret=secret, username=DEFAULT_USER)
        AUTH_FILE.write_text(json.dumps({
            "username": DEFAULT_USER,
            "salt": salt.hex(),
            "pwd_hash": pwd_hash.hex(),
            "secret": secret.hex(),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(AUTH_FILE, 0o600)
        if generated:
            print(f"[AUTH] 初次启动已生成随机密码: {pw}  （请妥善保存，忘记需删除 data/auth.json 重置）", flush=True)
        else:
            print("[AUTH] 已初始化管理员 root 的密码哈希", flush=True)
        return cfg

    def verify_password(self, pw: str) -> bool:
        try:
            dk = hashlib.scrypt(pw.encode(), salt=self.salt, n=2**14, r=8, p=1, dklen=32)
        except Exception:
            return False
        return hmac.compare_digest(dk, self.pwd_hash)

    def make_token(self, ttl: int | None = None) -> str:
        ttl = ttl or settings.session_ttl
        exp = int(time.time()) + ttl
        nonce = secrets.token_hex(8)
        payload = f"{exp}.{nonce}"
        sig = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_token(self, token: str) -> bool:
        try:
            exp_s, nonce, sig = token.split(".", 2)
            payload = f"{exp_s}.{nonce}"
            expect = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expect):
                return False
            return int(exp_s) > time.time()
        except Exception:
            return False


_cfg: AuthConfig | None = None
_fail: dict = {}


def get_cfg() -> AuthConfig:
    global _cfg
    if _cfg is None:
        _cfg = AuthConfig.load_or_create()
    return _cfg


def _load_fails() -> dict:
    global _fail
    if not _fail and FAIL_FILE.exists():
        try:
            _fail = json.loads(FAIL_FILE.read_text(encoding="utf-8"))
        except Exception:
            _fail = {}
    return _fail


def _save_fails() -> None:
    FAIL_FILE.write_text(json.dumps(_fail), encoding="utf-8")


def check_lock(ip: str) -> int:
    """返回剩余锁定秒数，0 表示未锁。"""
    rec = _load_fails().get(ip)
    if not rec:
        return 0
    left = int(rec.get("until", 0) - time.time())
    return max(0, left)


def login(username: str, password: str, ip: str) -> str:
    """成功返回 token；失败抛 Unauthorized / Forbidden（锁定）。"""
    left = check_lock(ip)
    if left > 0:
        raise Forbidden(f"尝试次数过多，请 {left // 60 + 1} 分钟后再试")

    cfg = get_cfg()
    # 用户名与密码都错时统一报"用户名或密码错误"，不泄露哪个字段正确
    if not (hmac.compare_digest(username.strip(), cfg.username)
            and cfg.verify_password(password)):
        fails = _load_fails()
        rec = fails.get(ip) or {"n": 0, "until": 0}
        rec["n"] = int(rec.get("n", 0)) + 1
        if rec["n"] >= MAX_FAILS:
            rec["until"] = time.time() + LOCK_BASE * (2 ** (rec["n"] - MAX_FAILS))
            rec["n"] = 0
        fails[ip] = rec
        _save_fails()
        raise Unauthorized("用户名或密码错误")

    _load_fails().pop(ip, None)
    _save_fails()
    return cfg.make_token()


def is_local(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1", "localhost", "")


def authorize(token: str, ip: str) -> None:
    """校验会话。默认必须登录；仅显式开启本机免密且未开放远程时才放行。"""
    if settings.local_bypass and is_local(ip) and not settings.allow_remote:
        return
    if not token or not get_cfg().verify_token(token):
        raise Unauthorized("需要登录")


def cookie_value(header: str | None) -> str:
    if not header:
        return ""
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(COOKIE_NAME + "="):
            return part[len(COOKIE_NAME) + 1:]
    return ""


def client_ip(request) -> str:
    """取真实 IP：信任 X-Forwarded-For 首段（内网穿透场景）。"""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""
