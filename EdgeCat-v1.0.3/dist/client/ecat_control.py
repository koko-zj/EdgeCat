#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""EdgeCat 控制中枢。

设计意图：把「启动 / 停止 / 状态 / 自启 / 诊断」全部收进 Python，.bat 只做薄壳。
原因：cmd 的引号与括号转义在中文路径、带空格路径下极易出错，而这些都是
      「用户点一下就应当正确」的动作，不适合让批处理承担判断逻辑。

子命令：
  status               查看当前状态（配置、进程、端口、系统代理）
  start                前台启动（日志打到窗口，Ctrl+C 停止）
  start --bg           后台启动（无窗口，常驻；等价于开机自启的行为）
  stop                 停止并恢复代理（仅在代理确实指向本软件时）
  restart [--bg]       先停止再启动
  autostart on|off     注册/移除开机自启（HKCU Run，无需管理员）
  diag                 运行自检（selfcheck）

退出码：0 成功，1 失败（便于 bat 判断与用户排查）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import winreg
from pathlib import Path

from ecat_cfg import cfg_path          # 配置在本机数据目录，不随程序目录走

HERE = Path(__file__).resolve().parent          # .../dist/client
ROOT = HERE.parent.parent                       # 安装根
CFG = Path(cfg_path())
RUN = ROOT / ".run"
STOP_FLAG = RUN / "stop.flag"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "EdgeCat-tunnel"
WATCHDOG_AUTOSTART_NAME = "EdgeCat-watchdog"
CLEANUP_TASK_NAME = "EdgeCat-Cleanup"

# ---- 控制台统一 UTF-8，避免 Windows 代码页导致中文乱码 ----
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ============================ 基础工具 ============================

