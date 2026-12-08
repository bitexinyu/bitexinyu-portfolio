"""绘藏 NG 启动器：默认不启动，点「开始」才起服务；关窗必停，绝不留后台。

行为约定（按用户要求）：
  · 打开窗口不会自动启动服务，必须手动点「开始」
  · 点「停止并退出」或直接关窗（X），服务立即停止，不留任何后台进程
  · 即使启动器被强制结束（任务管理器 / 崩溃），服务也会被系统连坐清理
  · 服务只监听 127.0.0.1:8766

双重保险：
  1) Windows 作业对象（Job Object）+ KILL_ON_JOB_CLOSE：
     启动器句柄一关，系统直接杀子进程，不依赖我们的代码执行。
  2) 服务端 parent-watch：每 3 秒确认启动器还活着，否则自己退出。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import tkinter as tk
import webbrowser

PORT = 8766
URL = f"http://127.0.0.1:{PORT}"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def app_root() -> str:
    """exe 所在目录（frozen 时用 exe 路径，脚本运行时用脚本路径）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


ROOT = app_root()
CORE = os.path.join(ROOT, "_core") if os.path.isdir(os.path.join(ROOT, "_core")) else ROOT
PY = os.path.join(CORE, "runtime", "pythonw.exe")
RUN = os.path.join(CORE, "run.py")
DATA = os.path.join(ROOT, "data")


def port_open(timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=timeout):
            return True
    except OSError:
        return False


def port_owner_pids() -> set[str]:
    """用 netstat 找监听 8766 的进程号，不依赖 psutil。"""
    pids: set[str] = set()
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=8,
        ).stdout
    except Exception:
        return pids
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{PORT}") and parts[3].upper() == "LISTENING":
            pids.add(parts[4])
    return pids


