# -*- coding: utf-8 -*-
"""本地代理的客户端进程白名单（v1.0.1）。

为什么需要它
------------
Windows 系统代理/PAC 只决定「程序把请求发给谁」，不决定「谁有权使用本地代理」。
仓库的本地代理监听 127.0.0.1:<port>，任何本机进程都能直接连上来；而 Windows
防火墙不过滤回环（127.0.0.1）流量 —— 于是一个被防火墙禁止出站的软件（Adobe、
Autodesk 之类），只要它读取系统 PAC，就能把请求交给本地代理，由代理进程替它
出网，防火墙看到的出站程序是客户端/运行时，而不是它。

本模块在 accept 之后、转发之前，用连接四元组反查客户端 PID，再取进程完整
路径，与 config.json 的 `proxy_allow` 比对：

  · `proxy_allow` 缺省或为空数组：不限制（保持旧行为，兼容旧配置）
  · 只写文件名：按 exe 名匹配，不区分大小写，如 msedge.exe / chrome.exe
  · 写成完整路径：按完整路径匹配，如 C:\\Program Files\\...\\msedge.exe
  · 支持 * ? 通配符（fnmatch 语义，小心别写成 *.exe 把所有人都放进来）
  · 客户端自身运行时（self_exe，自检/诊断需要经本地代理测速）自动放行

限制（必须知道）
----------------
这是应用层准入，不是内核级隔离：恶意代码可以注入白名单进程借道，也能在
同一个用户下伪造 exe 文件名（完整路径可减少伪造面）。对 Adobe/Autodesk
这类正常软件足够；要对抗恶意程序需要 WFP/AppContainer 级别的隔离。

Windows 防火墙拦不住回环，因此校验只能放在代理这一层；把端口改隐蔽也没用，
系统 PAC 地址本身就会告诉任何读取系统代理配置的程序端口是多少。
"""

from __future__ import annotations

import ctypes
import fnmatch
import ntpath
import os
import re
import socket
import sys
import time
from ctypes import wintypes

AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_ALL = 5
MIB_TCP_STATE_ESTAB = 5
ERROR_INSUFFICIENT_BUFFER = 122
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


_IPHLPAPI = None
_K32 = None


def _iphlpapi():
    global _IPHLPAPI
    if _IPHLPAPI is None:
        _IPHLPAPI = ctypes.WinDLL("iphlpapi")
    return _IPHLPAPI


def _k32():
    """缓存 kernel32 的函数原型（每条白名单连接都要查一次 PID，别重复加载 DLL）。"""
    global _K32
    if _K32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _K32 = k32
    return _K32