def load_cfg() -> dict:
    try:
        with open(CFG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def listen_hostport() -> tuple[str, int]:
    """从 config 解析监听地址。默认 127.0.0.1:18888。"""
    raw = str(load_cfg().get("listen") or "127.0.0.1:18888").strip()
    if ":" in raw:
        h, _, p = raw.rpartition(":")
        try:
            return (h or "127.0.0.1", int(p))
        except ValueError:
            pass
    return "127.0.0.1", 18888


def _win_listening_addrs(port: int) -> set[str] | None:
    """本机处于 LISTEN 状态、且本地端口为 ``port`` 的地址集合（Win32 TCP 表）。

    Windows 上查内核表约 1ms。非 Windows 或 API 不可用时返回 None，
    由调用方回退 socket 探测。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        iphlpapi = ctypes.WinDLL("iphlpapi")
    except Exception:  # noqa: BLE001
        return None

    class _ROW4(ctypes.Structure):
        _fields_ = [("dwState", wintypes.DWORD), ("dwLocalAddr", wintypes.DWORD),
                    ("dwLocalPort", wintypes.DWORD), ("dwRemoteAddr", wintypes.DWORD),
                    ("dwRemotePort", wintypes.DWORD), ("dwOwningPid", wintypes.DWORD)]

    class _ROW6(ctypes.Structure):
        _fields_ = [("ucLocalAddr", ctypes.c_ubyte * 16),
                    ("dwLocalScopeId", wintypes.DWORD),
                    ("dwLocalPort", wintypes.DWORD),
                    ("ucRemoteAddr", ctypes.c_ubyte * 16),
                    ("dwRemoteScopeId", wintypes.DWORD),
                    ("dwRemotePort", wintypes.DWORD),
                    ("dwState", wintypes.DWORD),
                    ("dwOwningPid", wintypes.DWORD)]

    TCP_TABLE_OWNER_PID_LISTENER = 3
    out: set[str] = set()
    got_any = False
    try:
        fn = iphlpapi.GetExtendedTcpTable
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                       wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.DWORD]
        fn.restype = wintypes.DWORD
    except AttributeError:
        return None

    def _query(row_t, af: int) -> bool:
        nonlocal got_any
        size = wintypes.DWORD(0)
        rc = fn(None, ctypes.byref(size), False, af,
                TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc not in (0, 122) or size.value < 4:
            return False
        buf = ctypes.create_string_buffer(size.value)
        rc = fn(buf, ctypes.byref(size), False, af,
                TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc != 0:
            return False
        n = int.from_bytes(buf.raw[:4], "little")
        step = ctypes.sizeof(row_t)
        for i in range(n):
            off = 4 + i * step
            if off + step > len(buf.raw):
                break
            row = row_t.from_buffer_copy(buf.raw, off)
            if socket.ntohs(int(row.dwLocalPort) & 0xFFFF) != port:
                continue
            if af == socket.AF_INET:
                addr = socket.inet_ntoa(int(row.dwLocalAddr).to_bytes(4, "little"))
            else:
                addr = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
            out.add(addr.split("%")[0])
            got_any = True
        return True

    ok4 = _query(_ROW4, socket.AF_INET)
    ok6 = _query(_ROW6, socket.AF_INET6)
    if not (ok4 or ok6):
        return None
    return out


def port_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    """目标端口是否处于监听。

    不能依赖 connect 探测：部分机器的安全软件/防火墙会丢弃回环 RST，
    connect 要等满 timeout（实测 1s）才超时 —— 服务没启动时 collect_status
    白白慢 1 秒，界面每次进总览都先挂一秒「正在读取…」。Windows 上改查
    TCP 表（约 1ms）；其它平台或查询失败再退回 socket 探测。
    """
    addrs = _win_listening_addrs(port)
    if addrs is not None:
        if not addrs:
            return False
        if addrs & {"0.0.0.0", "::"}:
            return True
        h = (host or "127.0.0.1").strip().strip("[]")
        if h in addrs:
            return True
        if h.lower() == "localhost" and addrs & {"127.0.0.1", "::1"}:
            return True
        try:
            info = socket.getaddrinfo(h, port, type=socket.SOCK_STREAM)
            cand = {str(x[4][0]).split("%")[0] for x in info}
        except OSError:
            cand = set()
        return bool(addrs & cand)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def direct_ok(timeout: float = 4.0) -> tuple[bool, float]:
    """直连自证：不经任何代理，TCP 连一个国内站点。

    为什么用这一步而不是"看注册表"：注册表是输入，用户感受的是输出。
    停止动作结束后立刻验一次"现在这台机器能不能出网"，才能把"关完之后到底
    有没有网"从猜测变成事实。DNS 解析也算在里面，所以它能一并发现 DNS 故障。
    """
    t0 = time.time()
    for host in ("www.baidu.com", "cn.bing.com"):
        try:
            with socket.create_connection((host, 443), timeout=timeout):
                return True, time.time() - t0
        except OSError:
            continue
    return False, time.time() - t0


def pythonw_path() -> str:
    """与当前解释器同目录的 pythonw.exe；缺失则退回 pythonw。"""
    cand = Path(sys.executable).with_name("pythonw.exe")
    return str(cand) if cand.is_file() else "pythonw"


def read_system_proxy() -> tuple[int, str, str]:
    """返回 (ProxyEnable, ProxyServer, AutoConfigURL)。读不到时返回 (0,"","")。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            def _get(name):
                try:
                    return winreg.QueryValueEx(k, name)[0]
                except OSError:
                    return None
            en = int(_get("ProxyEnable") or 0)
            srv = str(_get("ProxyServer") or "")
            pac = str(_get("AutoConfigURL") or "")
            return en, srv, pac
    except OSError:
        return 0, "", ""


# ---- 快速进程命令行：纯 Win32，替代 PowerShell CIM（实测 3.2s → 10ms）----
# 背景：Windows 11 24H2 起默认移除 WMIC，旧实现改用 PowerShell CIM 查询。
# 后者每次都要新起解释器、加载 CIM 提供程序，实测一次 2.4–3.2 秒 —— 图形界面
# 每次切到总览都得等这 3 秒，表现就是「黑一下、过一会儿才出来」。
# 这里直接从 PEB 读同用户的 python 命令行：Toolhelp32 枚举进程 +
# NtQueryInformationProcess(ProcessBasicInformation) + ReadProcessMemory。
# 与 CIM 的结果逐个 PID 对比过（含中文路径），完全一致；只有 Win32 API 整体
# 失败时才回退到原来的慢速路径。
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    class _PE(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _US(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT),
                    ("MaximumLength", wintypes.USHORT),
                    ("Buffer", ctypes.POINTER(wintypes.WCHAR))]

    class _PBI(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ]

    _PTR = ctypes.sizeof(ctypes.c_void_p)
    _PEB_PARAM_OFF = 0x20 if _PTR == 8 else 0x10
    _CMD_OFF = 0x70 if _PTR == 8 else 0x40
    _VM_READ = 0x0010
    _QUERY_LIMITED = 0x1000

    def _read_mem(hproc, addr: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not _k32.ReadProcessMemory(hproc, ctypes.c_void_p(addr), buf,
                                      size, ctypes.byref(got)):
            raise OSError("ReadProcessMemory")
        return buf.raw[:got.value]

    def _cmdline_of(pid: int) -> str:
        h = _k32.OpenProcess(_QUERY_LIMITED | _VM_READ, False, pid)
        if not h:
            raise OSError("OpenProcess")
        try:
            pbi = _PBI()
            if _ntdll.NtQueryInformationProcess(
                    h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None) != 0:
                raise OSError("NtQueryInformationProcess")
            peb = ctypes.cast(pbi.PebBaseAddress, ctypes.c_void_p).value
            params = int.from_bytes(_read_mem(h, peb + _PEB_PARAM_OFF, _PTR),
                                    "little")
            us = _US.from_buffer_copy(
                _read_mem(h, params + _CMD_OFF, ctypes.sizeof(_US)))
            if not us.Buffer or not us.Length:
                return ""
            raw = _read_mem(h, ctypes.cast(us.Buffer, ctypes.c_void_p).value,
                            us.Length)
            return raw.decode("utf-16-le", "replace")
        finally:
            _k32.CloseHandle(h)

    def _fast_proc_cmdlines() -> list[tuple[int, str]] | None:
        """返回 None = Win32 整体失败（需回退）；空列表 = 确实没有 python 进程。"""
        try:
            snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)  # SNAPPROCESS
            if snap == -1:
                return None
            try:
                ent = _PE()
                ent.dwSize = ctypes.sizeof(ent)
                out: list[tuple[int, str]] = []
                ok = _k32.Process32FirstW(snap, ctypes.byref(ent))
                while ok:
                    if ent.szExeFile.lower() in ("python.exe", "pythonw.exe"):
                        try:
                            cmd = _cmdline_of(ent.th32ProcessID)
                        except OSError:
                            cmd = ""
                        if cmd:
                            out.append((ent.th32ProcessID, cmd))
                    ok = _k32.Process32NextW(snap, ctypes.byref(ent))
                return out
            finally:
                _k32.CloseHandle(snap)
        except Exception:  # noqa: BLE001
            return None
else:
    def _fast_proc_cmdlines() -> list[tuple[int, str]] | None:
        return None


def _proc_cmdlines_slow() -> list[tuple[int, str]]:
    """回退路径：系统自带的 CIM 查询（老实现，约 3 秒）。"""
def _proc_cmdlines() -> list[tuple[int, str]]:
    fast = _fast_proc_cmdlines()
    return fast if fast is not None else _proc_cmdlines_slow()


def find_our_pids() -> list[tuple[int, str, str]]:
    """找出属于 EdgeCat 的隧道进程，返回 [(pid, 角色, 命令行)]。

    历史上这里只认「当前安装目录」(ROOT/HERE)。但令牌与配置都放在
    用户目录共享，同一台机器上完全可能同时存在多份 EdgeCat（便携版、
    标准版、旧版目录）。真正承接代理的是其中任意一份；只认自己所在
    目录，就会出现「隧道明明在跑、系统代理也接管了，界面却显示
    未运行 + 端口被占用 + 左下角已停止」的状态误报。

    因此改为按「脚本角色名 + 路径含 edgecat」识别，不再绑定某个具体
    安装目录。加 edgecat 字样是为了不把别的软件的 tunnel_client.py
    或临时探测脚本误认进来。
    """
    SCRIPTS = ("launch_silent.py", "proxy_watchdog.py", "tunnel_client.py")
    roles = []
    for pid, cmd in _proc_cmdlines():
        c = cmd.replace("/", "\\").lower()
        if "edgecat" not in c:
            continue
        if not any(s in c for s in SCRIPTS):
            continue
        if "launch_silent.py" in c:
            roles.append((pid, "supervisor", cmd))
        elif "proxy_watchdog.py" in c:
            roles.append((pid, "watchdog", cmd))
        elif "tunnel_client.py" in c:
            roles.append((pid, "client", cmd))
    return roles


def kill_pid(pid: int) -> bool:
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                       capture_output=True, timeout=15)
        return True
    except Exception:
        return False


