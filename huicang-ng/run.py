"""绘藏 NG 启动入口。"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from app.core.config import settings  # noqa: E402


def _watch_parent() -> None:
    """启动器窗口关掉后自动退出，不留下无主后台进程。

    以前关了窗口服务还在后台跑（用户看不到、也不知道怎么停），
    所以由启动器把自己的 PID 传进来，这里定期确认它是否还活着。
    """
    pid = (os.environ.get("HC_PARENT_PID") or "").strip()
    if not pid.isdigit() or os.name != "nt":
        return
    import ctypes
    import threading
    import time

    k32 = ctypes.windll.kernel32
    QUERY = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    STILL_ACTIVE = 259

    def loop() -> None:
        while True:
            time.sleep(3)
            h = k32.OpenProcess(QUERY, False, int(pid))
            if not h:
                break
            code = ctypes.c_ulong(0)
            alive = (k32.GetExitCodeProcess(h, ctypes.byref(code))
                     and code.value == STILL_ACTIVE)
            k32.CloseHandle(h)
            if not alive:
                break
        print("[绘藏 NG] 启动器已关闭，服务退出", flush=True)
        os._exit(0)

    threading.Thread(target=loop, daemon=True, name="parent-watch").start()


def main() -> None:
    settings.validate()
    _watch_parent()
    import uvicorn
    print(f"[绘藏 NG] http://{settings.host}:{settings.port}", flush=True)
    if settings.allow_remote:
        print("[安全] 已允许远程访问，请务必设置强密码 HC_PASSWORD 与 HC_SECRET", flush=True)
    uvicorn.run(
        "app.api.app:app",
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
