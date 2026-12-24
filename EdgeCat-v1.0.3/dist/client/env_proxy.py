# -*- coding: utf-8 -*-
"""桌面应用接入：进程级代理变量，让桌面应用与命令行也经 EdgeCat 出网。

为什么单靠系统代理不够：
  系统代理写的是 WinINET（HKCU\\...\\Internet Settings），浏览器与跟随系统
  PAC 的程序（Claude Desktop 等 Electron 应用）会读它；但 Antigravity 的
  language_server（Go 内核）、ChatGPT Desktop 内置的 Codex、各类 CLI/SDK
  只读环境变量 HTTP_PROXY / HTTPS_PROXY，读不到就直接出网。

边界与安全（v1.0.2 加固）：
  · 环境变量是「用户级 + 对之后启动的进程生效」，已在运行的进程不会变；
  · 写的是 HKCU\\Environment，属于持久化改动，必须在停止时还原——
    否则代理关掉后，所有命令行工具会指向一个没人监听的端口而集体超时；
  · 首次写入前会把用户原有的同名变量备份到
    %LOCALAPPDATA%\\EdgeCat\\env_proxy_backup.json，还原时按备份恢复
    （原来没有的删除、原来有的写回），不会抹掉用户自己的代理设置；
  · 备份文件损坏时视为不存在并重建；备份时会过滤掉已经指向本端口的旧值
    （崩溃残留的 EdgeCat 地址不能当成"原值"还原回去）；
  · 没有备份时，只删除精确等于 http://127.0.0.1:<本端口> 的残留，不误删
    用户自己的其它本地代理（Clash 7890 等）；
  · 只有注册表真的发生变化才广播 WM_SETTINGCHANGE；
  · 走直连的目标靠 NO_PROXY 放行：本地/回环/私有网段 + 国内常用域 +
    全部国内大模型域；未列出的国内小众域名会绕一次本地代理（客户端内部
    仍判直连，只是多一次环回，不影响正确性）。

用法：
  python env_proxy.py on        写入（指向 127.0.0.1:18888）
  python env_proxy.py on --port 18888
  python env_proxy.py off       还原
  python env_proxy.py status    只读查看
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import struct
import sys
import time
from pathlib import Path

# v1.13.3：原先顶层 `import winreg` 让整个模块在 Linux/macOS 上无法 import，
# 连带八组离线回归在 CI / 第三方审核环境被判成"环境阻塞"。这里降级为可选导入：
# 非 Windows 平台仍可 import 与跑测试，只是不执行任何注册表/广播动作。
try:
    import winreg
except ImportError:  # pragma: no cover - 非 Windows
    winreg = None

_WINDOWS = winreg is not None and hasattr(ctypes, "windll")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ENV_KEY = r"Environment"
VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
NO_PROXY_VARS = ("NO_PROXY", "no_proxy")
BACKUP_NAME = "env_proxy_backup.json"
PORT_KEY = "_edgecat_port"      # 记录写入时的端口：改过 listen 后仍能按备份还原

# 必须直连的域：本地服务 + 私有网段 + 国内常用站 + 国内大模型端点。
# 后两项与 route_rules.CN_LLM 保持一致；此处重复列出是刻意的——
# env_proxy 会被独立调用（停止脚本、排障），不该为了一个常量去 import 客户端模块。
# 私有网段写成 CIDR：Go（Antigravity language_server）与 curl/Python 都认；
# 旧版把这些目标也送进本地代理，虽然客户端会判直连，但本机服务/内网设备
# 一旦连不上就会被当成需要绕路，属于可以避免的风险。
_NO_PROXY_ITEMS = [
    "localhost", "127.0.0.1", "::1", ".local", ".cn",
    # 私有 / 链路本地 / 保留网段
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "169.254.0.0/16", "100.64.0.0/10", "0.0.0.0/8",
    # 国内常用
    "baidu.com", "qq.com", "tencent.com", "aliyun.com", "aliyuncs.com",
    "taobao.com", "tmall.com", "jd.com", "weibo.com", "bilibili.com",
    "zhihu.com", "163.com", "sina.com", "csdn.net", "gitee.com",
    "douyin.com", "bytedance.com", "volces.com", "volcengine.com",
    # 国内大模型
    "bigmodel.cn", "zhipuai.cn", "moonshot.cn", "kimi.com", "deepseek.com",
    "siliconflow.cn", "modelscope.cn", "xfyun.cn", "baidubce.com",
    "minimax.chat", "minimaxi.com", "stepfun.com", "sensetime.com",
    "hunyuan.tencentcloudapi.com", "tencentcloudapi.com", "01.ai",
    "baichuan-ai.com", "dashscope.aliyuncs.com", "doubao.com",
]
_NO_PROXY = ",".join(_NO_PROXY_ITEMS)


def no_proxy_value() -> str:
    """NO_PROXY 的唯一来源（env_proxy 与单应用启动脚本共用）。"""
    return _NO_PROXY


_SMTO_ABORTIFHUNG = 0x0002
_HWND_BROADCAST = 0xFFFF
_WM_SETTINGCHANGE = 0x001A


def _broadcast() -> None:
    """通知已运行的程序"环境变量变了"。不做这一步，只有新开的进程能看到。"""
    if not _WINDOWS:
        return
    try:
        from ctypes import wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # lParam 必须是指向 UTF-16 "Environment" 的指针；csrss() 会拒绝 Python str。
        # 这里显式声明 argtypes，避免 64 位下字符串被错误压栈。
        user32.SendMessageTimeoutW.argtypes = [
            wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_void_p,
            wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = wt.LPARAM
        buf = ctypes.create_unicode_buffer("Environment")
        res = ctypes.c_size_t(0)
        user32.SendMessageTimeoutW(
            _HWND_BROADCAST, _WM_SETTINGCHANGE, 0, ctypes.addressof(buf),
            _SMTO_ABORTIFHUNG, 2000, ctypes.byref(res))
    except Exception:
        pass


# ───────────────── 资源管理器环境块同步（v1.0.3） ─────────────────
# 为什么不能只依赖广播：
#   HKCU\Environment 只是"新进程的默认值"。删除或写入变量后，只有收到
#   WM_SETTINGCHANGE("Environment") 的进程才会刷新自己的进程环境块；
#   explorer.exe 若因正忙/消息丢失没刷新，注册表虽然已经干净，它之后
#   拉起的每个程序仍会继承 HTTP_PROXY=http://127.0.0.1:<port>。
#   用户看到的就是"EdgeCat 已经关了，新开的桌面应用/命令行仍然断网"；
#   反过来，开启时广播丢失则新程序拿不到代理，可能绕过 EdgeCat 直连。
#   （2026-12-24 实测：停止 EdgeCat 后注册表已干净、18888 无监听，但
#   explorer.exe 的进程环境块仍带着三个旧变量，手动补发广播后才清掉。）
#   所以启用/停用后都主动核对 explorer 的真实环境块：不一致就重试广播 +
#   给 explorer 窗口定向补发 WM_SETTINGCHANGE（绝不终止/重启 explorer）。
#   极端情况下仍不一致时只记录警告；资源管理器保持运行，桌面不受影响，
#   下次广播/清理路径（看门狗、守夜、计划任务、下次启停）还会继续尝试。
# 约束：只读探测、不写任何系统状态；状态已一致时零动作（不广播）。

_ENV_LOG_NAME = "env_proxy.log"
_SHELL_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY")
_NO_SYNC_ENV = "EDGECAT_NO_SHELL_SYNC"      # 置 1 可让离线测试/特殊环境跳过同步


def _data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "EdgeCat"


def _log(msg: str) -> None:
    """把同步动作落到 %LOCALAPPDATA%\\EdgeCat\\env_proxy.log（同 guard.log 目录）。"""
    try:
        d = _data_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / _ENV_LOG_NAME, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def _explorer_pids() -> list[int]:
    """枚举 explorer.exe 进程号（只读）。非 Windows / 失败返回 []。"""
    if not _WINDOWS:
        return []
    try:
        from ctypes import wintypes as wt

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wt.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)   # TH32CS_SNAPPROCESS
        if not snap or snap == ctypes.c_void_p(-1).value:
            return []
        out: list[int] = []
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                if str(pe.szExeFile).lower() == "explorer.exe":
                    out.append(int(pe.th32ProcessID))
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
        return out
    except Exception:
        return []


def _process_env_strings(pid: int) -> list[str] | None:
    """只读读取指定进程的环境块（UTF-16 字符串）。读不到返回 None。

    仅实现 64 位进程布局（PEB → RTL_USER_PROCESS_PARAMETERS → Environment）；
    32 位 Python / 读不到时返回 None，调用方按"未知"降级，不影响正常启停。
    """
    if not _WINDOWS:
        return None
    try:
        from ctypes import wintypes as wt

        class PBI(ctypes.Structure):
            _fields_ = [("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                        ("Reserved2", ctypes.c_void_p), ("Reserved3", ctypes.c_void_p),
                        ("UniqueProcessId", ctypes.c_void_p), ("Reserved4", ctypes.c_void_p)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        k32.OpenProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        k32.ReadProcessMemory.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        ntdll.NtQueryInformationProcess.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                     wt.ULONG, ctypes.POINTER(wt.ULONG)]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long

        def read(h, addr, size):
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t(0)
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, size, ctypes.byref(got)):
                return None
            return buf.raw[: got.value] if got.value else None

        h = k32.OpenProcess(0x1000 | 0x0010, False, int(pid))   # QUERY_LIMITED | VM_READ
        if not h:
            return None
        try:
            pbi = PBI()
            ret = wt.ULONG(0)
            if ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi),
                                               ctypes.byref(ret)) != 0:
                return None
            peb = read(h, pbi.PebBaseAddress, 0x100)
            if not peb:
                return None
            params = struct.unpack_from("<Q", peb, 0x20)[0]
            pp = read(h, params, 0x500)
            if not pp:
                return None
            env_ptr = struct.unpack_from("<Q", pp, 0x80)[0]
            env_size = struct.unpack_from("<Q", pp, 0x3F0)[0]
            data = read(h, env_ptr, int(env_size) if 0 < env_size <= 0x200000 else 131072)
            if not data:
                return None
            text = data.decode("utf-16le", "ignore")
            return [s for s in text.split("\x00") if "=" in s]
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _shell_proxy_state(port: int) -> bool | None:
    """explorer.exe 当前环境块里是否带着指向本端口的 HTTP(S)_PROXY。

    True  = 带着（启用生效 / 停用后残留）
    False = 干净
    None  = 没有可读的 explorer（无桌面会话、权限不足、非 Windows、读取失败）
    """
    if not _WINDOWS:
        return None
    seen = False
    for pid in _explorer_pids():
        env = _process_env_strings(pid)
        if env is None:
            continue
        seen = True
        for item in env:
            name, _, value = item.partition("=")
            if name.upper() in _SHELL_PROXY_NAMES and points_to_port(value, port):
                return True
    return False if seen else None


def _send_to_explorer_windows(timeout_ms: int = 1000) -> int:
    """只给 explorer.exe 的顶层窗口补发 WM_SETTINGCHANGE（广播丢失时的补救）。

    返回成功送达的窗口数。注意：SendMessageTimeoutW 的第 4 个参数是 LPARAM
    （64 位整数/指针），不能直接传 Python str——旧版因此必定抛
    ctypes.ArgumentError 而静默失效。这里把 "Environment" 放进 UTF-16
    缓冲区，只传它的地址。
    """
    if not _WINDOWS:
        return 0
    try:
        from ctypes import wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.SendMessageTimeoutW.argtypes = [
            wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_void_p,
            wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = wt.LPARAM
        pids = set(_explorer_pids())
        if not pids:
            return 0
        buf = ctypes.create_unicode_buffer("Environment")
        lparam = ctypes.addressof(buf)
        result = ctypes.c_size_t(0)
        sent = 0
        EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        user32.EnumWindows.argtypes = [EnumProc, wt.LPARAM]
        user32.EnumWindows.restype = wt.BOOL

        def cb(hwnd, _lparam):
            nonlocal sent
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) in pids:
                ok = user32.SendMessageTimeoutW(
                    hwnd, _WM_SETTINGCHANGE, 0, lparam,
                    _SMTO_ABORTIFHUNG, int(timeout_ms), ctypes.byref(result))
                if ok:
                    sent += 1
            return 1

        user32.EnumWindows(EnumProc(cb), 0)
        return sent
    except Exception:
        return 0


def _sync_shell(port: int, want_on: bool) -> bool | None:
    """把 explorer 的进程环境块对齐到期望状态（只发消息，绝不终止 explorer）。

    want_on=True  → explorer 应带 HTTP(S)_PROXY=http://127.0.0.1:<port>
    want_on=False → explorer 不应再带指向本端口的代理变量
    返回 True=已对齐 / False=对齐失败（已记日志，explorer 保持原样） /
    None=不适用（无 explorer 或已禁用）。
    """
    if not _WINDOWS or os.environ.get(_NO_SYNC_ENV) == "1":
        return None
    if not _explorer_pids():
        return None
    want = bool(want_on)

    def met() -> bool:
        return _shell_proxy_state(port) is want

    def wait(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if met():
                return True
            time.sleep(0.05)
        return met()

    # 总时长封顶约 2 秒：这些调用位于停止/看门狗/清理路径上，explorer 真不
    # 刷新时不能把停止流程拖到 6 秒以上；每轮先广播、还没对齐再给 explorer
    # 窗口定向补发消息（最多 4 轮 / 总预算 deadline 双重封顶）。
    deadline = time.monotonic() + 2.0
    for attempt in range(4):
        if time.monotonic() >= deadline:
            break
        _broadcast()
        if wait(0.35 if attempt == 0 else 0.5):
            return True
        if time.monotonic() >= deadline:
            break
        _send_to_explorer_windows()
        if wait(0.45):
            return True
    # v1.0.3 修正：绝不再强杀/重启 explorer（旧兜底会在 explorer
    # 未按预期重启时把桌面整块弄丢）。只记日志，留待后续广播/清理路径再试。
    _log(f"WARN shell env not refreshed (port={port} want_on={want}); "
         f"explorer left untouched, will retry on next broadcast/cleanup")
    return False


def _refresh_shell(port: int, want_on: bool) -> None:
    """仅在 explorer 状态与期望不符时做同步；一致时零动作（不广播）。"""
    try:
        if not _WINDOWS or os.environ.get(_NO_SYNC_ENV) == "1":
            return
        cur = _shell_proxy_state(port)
        if cur is None:
            # 读不到 explorer 的真实环境块（权限不足 / 非 64 位 / 无桌面会话）：
            # 无从判断是否需要重试，只广播一次让能刷新的程序自己刷新，绝不空等。
            _broadcast()
            return
        if cur == bool(want_on):
            return
        res = _sync_shell(port, want_on)
        if res is True:
            _log(f"shell env refreshed (port={port} want_on={bool(want_on)})")
    except Exception:
        pass


def _set(name: str, value: str) -> None:
    if not _WINDOWS:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _del(name: str) -> None:
    if not _WINDOWS:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except FileNotFoundError:
        pass


def _get(name: str) -> str:
    if not _WINDOWS:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_KEY, 0, winreg.KEY_QUERY_VALUE) as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except Exception:
        return ""


def backup_path() -> Path:
    """备份文件位置：%LOCALAPPDATA%\\EdgeCat\\env_proxy_backup.json。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "EdgeCat" / BACKUP_NAME