# ============================ 代理归属判断 ============================

def proxy_points_to_us() -> bool:
    """系统代理是否指向本软件（v1.0.1 起为本地 PAC；兼容旧版 ProxyServer）。

    这个判断是「停止时不误伤其他代理软件」的关键：
    很多用户同时装了 Clash / v2rayN，若不加判断直接关代理，
    会把他们正在用的代理一起关掉，表现为「关掉 EdgeCat 后整个网断了」。
    """
    en, srv, pac = read_system_proxy()
    _h, port = listen_hostport()
    if pac:
        try:
            import apply_proxy
            if apply_proxy.pac_port(pac) == port:
                return True
        except Exception:
            pass
    if not en or not srv:
        return False
    # ProxyServer 可能是 "127.0.0.1:18888" 或 "http=127.0.0.1:18888;https=..."
    return f":{port}" in srv or srv.strip().endswith(str(port))


# ============================ 状态 ============================

def collect_status() -> dict:
    """把状态收敛成一个 dict。

    图形界面与自动化脚本需要机器可读的结果，而人读文本每改一次措辞就会
    破坏调用方的解析，因此这里以 dict 为唯一真源，文本渲染只是视图。
    """
    cfg = load_cfg()
    host, port = listen_hostport()
    listening = port_listening(host, port)

    ver_file = ROOT / "dist" / "VERSION.txt"
    ver = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else "未知"

    up = str(cfg.get("upstream") or "")
    tok = str(cfg.get("token") or "")
    has_cfg = CFG.is_file()

    pids = find_our_pids()
    en, srv, pac = read_system_proxy()
    ours_proxy = proxy_points_to_us()

    # 端口相同不等于就是本目录这份：同一台机器可能装了两份。
    # 只有「代理指向本机 PAC 端口（或旧版 ProxyServer 端口）」才敢断言归属，
    # 否则会误导排查方向。v1.0.1 起我们写的是 AutoConfigURL（本地 PAC），
    # 此时 ProxyEnable=0、ProxyServer 为空，不能再拿 en/srv 作为前提。
    if ours_proxy:
        owner = "self" if pids else "port_only"
    elif (en and srv) or pac:
        owner = "other"
    else:
        owner = "off"

    if listening and pids:
        state = "running"
    elif has_cfg:
        state = "stopped"
    else:
        state = "unconfigured"

    # v1.0.1：访问控制（进程白名单开关 + 名单项数）。只有开关打开且名单非空
    # 才真正拦截，状态用 on / empty / off 三态表达，避免"以为开了其实没生效"。
    _allow_raw = cfg.get("proxy_allow")
    if isinstance(_allow_raw, (list, tuple)):
        _allow_n = len({str(x).strip().lower() for x in _allow_raw if str(x).strip()})
    elif isinstance(_allow_raw, str):
        _allow_n = len({x.strip().lower() for x in re.split(r"[\r\n,;，；]+", _allow_raw)
                        if x.strip()})
    else:
        _allow_n = 0
    allow_on = bool(cfg.get("proxy_allow_on", False))
    acl_state = "on" if (allow_on and _allow_n) else ("empty" if allow_on else "off")

    # v1.0.2：桌面应用接入不能只看 config：变量要等监听就绪后才真正写入，
    # 服务没起来或重启失败时配置是 true 但注册表里没有。这里同时给出实际状态。
    try:
        import env_proxy as _envp
        _env_inspect = _envp.inspect(port)
    except Exception:
        _env_inspect = {"active": False, "backup": False}

    # v1.0.3：落点池明细（平台类型与保活策略）—— 与客户端、界面共用同一份
    # landing_providers 策略，命令行里看到的就是引擎实际会执行的间隔。
    landing_items: list[dict] = []
    try:
        import landing_providers as _lp
        _seen: set[str] = set()
        _raw = cfg.get("landings")
        if isinstance(_raw, list):
            for _item in _raw:
                _ent = _lp.normalize_entry(_item)
                if _ent and _ent["health"] not in _seen:
                    _seen.add(_ent["health"])
                    landing_items.append(_ent)
        _h = str(cfg.get("landing_health") or "").strip()
        if _h and _h not in _seen:
            _seen.add(_h)
            landing_items.append({"health": _h})
        try:
            _pri = int(cfg.get("landing_primary") or 0)
        except (TypeError, ValueError):
            _pri = 0
        if landing_items:
            _pri = max(0, min(_pri, len(landing_items) - 1))
        for _i, _ent in enumerate(landing_items):
            _pf = _lp.profile(_ent.get("kind", ""), _ent["health"], _ent.get("keepalive"))
            _ent["resolved_kind"] = _pf["kind"]
            _ent["provider"] = _pf["name"]
            _ent["keepalive"] = _pf["keepalive"]
            _ent["keepalive_text"] = _lp.keepalive_text(_pf["keepalive"])
            _ent["wake"] = _pf["wake"]
            _ent["primary"] = _i == _pri
    except Exception:
        landing_items = []

    return {
        "version": ver,
        "root": str(ROOT),
        "has_config": has_cfg,
        "upstream": up,
        "token_len": len(tok),
        "landing_health": str(cfg.get("landing_health") or ""),
        "landings": landing_items,
        "host": host,
        "port": port,
        "listening": listening,
        "procs": [{"pid": p, "role": r} for p, r, _c in pids],
        "proxy_enabled": bool(en) or bool(pac),
        "proxy_ours": bool(ours_proxy),
        "proxy_server": srv or pac,
        "pac": pac,
        "proxy_owner": owner,
        "proxy_allow_on": allow_on,
        "proxy_allow_count": _allow_n,
        "strict_egress": bool(cfg.get("strict_egress", False)),
        "access_control": acl_state,
        "env_proxy_on": bool(cfg.get("env_proxy_on", False)),
        "env_proxy_active": bool(_env_inspect.get("active")),
        "env_proxy_backup": bool(_env_inspect.get("backup")),
        "state": state,
        "foreign_listener": bool(listening and not pids),
    }