def parse_entries(value) -> list[str]:
    """把配置值/输入框文本归一成去重后的白名单列表（顺序保留）。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[\r\n,;，；]+", value)
    elif isinstance(value, (list, tuple, set)):
        parts = [str(x) for x in value]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in parts:
        s = str(raw).strip().strip('"').strip("'")
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def format_entries(entries) -> str:
    """配置列表 -> 界面输入框文本（逗号分隔）。"""
    return ", ".join(parse_entries(entries))


def _entry_matches(exe_path: str, entry: str) -> bool:
    if not exe_path or not entry:
        return False
    exe_l = exe_path.replace("/", "\\").lower()
    ent = str(entry).strip().strip('"').strip("'").replace("/", "\\").lower()
    if not ent:
        return False
    if "\\" in ent or ":" in ent:
        # 完整路径（可含通配符）
        if any(ch in ent for ch in "*?"):
            return fnmatch.fnmatch(exe_l, ent)
        try:
            return exe_l == ntpath.normpath(ent).lower()
        except Exception:
            return exe_l == ent
    return fnmatch.fnmatch(ntpath.basename(exe_l), ent)


def exe_allowed(exe_path: str, entries: list[str], self_exe: str = "") -> bool:
    if not exe_path:
        return False
    if self_exe and exe_path.replace("/", "\\").lower() == \
            str(self_exe).replace("/", "\\").lower():
        return True
    for ent in entries:
        if _entry_matches(exe_path, ent):
            return True
    return False


def _decode_port(dw: int) -> int:
    return socket.ntohs(int(dw) & 0xFFFF)


def _tcp_rows(family: int):
    """返回 [(local_port, remote_port, state, pid), ...]；失败返回 []。"""
    iphlp = _iphlpapi()
    size = wintypes.DWORD(0)
    ret = iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, family,
                                    TCP_TABLE_OWNER_PID_ALL, 0)
    if ret not in (0, ERROR_INSUFFICIENT_BUFFER):
        return []
    buf = ctypes.create_string_buffer(size.value + 4096)
    sz = wintypes.DWORD(len(buf))
    ret = iphlp.GetExtendedTcpTable(buf, ctypes.byref(sz), False, family,
                                    TCP_TABLE_OWNER_PID_ALL, 0)
    if ret != 0:
        return []
    num = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
    base = ctypes.addressof(buf) + ctypes.sizeof(wintypes.DWORD)
    row_cls = _MIB_TCPROW_OWNER_PID if family == AF_INET else _MIB_TCP6ROW_OWNER_PID
    row_size = ctypes.sizeof(row_cls)
    rows = []
    for i in range(min(int(num), 65536)):
        try:
            r = row_cls.from_address(base + i * row_size)
            rows.append((_decode_port(r.dwLocalPort), _decode_port(r.dwRemotePort),
                         int(r.dwState), int(r.dwOwningPid)))
        except Exception:
            break
    return rows


def peer_pid(listen_port: int, peer_ip: str, peer_port: int, retries: int = 3) -> int:
    """由客户端连接反查 PID：客户端本地端口 = peer_port，远端端口 = listen_port。"""
    if not listen_port or not peer_port:
        return 0
    family = AF_INET6 if ":" in str(peer_ip or "") else AF_INET
    for attempt in range(max(1, retries)):
        for lport, rport, state, pid in _tcp_rows(family):
            if lport == int(peer_port) and rport == int(listen_port) \
                    and state == MIB_TCP_STATE_ESTAB and pid > 0:
                return pid
        if attempt + 1 < retries:
            time.sleep(0.01)
    return 0


def process_path(pid: int) -> str:
    """取进程完整 exe 路径；失败返回空串。"""
    if not pid or pid <= 0:
        return ""
    try:
        k32 = _k32()
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return buf.value
            return ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def self_exe_path() -> str:
    """当前进程真实的 exe 路径（不依赖 sys.executable，避免入口被包装时对不上）。"""
    return process_path(os.getpid()) or sys.executable


def client_peer_info(peer, listen_port: int, retries: int = 1) -> tuple[int, str]:
    """（总览实时信息用）反查一条连接对应的客户端 (pid, exe 完整路径)。

    与 check_peer 共用同一套查询；不做白名单判定，失败返回 (0, '')，
    绝不能因为反查失败影响转发（调用方已包 try）。
    """
    try:
        if not isinstance(peer, (tuple, list)) or len(peer) < 2:
            return 0, ""
        peer_ip, peer_port = str(peer[0]), int(peer[1])
        pid = peer_pid(listen_port, peer_ip, peer_port, retries=retries)
        if not pid:
            return 0, ""
        return pid, process_path(pid)
    except Exception:
        return 0, ""


def check_peer(peer, listen_port: int, entries: list[str],
               self_exe: str = "") -> tuple[bool, str, int]:
    """检查一条已 accept 的连接。

    peer 是 asyncio StreamWriter.get_extra_info("peername") 的返回值。
    返回 (allowed, exe_path, pid)。entries 为空时直接放行（不查表）。
    白名单模式下解析不出一律拒绝（fail-closed），避免查询竞态变成绕过口子。
    """
    if not entries:
        return True, "", 0
    try:
        if isinstance(peer, (tuple, list)) and len(peer) >= 2:
            peer_ip, peer_port = str(peer[0]), int(peer[1])
        else:
            return False, "", 0
        pid = peer_pid(listen_port, peer_ip, peer_port)
        if not pid:
            return False, "", 0
        exe = process_path(pid)
        if not exe:
            return False, "", pid
        return exe_allowed(exe, entries, self_exe=self_exe), exe, pid
    except Exception:
        return False, "", 0
