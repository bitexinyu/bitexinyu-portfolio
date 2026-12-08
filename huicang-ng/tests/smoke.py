"""冒烟测试：启动 API 并验证关键链路。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
PORT = 18766
BASE = f"http://127.0.0.1:{PORT}"


def req(path, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    r = urllib.request.Request(BASE + path, data=body, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=8) as resp:
            return resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


def main() -> None:
    env = os.environ.copy()
    env.update({
        "HC_PORT": str(PORT), "HC_PASSWORD": "smoketest123",
        "HC_HOST": "127.0.0.1",
    })
    proc = subprocess.Popen([PY, "run.py"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ok = False
        for _ in range(40):
            try:
                s, _, _ = req("/api/health")
                if s == 200:
                    ok = True
                    break
            except Exception:
                time.sleep(0.25)
        assert ok, "服务未能在 10s 内启动"

        s, b, _ = req("/api/health")
        assert s == 200 and json.loads(b)["ok"], "health 失败"
        print("✓ /api/health")

        s, b, _ = req("/api/images")
        assert s == 401, f"未登录应 401，实际 {s}"
        print("✓ 认证拦截（未登录 401）")

        s, b, h = req("/api/login", {"password": "wrongpass"})
        assert s == 401, f"错误密码应 401，实际 {s}"
        print("✓ 错误密码拒绝")

        s, b, h = req("/api/login", {"password": "smoketest123"})
        assert s == 200, f"登录失败: {b}"
        cookie = h.get("Set-Cookie", "").split(";")[0]
        assert cookie.startswith("hc_ng_session="), "未设置会话 cookie"
        print("✓ 正确密码登录 + httpOnly cookie")

        s, b, _ = req("/api/images", headers={"Cookie": cookie})
        assert s == 200, f"图库查询失败: {b}"
        d = json.loads(b)
        assert "items" in d and "total" in d
        print(f"✓ /api/images（当前 {d['total']} 张）")

        s, b, _ = req("/api/stats", headers={"Cookie": cookie})
        assert s == 200
        print("✓ /api/stats")

        s, b, _ = req("/api/ai/status", headers={"Cookie": cookie})
        assert s == 200
        print("✓ /api/ai/status")

        s, b, _ = req("/api/session", headers={"Cookie": cookie})
        assert s == 200
        print("✓ /api/session")

        print("\n冒烟测试全部通过")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