def cmd_status(as_json: bool = False) -> int:
    st = collect_status()
    if as_json:
        # 单行标记 + JSON：GUI 逐行读 stdout 时能立刻定位结果而不必猜格式
        print("@@STATUS@@" + json.dumps(st, ensure_ascii=False))
        return 0

    host, port = st["host"], st["port"]
    print("=" * 62)
    print("  EdgeCat 状态")
    print("=" * 62)
    print(f"  版本        : {st['version']}")
    print(f"  安装目录    : {st['root']}")
    print(f"  配置文件    : {'已生成' if st['has_config'] else '未生成（需运行安装引导）'}")
    print(f"  上游 Worker : {st['upstream'] or '（未配置）'}")
    print(f"  令牌        : {'已设置（%d 位）' % st['token_len'] if st['token_len'] else '（未配置）'}")
    _lands = st.get("landings") or []
    if _lands:
        print(f"  落点池      : {len(_lands)} 个")
        for _i, _ent in enumerate(_lands):
            star = "★" if _ent.get("primary") else " "
            print(f"                {star} {_i + 1}. {_ent.get('provider', '')} · 保活 "
                  f"{_ent.get('keepalive_text', '')} · {_ent.get('health', '')}")
    else:
        print(f"  落点保活    : {st['landing_health'] or '（未启用）'}")
    print(f"  监听端口    : {host}:{port}  ->  {'正在监听' if st['listening'] else '未监听'}")

    if st["procs"]:
        print("  进程        :")
        for p in st["procs"]:
            print(f"                {p['role']:10s} PID {p['pid']}")
    else:
        print("  进程        : 无")

    print(f"  系统代理    : {'开' if st['proxy_enabled'] else '关'}  {st['proxy_server'] or '-'}")
    if st["pac"]:
        print(f"  PAC 脚本    : {st['pac']}")
    acl_text = {
        "on": f"已启用（进程白名单 {st['proxy_allow_count']} 项）",
        "empty": "已开启但名单为空（暂不限制）",
        "off": "未启用（任何本机程序都能使用本地代理）",
    }[st["access_control"]]
    print(f"  访问控制    : {acl_text}")
    print(f"  严格出口    : {'已开启' if st.get('strict_egress') else '未开启'}")
    if st["env_proxy_on"] and st["env_proxy_active"]:
        _env_text = "已启用（HTTP(S)_PROXY 已写入，重启应用后生效）"
    elif st["env_proxy_on"]:
        _env_text = "配置已开启，但环境变量尚未写入（服务未运行或正在重启）"
    elif st["env_proxy_active"] or st["env_proxy_backup"]:
        _env_text = "已关闭，但系统里仍有指向本端口的残留变量（停止服务时会清理）"
    else:
        _env_text = "未启用"
    print(f"  桌面应用接入: {_env_text}")
    owner_text = {
        "self": "本软件",
        "port_only": "端口相同，但本目录无进程（可能是另一份安装，或已崩溃）",
        "other": "其他程序（未改动）",
        "off": "",
    }[st["proxy_owner"]]
    if owner_text:
        print(f"  代理归属    : {owner_text}")
    if st["foreign_listener"]:
        print(f"  提示        : {host}:{port} 有程序在监听，但不是本目录的进程")

    print("=" * 62)
    if st["state"] == "running":
        print("  结论：运行中。浏览器应可直接访问境外站点。")
    elif st["state"] == "stopped":
        print("  结论：未运行。双击「EdgeCat-后台运行.bat」启动。")
    else:
        print("  结论：尚未安装。双击「EdgeCat-安装引导.bat」开始。")
    return 0