def _read_backup() -> dict | None:
    """读原值备份；缺失或损坏一律返回 None（调用方按"没有备份"的安全路径处理）。"""
    try:
        data = json.loads(backup_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            out: dict[str, str] = {}
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, (str, int, float, bool)):
                    out[k] = str(v)
            return out
    except Exception:
        pass
    return None


def _write_backup(data: dict) -> None:
    try:
        p = backup_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _drop_backup() -> None:
    try:
        backup_path().unlink()
    except OSError:
        pass


def points_to_port(value, port: int) -> bool:
    """该值是否精确指向本软件在 port 上的本地代理。

    必须带端口：只看「127.0.0.1:任意端口」会把用户自己的 Clash(7890) 等
    本地代理当成 EdgeCat 残留删掉，属于典型误伤。
    """
    v = str(value or "").strip().lower().rstrip("/")
    if not v:
        return False
    p = int(port)
    return v in (f"http://127.0.0.1:{p}", f"http://localhost:{p}",
                 f"http://[::1]:{p}", f"127.0.0.1:{p}", f"localhost:{p}")


def configured_port(default: int = 18888) -> int:
    """从 config.json 的 listen 解析端口；读不到用默认值（与 apply_proxy 同源）。"""
    try:
        from ecat_cfg import cfg_path
        cfg = json.loads(Path(cfg_path()).read_text(encoding="utf-8"))
        addr = str(cfg.get("listen") or "")
        if ":" in addr:
            return int(addr.rsplit(":", 1)[1])
    except Exception:
        pass
    return default


