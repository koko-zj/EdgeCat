# -*- coding: utf-8 -*-
"""独立看门狗：保证系统代理永远不指向一个没人监听的端口。

为什么需要第三层
----------------
第 1 层在客户端里（bind 成功才指向、退出即撤销），第 2 层在 supervisor 里
（客户端一死就撤销并重启）。但这两层属于**同一棵进程树**：任务管理器结束
进程树、上层会话回收、关机策略都会把它们一起 TerminateProcess 掉。被强杀
的进程不会执行 atexit，注册表里的 ProxyEnable=1 就留在原地——浏览器于是把
每个请求都发向死端口，表现为"整台机器没网"，连百度都打不开。

本进程不属于任何登录会话的进程树：它以独立进程常驻（--loop，由 HKCU Run
在登录时拉起），每分钟自查一次。若已获得管理员权限，也可以改用计划任务
（tools\\install_watchdog.ps1），那样连"整棵 user 进程被批量结束"都能兜住；
本机策略下创建计划任务被拒绝，因此默认走常驻进程。

两个动作，顺序不可颠倒
----------------------
1. 端口不在监听 → **先无条件撤销系统代理**（先恢复直连，国内立刻可用）。
2. 然后且仅当用户没有显式停止（.run\\stop.flag 不存在）才拉起 supervisor，
   由它在监听成功之后再指回去。

只对 config.json 里的正式端口生效：临时实例（1889x）不归它管。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent          # dist/client
ROOT = HERE.parent.parent                        # EdgeCat
RUN = ROOT / ".run"
LOG = RUN / "watchdog.log"
STATE = RUN / "watchdog.state"
STOP_FLAG = RUN / "stop.flag"
LAUNCHER = HERE / "launch_silent.py"

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

sys.path.insert(0, str(HERE))
import proxy_lifecycle  # noqa: E402


def note(msg: str) -> None:
    """只在状态变化时落盘，避免每分钟一行把日志刷成噪音。"""
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def remember(state: str) -> None:
    try:
        STATE.write_text(state, encoding="utf-8")
    except Exception:
        pass


def recall() -> str:
    try:
        return STATE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def single_instance():
    """全局命名互斥体：只允许一个常驻看门狗。

    为什么需要：VBS（登录自启）和 EdgeCat-启动.bat 都会尝试拉起它。没有互斥体时
    会累积多个 --loop 进程，每分钟各自写一次注册表，形成无谓的广播风暴。
    返回句柄（需保持引用）或 None（已有实例）。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(None, False, "Global\\EdgeCat-watchdog")
        if not handle:
            return None
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return object()


def pythonw() -> str:
    """优先无窗口解释器：计划任务若用 python.exe 调起，子进程会闪黑框。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        alt = exe.with_name("pythonw.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def launch_supervisor() -> bool:
    """脱离当前进程拉起 supervisor；watchdog 自身随即退出。"""
    if not LAUNCHER.exists():
        note(f"missing launcher: {LAUNCHER}")
        return False
    env = os.environ.copy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)          # 代理指回自己是死循环
    env["PYTHONIOENCODING"] = "utf-8"
    base = [pythonw(), str(LAUNCHER)]
    kwargs = dict(cwd=str(ROOT), env=env, close_fds=True,
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL)
    for flags in (CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB,
                  CREATE_NO_WINDOW | DETACHED_PROCESS):
        try:
            subprocess.Popen(base, creationflags=flags, **kwargs)
            return True
        except OSError:
            continue            # 宿主 job 不允许 breakaway 时退回普通 detach
    return False


def main() -> int:
    host, port = proxy_lifecycle.configured_listen()
    alive = port_open(host, port)

    if alive:
        # 监听在 → 代理必须指向它（自愈"代理被人为关掉/被别的工具改掉"）
        if not proxy_lifecycle.points_to(port):
            try:
                proxy_lifecycle.acquire(port)
                note(f"proxy re-acquired -> 127.0.0.1:{port} (listener is up)")
            except Exception as exc:
                note(f"acquire failed: {type(exc).__name__}: {exc}")
        if recall() != f"up:{port}":
            remember(f"up:{port}")
        return 0

    # 监听不在 → 先撤代理，这是本文件存在的理由
    try:
        released = proxy_lifecycle.release(port)
    except Exception as exc:
        released = False
        note(f"release failed: {type(exc).__name__}: {exc}")

    if STOP_FLAG.exists():
        if released:
            note(f"stopped by user: proxy released ({port} not listening)")
        remember("stopped")
        return 2             # 2 = 用户已显式停止，--loop 据此退出（不予复活）

    prev = recall()
    started = launch_supervisor()
    if prev != "down" or released:
        note(f"port {port} not listening -> proxy released"
             f"{' , supervisor started' if started else ' , launch failed'}")
    remember("down")
    return 0


if __name__ == "__main__":
    if "--loop" in sys.argv:
        # 常驻模式：独立进程，不由 supervisor 派生，因此不会被 supervisor 的
        # 重启逻辑或客户端崩溃连带影响。
        _guard = single_instance()
        if _guard is None:
            note("another watchdog already running, exit")
            sys.exit(0)
        while True:
            try:
                if main() == 2:          # 用户按了 EdgeCat-停止.bat
                    note("stop.flag present, watchdog exits")
                    break
            except Exception:
                note("loop iteration failed:\n" + traceback.format_exc())
            time.sleep(60)
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:
        note("fatal:\n" + traceback.format_exc())
        raise