# ============================ 启动 ============================

def _tail_lines(path: Path, count: int = 8) -> list[str]:
    """取文件最后几行；读不到就返回空列表（诊断信息不该自己抛异常）。"""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines[-count:]


def _spawn_detached(args: list[str]) -> int:
    """以脱离会话的方式启动（父进程退出后仍常驻）。

    P0：优先带 CREATE_BREAKAWAY_FROM_JOB，避免被宿主 job 一起回收；
    不允许 breakaway 的旧系统退回普通 detach。
    """
    flags = 0
    flags_list = [0]
    if os.name == "nt":
        base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        flags_list = [base | 0x01000000, base]
        flags = base
    last_exc: Exception | None = None
    for f in flags_list:
        try:
            p = subprocess.Popen(args, cwd=str(ROOT), creationflags=f,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True)
            return p.pid
        except OSError as exc:
            last_exc = exc
    raise last_exc or OSError("spawn failed")


def cmd_start(bg: bool) -> int:
    if not CFG.is_file():
        print("[错误] 尚未生成 config.json。请先运行「EdgeCat-安装引导.bat」。")
        return 1
    cfg = load_cfg()
    if not cfg.get("upstream") or not cfg.get("token"):
        print("[错误] 配置不完整（缺少 upstream 或 token）。请重新运行安装引导。")
        return 1

    host, port = listen_hostport()
    if port_listening(host, port):
        print(f"[提示] {host}:{port} 已在监听，服务可能已在运行。")
        print("       如需重启：EdgeCat-停止.bat 后再启动。")
        return 0

    RUN.mkdir(parents=True, exist_ok=True)
    if STOP_FLAG.exists():
        STOP_FLAG.unlink()
        print("[准备] 已清除上次的停止标志。")

    # P0：尽量注册每分钟清理任务（系统策略不允许时静默忽略，由看门狗兜底）。
    try:
        _register_cleanup_task()
    except Exception:
        pass

    if bg:
        pyw = pythonw_path()
        wd = _spawn_detached([pyw, str(HERE / "proxy_watchdog.py"), "--loop"])
        sup = _spawn_detached([pyw, str(HERE / "launch_silent.py")])
        print(f"[启动] 看门狗 PID {wd}，守护进程 PID {sup}")
        print("[等待] 正在优选边缘 IP 并绑定端口（通常 3–20 秒；"
              "网络差时会久一些，最长等 90 秒）…")
        # 2026-12-13 现场：首启优选边缘跑了 56.2 秒才监听，撞穿原来 45 秒的上限，
        # 于是向导收到非零返回、把它当"启动失败"，随后不等端口就去实测，
        # 拿到"20 站全灭"的假结论。上限放到 90 秒，并每 10 秒报一次进度，
        # 超时后直接把日志尾部贴出来 —— 让人一眼看到真实卡点，而不是去翻文件。
        deadline = time.time() + 90
        next_note = time.time() + 10
        while time.time() < deadline:
            if port_listening(host, port, timeout=1.0):
                print(f"[就绪] {host}:{port} 已监听，系统代理将自动指向本端口。")
                print(f"[日志] {RUN / 'live.log'}")
                return 0
            if time.time() >= next_note:
                left = deadline - time.time()
                print(f"[等待] 端口还没起来，继续等（剩余 {left:.0f}s）…")
                next_note = time.time() + 10
            time.sleep(1)
        print("[警告] 90 秒内端口仍未就绪。最近日志如下：")
        for line in _tail_lines(RUN / "live.log", 8):
            print(f"       {line}")
        print("       完整日志：")
        print(f"       {RUN / 'live.log'}")
        return 1

    # 前台：起看门狗后用当前解释器直接跑客户端，日志打到窗口
    pyw = pythonw_path()
    _spawn_detached([pyw, str(HERE / "proxy_watchdog.py"), "--loop"])
    print("[启动] 前台模式。关闭本窗口或按 Ctrl+C 即停止服务并恢复代理。")
    print("-" * 62)
    r = subprocess.run([sys.executable, "-u", str(HERE / "tunnel_client.py"),
                        "--auto-ip", "--console"], cwd=str(ROOT))
    # 前台退出后收尾（正常路径下客户端自己会撤代理，这里兜底）
    try:
        subprocess.run([sys.executable, "-u", str(HERE / "apply_proxy.py"), "--mode", "off"],
                       capture_output=True, timeout=30)
        subprocess.run([sys.executable, "-u", str(HERE / "env_proxy.py"), "off"],
                       capture_output=True, timeout=30)
    except Exception:
        pass
    return r.returncode


