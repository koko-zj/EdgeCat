# -*- coding: utf-8 -*-
"""本地代理健康探针与心跳/进程小工具（P0 稳定性加固共用）。

为什么单独做数据面探活
----------------------
只看「TCP 端口能不能连上」不够：客户端事件循环卡死时，Windows 内核仍会
在 listen backlog 里完成三次握手，`port_open()` 一直返回 True，看门狗和
守夜都会误判为健康，浏览器却一直转圈到超时。

本模块统一三种状态：
  ok    端口在监听，且发一条本地 HTTP 请求能在时限内收到回包字节；
  hung  端口在监听，但数据面没有任何响应（事件循环卡死/进程被挂起）；
  dead  端口根本连不上（进程退出/被杀/尚未启动）。

全部函数只依赖标准库，禁止 import 项目里会触发注册表写入的模块——看门狗、
supervisor、守夜和计划任务清理都会在故障现场调用它。
"""

from __future__ import annotations

import os
import socket
import time
from pathlib import Path

HEARTBEAT_NAME = "supervisor.heartbeat"
WATCHDOG_PID_NAME = "watchdog.pid"

# 不要求 Host / 路径合法：只验证「accept → 读请求 → 回字节」这条事件循环
# 路径没有卡住。用 /edgecat.pac 可绕开进程白名单，避免探活自己刷 403 日志。
_PROBE_REQ = (
    b"GET /edgecat.pac HTTP/1.1\r\n"
    b"Host: 127.0.0.1\r\n"
    b"Connection: close\r\n\r\n"
)


def port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    """端口是否正在监听（只代表内核 accept 队列可用，不代表服务能干活）。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def data_plane(host: str, port: int, timeout: float = 2.0) -> bool:
    """数据面是否活着：发本地 PAC 请求，能收到任意字节即视为活着。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(_PROBE_REQ)
            return bool(s.recv(1))
    except OSError:
        return False


def probe(host: str, port: int, timeout: float = 2.0) -> str:
    """返回 'ok' / 'hung' / 'dead'。

    只用一条连接：连不上=dead；连上后发请求、等回包，超时或收到 EOF=hung。
    先 port_open 再另开连接会多一次握手，也会让“只 accept 一次”的对端
    测出假阴性。
    """
    try:
        s = socket.create_connection((host, int(port)), timeout=min(0.8, float(timeout)))
    except OSError:
        return "dead"
    try:
        s.settimeout(float(timeout))
        s.sendall(_PROBE_REQ)
        return "ok" if s.recv(1) else "hung"
    except socket.timeout:
        return "hung"
    except OSError:
        # 连上之后被重置/立刻关闭：端口曾可连，但数据面没有可用响应
        return "hung"
    finally:
        try:
            s.close()
        except OSError:
            pass


def touch_heartbeat(run_dir: Path) -> None:
    """刷新 supervisor 心跳文件；失败静默（心跳绝不能妨碍主流程）。"""
    try:
        d = Path(run_dir)
        d.mkdir(parents=True, exist_ok=True)
        (d / HEARTBEAT_NAME).write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def heartbeat_age(run_dir: Path) -> float | None:
    """距上次心跳的秒数；文件不存在返回 None。"""
    try:
        st = (Path(run_dir) / HEARTBEAT_NAME).stat()
    except OSError:
        return None
    return max(0.0, time.time() - st.st_mtime)


def pid_alive(pid: int) -> bool:
    """进程是否仍存活（Windows）。非 Windows/异常一律按不存活处理。"""
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD(0)
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == 259            # STILL_ACTIVE
    except Exception:
        return False


def read_pid(path: Path) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def write_pid(path: Path, pid: int | None = None) -> None:
    try:
        Path(path).write_text(str(int(pid or os.getpid())), encoding="utf-8")
    except OSError:
        pass