def inspect(port: int | None = None) -> dict:
    """只读查看实际状态：注册表里是否真的指向本端口、备份是否还在、
    以及 explorer 的进程环境块是否仍带有旧代理（v1.0.3）。"""
    p = int(port or configured_port())
    vals = {name: _get(name) for name in ("HTTP_PROXY", "HTTPS_PROXY")}
    try:
        residue = _shell_proxy_state(p) is True
    except Exception:
        residue = False
    return {
        "port": p,
        "active": all(points_to_port(vals[name], p) for name in vals),
        "values": vals,
        "backup": backup_path().is_file(),
        "shell_residual": residue,
    }


def needs_cleanup(port: int | None = None) -> bool:
    """端口失联时是否还有需要还原的东西（备份存在，或变量精确指向本端口，
    或注册表虽已干净但 explorer 的进程环境块仍带着旧代理）。

    清理侧（看门狗 / 守夜 / 计划任务）先用它判一次：没有本软件写入的痕迹就
    什么都不做，既不写注册表也不广播，避免每分钟空转。
    v1.0.3：把「explorer 仍带残留」也算作需要清理——否则注册表被前一条路径
    清空后（广播没被 explorer 采纳时），后续所有清理路径都会以为无事可做，
    残留就一直留在 explorer 里，新启动的程序继续指向死端口。
    """
    p = int(port or configured_port())
    if backup_path().is_file():
        return True
    if any(points_to_port(_get(name), p) for name in PROXY_VARS):
        return True
    try:
        if _shell_proxy_state(p) is True:
            return True
    except Exception:
        pass
    return False