# ============================ 停止 ============================

def cmd_stop() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    STOP_FLAG.write_text("stopped by EdgeCat-停止.bat\n", encoding="utf-8")
    print("[1/4] 已写入停止标志（守护进程不再自动重启客户端）")

    host, port = listen_hostport()

    # 只在本软件确实持有系统代理时才撤销，避免误关其他代理软件
    if proxy_points_to_us():
        print(f"[2/4] 系统代理指向本软件（:{port}），正在关闭…")
        try:
            subprocess.run([sys.executable, "-u", str(HERE / "apply_proxy.py"), "--mode", "off"],
                           capture_output=True, timeout=30)
            print("       已关闭")
        except Exception as exc:
            print(f"       失败（{exc}），请在「设置 → 网络 → 代理」手动关闭")
    else:
        en, srv, pac = read_system_proxy()
        if en and srv:
            print(f"[2/4] 系统代理指向 {srv}，不是本软件，保持不变")
        elif pac:
            print(f"[2/4] 系统代理指向其他 PAC（{pac}），不是本软件，保持不变")
        else:
            print("[2/4] 系统代理未启用，无需处理")

    # 先杀监听端口的进程，再杀 supervisor / watchdog
    killed = []
    r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=20)
    for line in (r.stdout or "").splitlines():
        if f":{port}" not in line or "LISTENING" not in line.upper():
            continue
        m = re.search(r"(\d+)\s*$", line.strip())
        if m:
            pid = int(m.group(1))
            if pid > 0 and kill_pid(pid):
                killed.append(pid)

    for pid, role, _cmd in find_our_pids():
        if kill_pid(pid):
            killed.append(pid)

    if killed:
        print(f"[3/4] 已终止进程：{', '.join(str(x) for x in sorted(set(killed)))}")
    else:
        print("[3/4] 没有发现正在运行的本软件进程")

    try:
        subprocess.run([sys.executable, "-u", str(HERE / "env_proxy.py"), "off"],
                       capture_output=True, timeout=30)
        print("[4/4] 已清理环境变量代理（--env-proxy on 可能写入过）")
    except Exception:
        print("[4/4] 环境变量代理清理跳过")

    # 关后守夜：停止动作本身也可能被打断——用户点了停止之后立刻关机、
    # 或者任务管理器把进程树一起清掉，注册表就可能停在"指向死端口"那一格。
    # 起一个 60 秒就自己退出的短命进程盯着，是唯一能覆盖这种时序的兜底。
    try:
        _spawn_detached([pythonw_path(), str(HERE / "proxy_guard.py"),
                         "--port", str(port)])
        print("[守夜] 已启动 60 秒兜底守护（防止残留代理导致断网）")
    except Exception:
        pass

    time.sleep(1)
    if port_listening(host, port):
        print(f"\n[警告] {host}:{port} 仍在监听，可能被其他程序占用。")
        return 1

    ok, ms = direct_ok()
    if ok:
        print(f"\n完成。EdgeCat 已停止，系统代理已还原，直连正常（{ms * 1000:.0f} ms）。")
    else:
        print("\n完成。EdgeCat 已停止，但直连探测未通过。")
        print("       如浏览器仍打不开网页，执行：EdgeCat.exe --netfix 或 ecat_control.py netfix")
    return 0