def bind_kill_on_close(proc: subprocess.Popen) -> bool:
    """把子进程放进「句柄关闭即全杀」的作业对象。

    这是最硬的一层：启动器无论是正常退出、被任务管理器结束，还是崩掉，
    只要它的进程句柄关闭，Windows 就把作业里的所有进程一起杀掉，
    不需要我们任何代码来得及执行。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info),
                                           ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return False
        if not k32.AssignProcessToJobObject(job, int(proc._handle)):
            k32.CloseHandle(job)
            return False
        # 句柄要一直持有，否则作业被关闭反而会立刻杀进程
        proc._hc_job = job  # type: ignore[attr-defined]
        return True
    except Exception:
        return False


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.proc: subprocess.Popen | None = None

        root.title("绘藏 NG")
        root.geometry("448x224")
        root.resizable(False, False)
        root.configure(bg="#0f1319")
        try:
            root.iconbitmap(os.path.join(ROOT, "huicang.ico"))
        except Exception:
            pass

        tk.Label(root, text="绘藏 NG", bg="#0f1319", fg="#e8eef8",
                 font=("Microsoft YaHei UI", 17, "bold")).pack(pady=(18, 2))
        self.status = tk.Label(root, text="服务未启动", bg="#0f1319", fg="#8b98ad",
                               font=("Microsoft YaHei UI", 9))
        self.status.pack()

        bar = tk.Frame(root, bg="#0f1319")
        bar.pack(pady=16)
        self.btn_start = tk.Button(bar, text="开始", command=self.start,
                                   width=9, relief="flat", cursor="hand2",
                                   bg="#6ea8ff", fg="#071426",
                                   font=("Microsoft YaHei UI", 10, "bold"),
                                   activebackground="#8dbcff")
        self.btn_start.pack(side="left", padx=5)
        self.btn_open = tk.Button(bar, text="打开界面", command=self.open_ui,
                                  width=9, relief="flat", cursor="hand2",
                                  bg="#1b2230", fg="#c9d4e4",
                                  font=("Microsoft YaHei UI", 10),
                                  activebackground="#252f40")
        self.btn_open.pack(side="left", padx=5)
        self.btn_stop = tk.Button(bar, text="停止并退出", command=self.stop_and_exit,
                                  width=10, relief="flat", cursor="hand2",
                                  bg="#1b2230", fg="#c9d4e4",
                                  font=("Microsoft YaHei UI", 10),
                                  activebackground="#252f40")
        self.btn_stop.pack(side="left", padx=5)

        self.tip = tk.Label(root, text="关闭本窗口会彻底停止服务，不留后台进程",
                            bg="#0f1319", fg="#5b6678",
                            font=("Microsoft YaHei UI", 8))
        self.tip.pack(side="bottom", pady=9)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 只反映现状，不自动启动
        self.root.after(80, self.refresh)
        # 每 1.5 秒核对一次真实状态：服务被外部结束（任务管理器、
        # 崩溃、被其他程序杀掉）时，窗口文字必须跟着变，不能停在
        # 过期的“服务运行中”。
        self.root.after(1500, self._tick)

    # ---------------------------------------------------------------- 状态
    def _tick(self) -> None:
        """定时核对：把窗口上的状态拉回真实情况。"""
        try:
            if not getattr(self, "_busy_flag", False):
                self.refresh()
        except Exception:
            pass
        try:
            self.root.after(1500, self._tick)
        except Exception:
            pass

    def refresh(self) -> None:
        if port_open():
            self.set_status(f"服务运行中 · {URL}")
            self.btn_start.config(state="disabled")
            self.btn_open.config(state="normal")
        else:
            self.set_status("服务未启动，点「开始」")
            self.btn_start.config(state="normal")
            self.btn_open.config(state="disabled")

    def set_status(self, text: str) -> None:
        self.status.config(text=text)
        try:
            self.root.update_idletasks()
        except Exception:
            pass

    def _busy(self, on: bool) -> None:
        self._busy_flag = bool(on)
        state = "disabled" if on else "normal"
        self.btn_start.config(state=state)
        self.btn_stop.config(state=state)
        self.root.update_idletasks()

    # ---------------------------------------------------------------- 启动
    def start(self) -> None:
        if port_open():
            self.refresh()
            return
        if not os.path.isfile(PY) or not os.path.isfile(RUN):
            self.set_status("缺少运行环境，请确认 _core 目录完整")
            return

        self._busy(True)
        self.set_status("正在启动…")
        os.makedirs(DATA, exist_ok=True)
        log = os.path.join(DATA, "server.log")
        env = dict(os.environ)
        env["HC_PARENT_PID"] = str(os.getpid())
        with open(log, "ab") as fh:
            self.proc = subprocess.Popen(
                [PY, RUN], cwd=CORE, stdout=fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                close_fds=True, env=env,
            )
        # 第一层保险：启动器一死，系统连坐
        bind_kill_on_close(self.proc)

        deadline = time.time() + 120
        while time.time() < deadline:
            if port_open(0.4):
                self._busy(False)
                self.refresh()
                self.open_ui()
                return
            if self.proc.poll() is not None:
                break
            self.root.update()
            time.sleep(0.3)
        self._busy(False)
        if self.proc.poll() is not None:
            self.set_status("启动失败，详见 data\\server.log")
        else:
            self.set_status("启动较慢，稍后点「打开界面」")
        self.refresh()

    def open_ui(self) -> None:
        if not port_open():
            self.set_status("服务未启动，请先点「开始」")
            self.refresh()
            return
        webbrowser.open(URL)

    # ---------------------------------------------------------------- 停止
    def stop_service(self) -> None:
        """停服务：先温和结束，再强杀，最后反复确认端口已释放。

        宁可多等几秒，也不允许留下任何还在跑的东西。
        """
        self.set_status("正在停止…")
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=8)
            except Exception:
                pass

        # 兜底 1：按端口找占用者，连子进程树一起强杀
        for pid in port_owner_pids():
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", pid],
                               capture_output=True, creationflags=NO_WINDOW, timeout=10)
            except Exception:
                pass

        # 兜底 2：反复确认，直到端口真的释放（最多约 15 秒）
        for _ in range(30):
            if not port_open(0.3) and not port_owner_pids():
                break
            for pid in port_owner_pids():
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", pid],
                                   capture_output=True, creationflags=NO_WINDOW, timeout=10)
                except Exception:
                    pass
            time.sleep(0.5)

        self.proc = None
        self.set_status("已停止")

    def stop_and_exit(self) -> None:
        self._busy(True)
        self.stop_service()
        self.root.destroy()

    def on_close(self) -> None:
        # 关窗就等于停止，不留后台
        self.stop_service()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