def enable(port: int = 18888, quiet: bool = False) -> int:
    if not _WINDOWS:
        if not quiet:
            print("[env] 非 Windows 平台：代理变量为 no-op（模块可导入，仅供离线测试）")
        return 0
    port = int(port)
    # 首次开启才备份用户原值；已经存在备份说明是我们自己写的，不能覆盖它。
    backup = _read_backup()
    if backup is None:
        # 备份文件损坏/不可解析：丢弃重建，否则下次还原会拿到坏数据。
        # 同时把指向本端口的旧值过滤掉：崩溃残留的 EdgeCat 地址不是用户原值，
        # 写进备份会在还原时把这个死端口又恢复回去。
        if backup_path().exists():
            try:
                backup_path().unlink()
            except OSError:
                pass
        snap = {PORT_KEY: str(port)}
        seen = set()
        for name in VARS:
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            val = _get(name)
            if val and not points_to_port(val, port):
                snap[key] = val
        _write_backup(snap)
    else:
        # 旧版或异常流程写下的备份里可能混入了本软件地址：清掉再存回去。
        cleaned = {k: v for k, v in backup.items() if not points_to_port(v, port)}
        cleaned[PORT_KEY] = str(port)
        if cleaned != backup:
            _write_backup(cleaned)
    url = f"http://127.0.0.1:{port}"
    changed = False
    for name in PROXY_VARS:
        if _get(name) != url:
            _set(name, url)
            changed = True
    for name in NO_PROXY_VARS:
        if _get(name) != _NO_PROXY:
            _set(name, _NO_PROXY)
            changed = True
    if changed:
        _broadcast()
    # v1.0.3：广播可能丢失（explorer 正忙等）。核对 explorer 是否真的拿到了
    # 这组变量——拿不到就重试广播并定向补发消息（只发消息，绝不终止 explorer），
    # 避免新启动的桌面应用绕过代理。
    _refresh_shell(port, True)
    if changed:
        _log(f"enabled port={port} http_proxy -> {url}")
    if not quiet:
        print(f"[env] 桌面应用接入：已设置代理变量 -> {url}")
        print(f"[env] 直连放行 {len(_NO_PROXY_ITEMS)} 项（本地 + 私有网段 + 国内常用 + 国内大模型）")
        print("[env] 只对之后启动的进程生效；已在运行的桌面应用需完全退出重开")
    return 0