# ============================ 自启 ============================

def _register_cleanup_task(pyw: str | None = None) -> bool:
    """注册当前用户每分钟运行的 cleanup 计划任务（失败不抛异常）。

    P0 最后一道兜底：即使看门狗与 supervisor 一起被结束，计划任务也会在
    下一分钟发现「端口不可用 + 代理还指着本软件」并按快照还原直连。
    任务只运行 proxy_cleanup.py（只撤代理由，不拉起任何进程），不需要管理员。
    """
    cleanup = HERE / "proxy_cleanup.py"
    if not cleanup.is_file():
        return False
    pyw = pyw or pythonw_path()
    tr = f'"{pyw}" "{cleanup}"'
    try:
        r = subprocess.run(
            ["schtasks", "/Create", "/TN", CLEANUP_TASK_NAME, "/TR", tr,
             "/SC", "MINUTE", "/MO", "1", "/ST", "00:00",
             "/RL", "LIMITED", "/F"],
            capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def _remove_cleanup_task() -> None:
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", CLEANUP_TASK_NAME, "/F"],
                       capture_output=True, timeout=20)
    except Exception:
        pass


def cmd_autostart(mode: str) -> int:
    if mode not in ("on", "off"):
        print("用法：autostart on|off")
        return 1

    if mode == "off":
        removed = []
        for name in (AUTOSTART_NAME, WATCHDOG_AUTOSTART_NAME):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, name)
                removed.append(name)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(f"移除 {name} 失败：{exc}")
                return 1
        _remove_cleanup_task()
        if removed:
            print("已移除开机自启：" + "、".join(removed))
        else:
            print("没有找到 EdgeCat 自启项，无需移除。")
        print("已移除计划任务：" + CLEANUP_TASK_NAME)
        return 0

    entry = HERE / "launch_silent.py"
    watchdog = HERE / "proxy_watchdog.py"
    if not entry.is_file():
        print(f"[错误] 缺少 {entry}")
        return 1
    if not watchdog.is_file():
        print(f"[错误] 缺少 {watchdog}")
        return 1
    pyw = pythonw_path()
    entries = {
        AUTOSTART_NAME: f'"{pyw}" "{entry}"',
        WATCHDOG_AUTOSTART_NAME: f'"{pyw}" "{watchdog}" --loop',
    }
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            for name, command in entries.items():
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, command)
        print("已注册开机自启：")
        for name, command in entries.items():
            print(f"  {name} = {command}")
        task_ok = _register_cleanup_task(pyw)
        print(f"  计划任务 {CLEANUP_TASK_NAME}（每分钟清理残留代理）："
              + ("已注册" if task_ok else "未注册（系统策略不允许，已由看门狗兜底）"))
        print("  下次登录 Windows 时自动在后台启动（无窗口）。")
        return 0
    except OSError as exc:
        print(f"注册失败：{exc}")
        return 1


