# -*- coding: utf-8 -*-
"""关后守夜 —— 「软件已经退了，但系统代理还指着死端口」的最后一道兜底。

为什么需要它（2026-12-12）
--------------------------
撤销代理这件事，写在三条互不依赖的路径上：客户端 atexit、supervisor 的
disable_proxy、停止脚本。但这三条都建立在"进程还有机会执行代码"的前提上，
而现实中用户关软件的方式经常不给这个机会：

  · 任务管理器「结束任务」= TerminateProcess，atexit 不执行；
  · `taskkill /F /T` 杀整个进程树，父子一起消失；
  · 关机/注销时 Windows 只给几秒钟，atexit 里的注册表写入可能被截断。

一旦落进这些分支，结果是：`ProxyEnable=1` 指向 `127.0.0.1:18888`，而 18888
已经没人监听。浏览器的每个请求都发向死端口，用户看到的是**整台机器没网**，
而且重启浏览器没用、重启电脑也可能没用（注册表是持久的）。这是本项目被
反复报成「关掉就断网」的根因。

本脚本的定位
------------
它**不是**守护进程，也不会拉起任何东西（拉起会重演 RID 500 提权悖论，见
proxy_cleanup.py 的注释）。它只是一段**活几十秒就自己退出**的短命进程，
被停止脚本/界面在"即将退出"时顺手拉起来，只做一件事：

    端口不在监听 且 系统代理仍指向本端口  →  按快照还原用户原始配置

判据与 proxy_cleanup.py 一致（同一个 proxy_lifecycle.release），区别只在
时间尺度：cleanup 由计划任务每分钟跑一次，本脚本在关机后的头 60 秒内每 2
秒盯一次——用户感受里"关掉就断网"的那几十秒正好被它盖住。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import apply_proxy  # noqa: E402
import proxy_lifecycle  # noqa: E402

PID_NAME = "proxy_guard.pid"
LOG_NAME = "guard.log"
DEFAULT_SECONDS = 60.0
POLL = 2.0


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n"
    try:
        with open(apply_proxy.data_dir() / LOG_NAME, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        exit_code = ctypes.c_ulong(0)
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        k32.CloseHandle(handle)
        return bool(ok) and exit_code.value == 259         # STILL_ACTIVE
    except Exception:
        return False


def claim_slot() -> bool:
    """同一个时刻只留一个守夜进程，避免连点几次停止就起一堆。"""
    p = apply_proxy.data_dir() / PID_NAME
    try:
        if p.is_file():
            if _pid_alive(int(p.read_text(encoding="utf-8").strip() or 0)):
                return False
        p.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except (OSError, ValueError):
        return True


def sweep(port: int, host: str = "127.0.0.1") -> str:
    """扫一次。返回动作说明（空串 = 不需要动）。"""
    if proxy_lifecycle.port_open(host, port):
        return ""                              # 端口还活着，代理指向它是正确的
    # `_ours` 已同时识别本地 PAC（AutoConfigURL）与旧版 ProxyServer 两种写法
    if not apply_proxy._ours(port):
        return ""
    apply_proxy.restore_snapshot(port, force=True)
    return f"port {port} dead -> proxy restored (guard)"


def main() -> int:
    ap = argparse.ArgumentParser(description="关后守夜：撤掉指向死端口的系统代理")
    ap.add_argument("--port", type=int, default=0, help="要盯的端口，默认读 config.json")
    ap.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    ap.add_argument("--once", action="store_true", help="只扫一次（测试用）")
    args = ap.parse_args()

    host, cfg_port = proxy_lifecycle.configured_listen()
    port = args.port or cfg_port

    if args.once:
        action = sweep(port, host)
        print(action or "[guard] nothing to do")
        return 0

    if not claim_slot():
        return 0

    deadline = time.time() + max(1.0, args.seconds)
    acted = False
    while time.time() < deadline:
        action = sweep(port, host)
        if action:
            log(action)
            acted = True
            break
        # 环境变量代理也要顺手清：它会让命令行工具集体指向死端口，
        # 且是持久化改动，界面上看不出来。
        try:
            import env_proxy
            if any(env_proxy._get(n) for n in ("HTTP_PROXY", "HTTPS_PROXY")):
                env_proxy.disable(quiet=True)
                log("[guard] env proxy vars cleared")
        except Exception:
            pass
        time.sleep(POLL)

    if not acted:
        log(f"[guard] port {port} stayed healthy for {args.seconds:.0f}s")
    try:
        (apply_proxy.data_dir() / PID_NAME).unlink()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