def disable(quiet: bool = False, port: int | None = None) -> int:
    if not _WINDOWS:
        if not quiet:
            print("[env] 非 Windows 平台：代理变量为 no-op（模块可导入，仅供离线测试）")
        return 0
    p = int(port or configured_port())
    backup = _read_backup()
    # 备份里记录了实际写入端口：即使用户后来改了 config.json 的 listen，
    # 也不能把旧端口值当成用户原值还原回去。
    old_p = p
    if isinstance(backup, dict):
        try:
            old_p = int(str(backup.get(PORT_KEY) or p))
        except ValueError:
            old_p = p
    changed = 0
    if backup is not None:
        # 按备份还原：原来有的写回，原来没有的删除。
        # 备份值若本身指向本软件端口（旧版把 EdgeCat 地址记成了原值），忽略并删除，
        # 不能把一个没人监听的端口"还原"回去。
        seen = set()
        restored = 0
        for name in VARS:
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            old = str(backup.get(key) or "")
            cur = _get(name)
            if old and not points_to_port(old, p) and not points_to_port(old, old_p):
                if cur != old:
                    _set(name, old)
                    changed += 1
                restored += 1
            elif cur:
                _del(name)
                changed += 1
        _drop_backup()
        if changed:
            _broadcast()
        # v1.0.3：即使注册表已无变化，也要核对 explorer 是否还带着旧变量并刷新它
        _refresh_shell(p, False)
        if changed:
            _log(f"disabled port={p} restored={restored} cleared={changed}")
        if not quiet:
            if restored or changed:
                print(f"[env] 已还原代理变量（恢复 {restored} 项原值，清除 {changed} 项）")
            else:
                print("[env] 代理变量本就不存在")
        return 0

    # 没有备份（旧版直接写入过 / 备份丢失）：只清精确指向本端口的那一条，
    # 不动用户自己的其它本地代理（如 Clash 7890），避免误删导致别的软件断网。
    removed_proxy = 0
    for name in PROXY_VARS:
        if points_to_port(_get(name), p):
            _del(name)
            removed_proxy += 1
    removed_no = 0
    if removed_proxy:
        for name in NO_PROXY_VARS:
            if _get(name):
                _del(name)
                removed_no += 1
    if removed_proxy or removed_no:
        _broadcast()
    # v1.0.3：注册表没有可删的了，也检查 explorer 环境块里的旧变量
    _refresh_shell(p, False)
    if removed_proxy or removed_no:
        _log(f"disabled port={p} cleared={removed_proxy + removed_no} (no backup)")
    if not quiet:
        removed = removed_proxy + removed_no
        print(f"[env] 已清除 {removed} 项代理变量" if removed else "[env] 未发现本软件写入的代理变量")
    return 0


def status() -> int:
    # Windows 注册表值名不区分大小写：HTTP_PROXY 与 http_proxy 是同一个值。
    # 写入六个名字实际只产生三个键，回读时按小写去重，否则会误报成重复项。
    any_set = False
    seen: set[str] = set()
    for name in VARS:
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        v = _get(name)
        if v:
            any_set = True
            show = v if len(v) <= 100 else v[:97] + "..."
            print(f"  {name} = {show}")
    if not any_set:
        print("  未设置（桌面应用走各自默认策略，通常等于直连）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="为桌面应用写入/还原进程级代理变量")
    ap.add_argument("action", choices=["on", "off", "status"])
    ap.add_argument("--port", type=int, default=None,
                    help="本地代理端口，默认读 config.json 的 listen")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    port = int(args.port or configured_port())
    if args.action == "on":
        return enable(port, args.quiet)
    if args.action == "off":
        return disable(args.quiet, port)
    return status()


if __name__ == "__main__":
    raise SystemExit(main())