# ============================ 网络修复 ============================

def cmd_netfix() -> int:
    """一键把系统网络恢复干净。

    使用场景：关掉软件之后浏览器打不开网页、或者机器上还有别的代理软件被
    顶掉过。做法是"还原快照 → 清环境变量 → 强刷 WinINET → 直连自证"，
    每一步都打印结果，不猜。
    """
    print("=" * 62)
    print("  EdgeCat 网络修复")
    print("=" * 62)
    print("[1/4] 还原系统代理为接管前的原始配置…")
    try:
        r = subprocess.run([sys.executable, "-u", str(HERE / "apply_proxy.py"), "--restore"],
                           capture_output=True, timeout=30, text=True,
                           encoding="utf-8", errors="replace")
        for line in (r.stdout or "").strip().splitlines():
            print("       " + line)
    except Exception as exc:
        print(f"       失败：{exc}")

    print("[2/4] 清理进程级代理变量…")
    try:
        r = subprocess.run([sys.executable, "-u", str(HERE / "env_proxy.py"), "off"],
                           capture_output=True, timeout=30, text=True,
                           encoding="utf-8", errors="replace")
        for line in (r.stdout or "").strip().splitlines():
            print("       " + line)
    except Exception as exc:
        print(f"       失败：{exc}")

    print("[3/4] 当前代理状态…")
    try:
        r = subprocess.run([sys.executable, "-u", str(HERE / "apply_proxy.py"), "--show"],
                           capture_output=True, timeout=30, text=True,
                           encoding="utf-8", errors="replace")
        for line in (r.stdout or "").strip().splitlines():
            print("       " + line)
    except Exception as exc:
        print(f"       失败：{exc}")

    print("[4/4] 直连自证…")
    ok, ms = direct_ok()
    if ok:
        print(f"       通过：{ms * 1000:.0f} ms")
        print("\n网络已恢复。如果浏览器仍显示旧状态，关掉浏览器再打开即可。")
        return 0
    print(f"       未通过（{ms * 1000:.0f} ms）")
    print("\n[提示] 系统层直连也不通，问题不在本软件：检查网卡/路由器/DNS，")
    print("       或在「设置 → 网络和 Internet → 代理」确认全部为自动/关闭。")
    return 1


# ============================ 诊断 ============================

def cmd_diag() -> int:
    sc = HERE / "selfcheck.py"
    if not sc.is_file():
        print("[错误] 缺少 selfcheck.py")
        return 1
    return subprocess.run([sys.executable, "-u", str(sc)], cwd=str(ROOT)).returncode


# ============================ 入口 ============================

def _force_utf8_stdio() -> None:
    """stdout 接管道时 Python 默认用系统 locale 编码（简体 Windows 为 cp936），
    而调用方按 UTF-8 解码，不统一就会出现乱码。中文日志尤其明显，故显式统一。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main() -> int:
    _force_utf8_stdio()
    ap = argparse.ArgumentParser(prog="ecat_control", description="EdgeCat 控制中枢")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="查看状态")
    p_status.add_argument("--json", action="store_true", help="输出机器可读 JSON（供图形界面调用）")
    p_start = sub.add_parser("start", help="启动")
    p_start.add_argument("--bg", action="store_true", help="后台运行")
    sub.add_parser("stop", help="停止")
    p_rs = sub.add_parser("restart", help="重启")
    p_rs.add_argument("--bg", action="store_true")
    p_as = sub.add_parser("autostart", help="开机自启 on/off")
    p_as.add_argument("mode", choices=["on", "off"])
    sub.add_parser("diag", help="自检")
    sub.add_parser("netfix", help="网络修复：还原代理配置并自证直连")

    a = ap.parse_args()

    if a.cmd == "status":
        return cmd_status(a.json)
    if a.cmd == "start":
        return cmd_start(a.bg)
    if a.cmd == "stop":
        return cmd_stop()
    if a.cmd == "restart":
        cmd_stop()
        time.sleep(1)
        return cmd_start(a.bg)
    if a.cmd == "autostart":
        return cmd_autostart(a.mode)
    if a.cmd == "diag":
        return cmd_diag()
    if a.cmd == "netfix":
        return cmd_netfix()
    return 1


if __name__ == "__main__":
    sys.exit(main())
