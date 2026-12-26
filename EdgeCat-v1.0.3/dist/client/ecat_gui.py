#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""EdgeCat 图形界面。

三条不变的原则
--------------
1. **界面只做界面**。所有实际动作（部署、启停、自检）都通过子进程调用
   ``ecat_setup_api.py`` / ``ecat_control.py``，界面进程不 import 隧道代码。
2. **线程只产出事件**。工作线程一律把结果丢进队列，主线程轮询消费。
3. **耗时操作必须可感知**。部署类操作可能跑 3–10 分钟，必须实时显示进度行。

视觉层单独放在 ``ecat_ui.py``（圆角、悬停动画、开关、导航滑块），本文件只
负责「哪块内容放哪」，这样改配色或改版式互不牵连。

启动方式
--------
便携版：双击 ``EdgeCat.exe``
标准版：``python dist\\client\\ecat_gui.py``
调试：``python dist\\client\\ecat_gui.py --page settings``（直接打开某一页）
"""

from __future__ import annotations

import collections
import json
import math
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlsplit

import app_icons
import app_launcher
import ecat_traffic
import env_proxy
import landing_providers
import site_icons
import ecat_ui as U
from ecat_cfg import apply_seed, cfg_path, ensure_local, harden, user_dir
from ecat_ui import (T, Button, Card, CatSprite, Field, Glyph, LogView, NavRail,
                     Pill, ScrollFrame, Segmented, StatTile, Switch, autowrap,
                     mono, page_header, ui)

APP_NAME = "EdgeCat"
# 构建序号：软件版本号取自 dist/VERSION.txt，BUILD 只用于区分内部迭代。
# 起因：v4 与 v5 的窗口标题一模一样，两版同时在跑时根本分不出哪个是哪个，
# 用户报"打开 -5 没变化"其实是点到了旧窗口。发布正式版时置空即可。
# v6：用户明确要求界面上一律只展示 v1.0.0，构建号不再出现在标题/侧栏/关于页，
# 所以这里置空 —— 保留变量是为了需要区分内部迭代时还能一行改回来。
BUILD = ""
# 本版版本代号：界面上的版本号后面只展示代号（不再写「便携版 / 标准版」）。
VERSION_CODENAME = "圣诞夜"
CN_LINK = "https://dash.cloudflare.com/profile/api-tokens"
RENDER_LINK = "https://dashboard.render.com/u/settings#api-keys"
GITHUB_LINK = "https://github.com/settings/tokens"

# 落点策略三选一（设置页「落点设置」与安装向导共用一套文案）
LEG_MODES = [
    ("landing", "全走自建落点"),
    ("proxyip", "全走公用 PROXYIP"),
    ("auto", "自动分配"),
]
# 每段说明必须是**一行**（v11）：设置页用 autowrap 跟随卡片宽度，默认窗口下
# 约能放 65 个汉字；下面三句都压在 55 字以内，切换策略时卡片高度不跳。
# 仍避免在短英文词后紧跟空格（Tk 的折行逻辑会把它单独甩成一行）。
LEG_DESC = {
    "landing": "托管在 Cloudflare 上的站点全部走自建落点：出口最干净、最稳定，"
               "代价是额度消耗较快。",
    "proxyip": "托管在 Cloudflare 上的站点全部走公用反代：免落点，AI目标自动挑"
               "美国节点，免费服务偶尔不稳定。",
    "auto": "AI站点固定走自建落点（多落点用「首选」），其余按实测时延择优；"
            "落点不可用时自动切回公用反代。",
}


def _norm_landing(raw: str) -> str:
    """把用户填的落点地址统一成 `wss://host/tunnel2`。

    能容忍 https://、wss://、漏协议、结尾多一个 / 这几种手误。

    2026-12-13 修：这里原来把 `/tunnel2` **反向归一成** `/tunnel`，而落点从 v1.13
    起只认加密路径 `/tunnel2`。也就是说，用户填对（/tunnel2）反而被打包成错的，
    再照界面显示的地址去填 Worker 环境变量，落点必然握手失败 —— 这就是
    「装完 ChatGPT / Claude 打不开」的一条直接成因。
    """
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://", "wss://", s, flags=re.I)
    s = re.sub(r"^ws://", "wss://", s, flags=re.I)
    if not s.lower().startswith("wss://"):
        s = "wss://" + s
    host = s[len("wss://"):].split("/")[0]
    rest = s[len("wss://") + len(host):].rstrip("/")
    if rest in ("", "/tunnel", "/tunnel2"):
        return f"wss://{host}/tunnel2"
    return s


# 实时曲线配色：下行用主强调色，上行用靛蓝（冷色系里区分度最高的一对），
# 延迟橘、连接青 —— 三个视图各自有身份，切换时不会以为是同一条线换了名字。
UP_COLOR = "#5856d6"
LAT_COLOR = "#ff9500"
CONN_COLOR = "#30b0c7"


def fmt_rate(v: float) -> str:
    """字节速率：<1K 用 B/s，之后 1 位小数换档，避免轴上出现 0.0 MB/s。"""
    v = max(0.0, float(v))
    if v < 1024:
        return f"{v:.0f} B/s"
    if v < 1024 ** 2:
        return f"{v / 1024:.0f} KB/s"
    if v < 1024 ** 3:
        return f"{v / 1024 ** 2:.1f} MB/s"
    return f"{v / 1024 ** 3:.2f} GB/s"


def fmt_ms(v: float) -> str:
    v = max(0.0, float(v))
    return f"{v:.0f} ms" if v < 1000 else f"{v / 1000:.2f} s"


def fmt_int(v: float) -> str:
    return f"{int(round(float(v)))}"

# Windows 下从 GUI 进程起子进程会闪黑窗，必须显式禁用
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 后端在终端里给「✔ / ✘」上色用的是 ANSI 转义序列，Tk 文本框不认识，
# 会把它显示成方块加 "[92m" 之类的残渣，故在写入界面前先剥掉。
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s: str) -> str:
    return _ANSI.sub("", s)


# ============================ 路径定位 ============================

class Paths:
    """定位安装根、解释器与脚本。"""

    def __init__(self) -> None:
        if getattr(sys, "frozen", False):
            self.root = Path(sys.executable).resolve().parent
        else:
            self.root = Path(__file__).resolve().parent.parent.parent

        self.client = self.root / "dist" / "client"
        self.control = self.client / "ecat_control.py"
        self.api = self.client / "ecat_setup_api.py"
        self.setup = self.client / "ecat_setup.py"
        self.ver_file = self.root / "dist" / "VERSION.txt"

        self.user_dir = user_dir()
        try:
            apply_seed(self.client)
        except OSError:
            pass
        try:
            ensure_local(self.client)
        except OSError:
            pass
        self.cfg = Path(cfg_path(legacy_dir=self.client))
        self.run = self.root / ".run"
        self.log = self.run / "live.log"
        self.routing = self.root / "路由表"
        self.docs = self.root / "docs"

        icon_base = self.client
        if getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", "")
            if meipass and (Path(meipass) / "edgecat.ico").is_file():
                icon_base = Path(meipass)
        self.icon_ico = icon_base / "edgecat.ico"
        self.icon_png = icon_base / "edgecat_32.png"
        self.icon_big = icon_base / "edgecat_256.png"
        self.icon_base = icon_base

        rt = self.root / "runtime" / "python.exe"
        self.portable = rt.is_file()
        self.python = str(rt) if self.portable else sys.executable

        self.version = "?"
        try:
            self.version = self.ver_file.read_text(encoding="utf-8").strip()
        except OSError:
            pass


P = Paths()


def read_log_tail(limit: int = 260_000) -> str:
    """只读 live.log 的尾部，不把整文件读进内存。

    为什么：这个文件只追加（见 launch_silent.log），跑几天的机器上能有几十 MB。
    过去每次刷新都 read_bytes() 全读、2 秒一次 —— 日志越长总览越卡，最后
    表现出来就是"实时信息不刷新了"。260 KB ≈ 尾部几千行，覆盖"最近 24 个
    站点"和诊断页最后 200 行都绰绰有余。
    """
    try:
        with open(P.log, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            raw = f.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace")
    # 从中间截断时第一行多半是半行，丢掉（只有真的截了才丢）
    if size > limit and "\n" in text:
        text = text.split("\n", 1)[1]
    return text


def read_cfg_safe() -> dict:
    """读 config.json；任何失败都退化成空 dict（界面不能因为配置坏了打不开）。"""
    try:
        data = json.loads(P.cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    # 文件被手工改成数组/null 时 json.loads 不报错，但后面 cfg.get 会炸；
    # 不是对象一律当空配置（后续写入会重新生成完整结构，不影响原文件备份）。
    return data if isinstance(data, dict) else {}


def write_cfg_dict(cfg: dict) -> bool:
    """把整份配置原子写回（先写临时文件再 replace，写完收紧文件权限）。"""
    try:
        P.cfg.parent.mkdir(parents=True, exist_ok=True)
        tmp = P.cfg.with_name(P.cfg.name + ".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, P.cfg)
        harden(P.cfg)
        return True
    except (OSError, TypeError, ValueError):
        return False


def write_cfg_keys(updates: dict) -> bool:
    """一次写入多个键（同一份配置、一次替换），其余原样保留。"""
    cfg = read_cfg_safe()
    cfg.update(updates)
    return write_cfg_dict(cfg)


def write_cfg_key(key: str, value) -> bool:
    """只改一个键，其余原样保留。"""
    return write_cfg_keys({key: value})


def _split_allow_text(text: str) -> list[str]:
    """进程白名单输入框 -> 去重后的列表（逗号/分号/换行分隔，保留顺序）。"""
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\r\n,;，；]+", text or ""):
        s = part.strip().strip('"').strip("'")
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out

NAV_ITEMS = [
    ("dash", "总览", "home"),
    ("wizard", "安装向导", "wand"),
    ("settings", "设置", "sliders"),
    ("acl", "访问控制", "shield"),
    ("diag", "诊断维护", "pulse"),
    ("docs", "文档", "doc"),
    ("about", "关于", "info"),
]


# ============================ 崩溃取证 ============================

# 最近发生过的界面动作。崩在 C 层时 Python 栈常常只剩一帧，
# 这串面包屑是判断"崩之前用户/程序在干什么"的唯一线索。
_CRUMBS: "collections.deque[tuple[str, str]]" = collections.deque(maxlen=40)


def _crumb(what: str) -> None:
    try:
        _CRUMBS.append((time.strftime("%H:%M:%S"), what))
    except Exception:  # noqa: BLE001
        pass


def _install_crash_handler() -> None:
    """把 Tk 在 C 层的崩溃变成一份可读的现场记录。

    实测崩溃形态固定：0xC0000005，故障模块 tk86t.dll，偏移 0xEB6A。
    查 tk86t 导出表可知 0xEB6A 落在 **TkWinGetDrawableDC+0x1A** —— 即绘制时
    拿到了一个已经释放的 drawable。这类崩溃发生在 Tcl/C 里，Python 的
    try/except 拦不住，进程直接消失，`--noconsole` 下更是什么都不留。

    这里挂一个 vectored 异常处理器：崩的瞬间把异常地址、映射到的模块、
    **本线程的 Python 栈**、原生栈里认得出的返回地址、以及操作面包屑写进
    logs\\gui-crash.log。只记录，不改变行为（返回 CONTINUE_SEARCH）。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
    except Exception:  # noqa: BLE001
        return

    class MODULEINFO(ctypes.Structure):
        _fields_ = [("lpBaseOfDll", ctypes.c_void_p),
                    ("SizeOfImage", wintypes.DWORD),
                    ("EntryPoint", ctypes.c_void_p)]

    def module_map() -> list[tuple[int, int, str]]:
        out: list[tuple[int, int, str]] = []
        try:
            # 必须显式声明原型：GetCurrentProcess 返回的是伪句柄 -1，
            # 不声明 restype 时 ctypes 会按 32 位 int 零扩展成 0xFFFFFFFF，
            # 那不是进程句柄，EnumProcessModules 直接失败（实测返回空表）。
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.EnumProcessModules.argtypes = [wintypes.HANDLE,
                                                 ctypes.POINTER(wintypes.HMODULE),
                                                 wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD)]
            psapi.EnumProcessModules.restype = wintypes.BOOL
            psapi.GetModuleInformation.argtypes = [wintypes.HANDLE, wintypes.HMODULE,
                                                   ctypes.POINTER(MODULEINFO),
                                                   wintypes.DWORD]
            psapi.GetModuleInformation.restype = wintypes.BOOL
            k32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR,
                                               wintypes.DWORD]
            h = k32.GetCurrentProcess()
            arr = (wintypes.HMODULE * 1024)()
            need = wintypes.DWORD(0)
            if not psapi.EnumProcessModules(h, arr, ctypes.sizeof(arr),
                                            ctypes.byref(need)):
                return out
            n = min(need.value // ctypes.sizeof(wintypes.HMODULE), 1024)
            buf = ctypes.create_unicode_buffer(512)
            for i in range(n):
                hm = arr[i]
                if not hm:
                    continue
                info = MODULEINFO()
                if not psapi.GetModuleInformation(h, hm, ctypes.byref(info),
                                                  ctypes.sizeof(info)):
                    continue
                base, size = int(info.lpBaseOfDll or 0), int(info.SizeOfImage or 0)
                if base and size and k32.GetModuleFileNameW(hm, buf, 512):
                    out.append((base, size, os.path.basename(buf.value)))
        except Exception:  # noqa: BLE001
            pass
        return out

    def where(addr: int, mods: list[tuple[int, int, str]]) -> str:
        for base, size, name in mods:
            if base <= addr < base + size:
                return f"{name}+0x{addr - base:X}"
        return f"0x{addr:X}"

    def append(text: str) -> None:
        path = Path(P.log).parent / "gui-crash.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > 512 * 1024:
            path.write_text("", encoding="utf-8")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)

    seen: set = set()

    @ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
    def handler(info):
        try:
            er_ptr, ctx_ptr = struct.unpack("<QQ", ctypes.string_at(info, 16))
            code, = struct.unpack_from("<I", ctypes.string_at(er_ptr, 4), 0)
            if code not in (0xC0000005, 0xC00000FD, 0xC0000409, 0xC0000374):
                return 0
            addr, = struct.unpack_from("<Q", ctypes.string_at(er_ptr, 0x18), 0x10)
            if (code, addr) in seen:
                return 0
            seen.add((code, addr))

            ctx = ctypes.string_at(ctx_ptr, 0x100)
            rsp, = struct.unpack_from("<Q", ctx, 0x98)
            rip, = struct.unpack_from("<Q", ctx, 0xF8)
            mods = module_map()

            frames = sys._current_frames().get(threading.get_ident())
            if frames is not None:
                # 处理器自己在栈上，把末尾这几帧剔掉，免得真正的崩溃点被压到最后
                items = [f for f in traceback.extract_stack(frames)
                         if f.name not in ("handler",)]
                py_stack = "".join(traceback.format_list(items))
            else:
                py_stack = "(取不到)"

            native: list[str] = []
            if 0x10000 < rsp < 0x7FFFFFFF0000:
                # 用 ReadProcessMemory 而不是 ctypes.string_at：前者读不了会返回
                # False，后者直接再踩一次访问违例 —— 取证器自己崩掉，真正的
                # 崩溃点就被自己的栈顶掉了。
                k32.ReadProcessMemory.argtypes = [
                    wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
                k32.ReadProcessMemory.restype = wintypes.BOOL
                hproc = k32.GetCurrentProcess()
                cell = ctypes.c_uint64(0)
                got = ctypes.c_size_t(0)
                for off in range(0x8, 0x800, 8):
                    if not k32.ReadProcessMemory(hproc, ctypes.c_void_p(rsp + off),
                                                 ctypes.byref(cell), 8,
                                                 ctypes.byref(got)):
                        break
                    v = int(cell.value)
                    if not v:
                        continue
                    for base, size, name in mods:
                        if base <= v < base + size:
                            native.append(f"  +{off:04X}  {name}+0x{v - base:X}")
                            break
                    if len(native) >= 60:
                        break

            lines = ["", "=" * 72,
                     f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 崩溃 "
                     f"code=0x{code:08X} addr={where(addr, mods)}",
                     f"  Rip={where(rip, mods)}  Rsp=0x{rsp:X}",
                     "  --- 最近操作 ---"]
            lines += [f"  {t}  {w}" for t, w in list(_CRUMBS)]
            lines += ["  --- Python 栈（崩溃线程）---", py_stack.rstrip(),
                      "  --- 原生栈扫描 ---"]
            lines += native or ["  （无可识别地址）"]

            # 崩溃路径不会经过任何正常退出流程，系统代理会停在"指向 127.0.0.1"
            # 那一格；隧道子进程随后被回收，用户看到的就是"程序崩了，网也断了"。
            # 这里无条件还原：隧道哪怕还活着也无妨（走直连更安全），重启软件
            # 会重新接管。
            try:
                import apply_proxy
                if apply_proxy._ours(apply_proxy.PORT):
                    apply_proxy.restore_snapshot(apply_proxy.PORT, force=True)
                    lines.append("  --- 已还原系统代理（崩溃兜底）---")
            except Exception:  # noqa: BLE001
                pass

            append("\n".join(lines) + "\n")
        except Exception:  # noqa: BLE001
            pass
        return 0

    try:
        k32.AddVectoredExceptionHandler(1, handler)
        globals()["_VEH_HANDLER"] = handler      # 别让 Python 把回调回收了
    except Exception:  # noqa: BLE001
        pass


# ============================ 主窗口 ============================

def _enable_dpi_awareness() -> None:
    """声明 per-monitor v2 DPI 感知。

    不声明的话，150% 缩放时 Windows 把窗口当位图放大 1.5 倍再贴屏，文字被重采样
    发灰、圆角被拉成台阶 —— 这是"看着毛糙"的唯一原因，压图、换字体都救不回来。
    必须在 tk.Tk() 之前调用：Tk 在初始化时读一次 DPI，之后不再变。
    """
    if os.name != "nt":
        return
    import ctypes
    try:
        # -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2（Win10 1703+）
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)      # Win8.1+
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()       # Win7 兜底
        except (AttributeError, OSError):
            pass


if os.name == "nt":          # Win32：还原快照覆盖窗（见 _RestoreCover）
    import ctypes
    from ctypes import wintypes

    _LRES = ctypes.c_ssize_t
    _WNDPROC_T = ctypes.WINFUNCTYPE(_LRES, wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM)

    class _SRect(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                    ("r", ctypes.c_long), ("b", ctypes.c_long)]

    class _SPaint(ctypes.Structure):
        _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL),
                    ("rcPaint", _SRect), ("fRestore", wintypes.BOOL),
                    ("fIncUpdate", wintypes.BOOL),
                    ("rgbReserved", ctypes.c_ubyte * 32)]

    class _SMsg(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                    ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                    ("time", wintypes.DWORD), ("pt", wintypes.POINT)]

    class _SWndClass(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT),
                    ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE),
                    ("hBrush", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HANDLE)]


class _RestoreCover:
    """从任务栏最小化→还原时盖一层最小化前的窗口快照，消灭「先黑一下再出内容」。

    为什么会有黑帧：Tk 顶层窗还原时，Windows 先把窗口背景（黑）显出来，Tk 再对
    300 多个子控件逐个重新 map/重绘（实测主线程被占 ~145ms、<Map> 117 次），
    这段空窗就是用户看到的黑闪。分层窗口、WS_EX_COMPOSITED、拦 WM_WINDOWPOSCHANGED、
    改类背景刷都试过，只能减轻不能消除。

    做法（贴图窗在独立线程里跑，主线程只在最小化瞬间抓一次图）：
      1. 主窗口 WndProc 里遇到 WM_WINDOWPOSCHANGING(0x46) 且 IsIconic 时——此时
         窗口还在原位、画面完整——用屏幕 BitBlt 把整窗抓成 HBITMAP（~40ms，
         只在前台时抓）。
      2. 覆盖窗（owned popup：TOOLWINDOW|TRANSPARENT|LAYERED|NOACTIVATE，点击穿透、
         不抢焦点）在主窗最小化期间（owned 窗随主窗隐藏）把快照选进自己的内存 DC
         并画好，再翻成不透明待命，用户看不见。
      3. 还原瞬间覆盖窗随主窗一起被系统显示出来，屏幕上立刻就是快照；之后一直保持
         不透明，直到主线程确认主窗已经画完（App._cover_wait_paint → release()）才隐去，
         最多兜底 _MAX_HOLD 秒。快照与真实界面同像素，撤下时肉眼无感。
         不能按固定时长撤：实测 Tk 整窗重绘要 0.35–0.5s，260ms 定时撤下正好露出
         还在半黑的窗口——这就是之前「还原还是闪一下」的根因。
    抓不到图（非前台、异形最小化方式没触发 0x46）时什么都不盖，行为与以前一致。
    """

    _CLASS = "EdgeCatRestoreCover"
    _MAX_HOLD = 1.8                                # 兜底最长停留（秒）；正常由 release() 提前撤下
    _PW_RENDERFULLCONTENT = 2                      # PrintWindow 标志：DWM 整窗内容（Win8.1+）
    _WS_EX = 0x08000000 | 0x00000020 | 0x00080000 | 0x00000080
    _WS_POPUP = 0x80000000
    _LWA_ALPHA = 0x00000002
    _SRCCOPY_BLT = 0x00CC0020 | 0x40000000         # SRCCOPY | CAPTUREBLT
    _SWP = 0x0010   # NOACTIVATE：贴图窗用 HWND_TOPMOST 置顶，保证压在还原后的主窗之上

    def __init__(self) -> None:
        self._main = 0
        self._sdc = 0
        self._cur_bmp = 0
        self._cur_size = (0, 0)
        self._orig_proc = 0
        self._hooked = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._hev = 0                               # Win32 事件句柄：抓图/退出即时唤醒
        self._keep: list[object] = []               # 回调对象防 GC
        # 主线程 → 贴图线程 的交接：HBITMAP 句柄 + 屏幕矩形；_seq 是代数
        self._handoff: tuple[int, int, int, int, int] | None = None
        self._seq = 0
        self._shown_seq = 0
        self._showing = False                       # 贴图线程写、主线程轮询读：是否正不透明盖着
        self._release = threading.Event()           # 主线程 → 贴图线程：主窗已画完，可以撤
        self._u32 = None
        self._g32 = None
        self._k32 = None

    def _proto(self) -> None:
        """显式声明原型：HWND/HBITMAP 都是 64 位指针，不声明会被截成 32 位。"""
        u32, g32, k32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32
        u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetAncestor.restype = wintypes.HWND
        u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetWindowLongPtrW.restype = ctypes.c_void_p
        u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int,
                                          ctypes.c_void_p]
        u32.SetWindowLongPtrW.restype = ctypes.c_void_p
        u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                        wintypes.UINT, wintypes.WPARAM,
                                        wintypes.LPARAM]
        u32.CallWindowProcW.restype = _LRES
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]
        u32.DefWindowProcW.restype = _LRES
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        u32.PrintWindow.restype = wintypes.BOOL
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wintypes.UINT]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR,
                                        wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, wintypes.HWND,
                                        wintypes.HMENU, wintypes.HINSTANCE,
                                        ctypes.c_void_p]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.RegisterClassExW.argtypes = [ctypes.c_void_p]
        u32.RegisterClassExW.restype = wintypes.ATOM
        u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD,
                                                   ctypes.c_ubyte, wintypes.DWORD]
        u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        u32.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                     wintypes.UINT, wintypes.UINT, wintypes.UINT]
        u32.PeekMessageW.restype = wintypes.BOOL
        u32.TranslateMessage.argtypes = [ctypes.c_void_p]
        u32.TranslateMessage.restype = wintypes.BOOL
        u32.DispatchMessageW.argtypes = [ctypes.c_void_p]
        u32.DispatchMessageW.restype = _LRES
        u32.BeginPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u32.BeginPaint.restype = wintypes.HDC
        u32.EndPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u32.EndPaint.restype = wintypes.BOOL
        u32.GetDC.argtypes = [wintypes.HWND]
        u32.GetDC.restype = wintypes.HDC
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p,
                                       wintypes.BOOL]
        u32.InvalidateRect.restype = wintypes.BOOL
        u32.UpdateWindow.argtypes = [wintypes.HWND]
        u32.UpdateWindow.restype = wintypes.BOOL
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g32.CreateCompatibleDC.restype = wintypes.HDC
        g32.DeleteDC.argtypes = [wintypes.HDC]
        g32.DeleteDC.restype = wintypes.BOOL
        g32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int,
                                               ctypes.c_int]
        g32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g32.SelectObject.restype = wintypes.HGDIOBJ
        g32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.HDC,
                               ctypes.c_int, ctypes.c_int, wintypes.DWORD]
        g32.BitBlt.restype = wintypes.BOOL
        g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g32.DeleteObject.restype = wintypes.BOOL
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL,
                                     wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.SetEvent.argtypes = [wintypes.HANDLE]
        k32.SetEvent.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        # 阻塞等待「本线程窗口消息」或「抓图事件」：空闲时零轮询、有消息即刻响应。
        u32.MsgWaitForMultipleObjects.argtypes = [
            wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL,
            wintypes.DWORD, wintypes.DWORD]
        u32.MsgWaitForMultipleObjects.restype = wintypes.DWORD
        self._u32, self._g32, self._k32 = u32, g32, k32

    def active(self) -> bool:
        """贴图窗当前是否正以不透明快照盖着主窗（主线程 _drain 轮询用）。"""
        return bool(self._showing)

    def release(self) -> None:
        """主线程确认主窗已画完：通知贴图线程下一拍（≤16ms）把快照隐去。"""
        self._release.set()

    def attach(self, winfo_id: int) -> None:
        """主线程调用：子类化顶层窗口的 WndProc，并启动贴图窗线程。"""
        if os.name != "nt":
            return
        try:
            self._proto()
            u32 = self._u32
            h = int(u32.GetAncestor(winfo_id, 2) or 0)      # GA_ROOT
            if not h:
                return
            self._main = h
            self._orig_proc = int(u32.GetWindowLongPtrW(h, -4) or 0)   # GWLP_WNDPROC
            if not self._orig_proc:
                return
            cb = _WNDPROC_T(self._hook_proc)
            self._keep.append(cb)
            self._hev = int(self._k32.CreateEventW(None, False, False, None) or 0)
            u32.SetWindowLongPtrW(h, -4, ctypes.cast(cb, ctypes.c_void_p).value)
            self._hooked = True
            self._thread = threading.Thread(target=self._run,
                                            name="ecat-restore-cover", daemon=True)
            self._thread.start()
        except Exception:  # noqa: BLE001  观感优化失败不能影响主流程
            self._hooked = False

    def close(self) -> None:
        """主线程在销毁主窗前调用：摘回 WndProc，通知贴图窗线程收尾。"""
        self._stop.set()
        if self._hev and self._k32:
            try:
                self._k32.SetEvent(self._hev)
            except Exception:  # noqa: BLE001
                pass
        if os.name == "nt" and self._hooked and self._main and self._u32:
            try:
                self._u32.SetWindowLongPtrW(
                    self._main, -4, ctypes.c_void_p(self._orig_proc))
            except Exception:  # noqa: BLE001
                pass
            self._hooked = False
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=0.6)
        self._thread = None
        if self._hev and self._k32:
            try:
                self._k32.CloseHandle(self._hev)
            except Exception:  # noqa: BLE001
                pass
        self._hev = 0

    # ---------- 主线程：最小化瞬间抓图 ----------

    def _hook_proc(self, h, msg, wp, lp):
        if msg == 0x0046 and not self._stop.is_set():      # WM_WINDOWPOSCHANGING
            try:
                if self._u32.IsIconic(h):
                    self._capture()
            except Exception:  # noqa: BLE001
                pass
        return self._u32.CallWindowProcW(self._orig_proc, h, msg, wp, lp)

    def _capture(self) -> None:
        u32, g32 = self._u32, self._g32
        r = _SRect()
        u32.GetWindowRect(self._main, ctypes.byref(r))
        x, y, w, h = r.l, r.t, r.r - r.l, r.b - r.t
        if w < 400 or h < 300:
            return
        sdc = u32.GetDC(None)
        if not sdc:
            return
        mdc = g32.CreateCompatibleDC(sdc)
        hbmp = g32.CreateCompatibleBitmap(sdc, w, h)
        ok = False
        if mdc and hbmp:
            old = g32.SelectObject(mdc, hbmp)
            # 前台：屏幕 BitBlt 拿到与肉眼一致的像素；
            # 非前台/被遮挡（Win+D、点任务栏时焦点已转走）：屏幕抓到的会是别的
            # 程序，改用 PrintWindow 让窗口自绘整窗内容（含子控件）。
            if int(u32.GetForegroundWindow() or 0) == self._main:
                ok = bool(g32.BitBlt(mdc, 0, 0, w, h, sdc, x, y, self._SRCCOPY_BLT))
            if not ok:
                ok = bool(u32.PrintWindow(self._main, mdc, self._PW_RENDERFULLCONTENT))
            if not ok:
                ok = bool(u32.PrintWindow(self._main, mdc, 0))
            g32.SelectObject(mdc, old)
        if mdc:
            g32.DeleteDC(mdc)
        u32.ReleaseDC(None, sdc)
        if not ok:
            if hbmp:
                g32.DeleteObject(hbmp)
            return
        # 交接给贴图窗线程；上一张没来得及取走的旧图在这里释放
        stale = self._handoff
        if stale:
            g32.DeleteObject(stale[0])
        self._handoff = (int(hbmp), x, y, w, h)
        self._seq += 1
        if self._hev:
            try:
                self._k32.SetEvent(self._hev)
            except Exception:  # noqa: BLE001
                pass

    # ---------- 贴图窗线程 ----------

    def _run(self) -> None:
        u32, g32 = self._u32, self._g32
        ch = 0
        sdc = 0
        cur_bmp = 0
        try:
            hinst = self._k32.GetModuleHandleW(None)
            wc = _SWndClass()
            wc.cbSize = ctypes.sizeof(_SWndClass)
            wc.style = 0x0008                              # CS_DBLCLKS
            cbp = _WNDPROC_T(self._cover_proc)
            self._keep.append(cbp)
            wc.lpfnWndProc = ctypes.cast(cbp, ctypes.c_void_p).value
            wc.hInstance = hinst
            wc.lpszClassName = self._CLASS
            u32.RegisterClassExW(ctypes.byref(wc))
            ch = int(u32.CreateWindowExW(self._WS_EX, self._CLASS, "snap",
                                         self._WS_POPUP, 0, 0, 10, 10,
                                         self._main, None, hinst, None) or 0)
            if not ch:
                return
            sc = u32.GetDC(None)
            sdc = int(g32.CreateCompatibleDC(sc) or 0)
            u32.ReleaseDC(None, sc)
            self._sdc = sdc
            u32.SetLayeredWindowAttributes(ch, 0, 0, self._LWA_ALPHA)  # 常驻全透明
            # 必须显式 Show 一次（全透明 + 点击穿透，看不见也点不到）：owned 窗
            # 只有本身处于「已显示」状态，主窗最小化时才会被系统一并隐藏、
            # 还原时才会被系统一并带出来——只创建不 Show 的话它永远不出现。
            u32.ShowWindow(ch, 4)                          # SW_SHOWNOACTIVATE
            msg = _SMsg()
            hev = int(self._hev or 0)
            hev_arr = (wintypes.HANDLE * 1)(hev) if hev else None
            prev_iconic = bool(u32.IsIconic(self._main))
            until = 0.0
            showing = armed = False
            painted_seq = 0
            while not self._stop.is_set() and u32.IsWindow(self._main):
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    u32.TranslateMessage(ctypes.byref(msg))
                    u32.DispatchMessageW(ctypes.byref(msg))
                iconic = bool(u32.IsIconic(self._main))
                now = time.perf_counter()
                seq = self._seq
                # 1) 主窗已最小化（owned 窗随主窗隐藏）：换上刚抓的快照、画好、
                #    翻成不透明待命——此刻用户看不见，还原时系统直接把它带出来
                if seq != painted_seq and self._handoff is not None:
                    hbmp, x, y, w, h = self._handoff
                    self._handoff = None
                    old = g32.SelectObject(sdc, hbmp)
                    if cur_bmp:
                        g32.DeleteObject(cur_bmp)
                    cur_bmp = int(hbmp)
                    self._cur_bmp = cur_bmp
                    self._cur_size = (w, h)
                    painted_seq = seq
                    # 置顶（HWND_TOPMOST）：主窗还原/激活时系统会把它提到 owned 窗之上
                    # （实测还原瞬间主窗压过快照，露出半黑画面），topmost 才能稳住层次
                    u32.SetWindowPos(ch, wintypes.HWND(-1), x, y, w, h, self._SWP)
                    u32.InvalidateRect(ch, None, True)
                    u32.UpdateWindow(ch)
                    u32.SetLayeredWindowAttributes(ch, 0, 255, self._LWA_ALPHA)
                    armed = True
                # 2) 还原瞬间：owned 窗随主窗一齐显现；若还没预装就当场翻不透明
                if (not iconic and prev_iconic and self._seq
                        and self._seq != self._shown_seq):
                    if not armed:
                        u32.SetWindowPos(ch, wintypes.HWND(-1), 0, 0, 0, 0,
                                         self._SWP | 0x0001 | 0x0002)
                        u32.SetLayeredWindowAttributes(ch, 0, 255, self._LWA_ALPHA)
                    self._release.clear()          # 新一轮还原：清掉上一轮遗留的「可撤」信号
                    showing = True
                    self._showing = True
                    until = now + self._MAX_HOLD   # 兜底超时；正常由主线程 release() 提前撤
                    self._shown_seq = self._seq
                    armed = False
                # 3) 主窗画完（release()）或兜底超时 → 隐去快照
                if showing and (self._release.is_set() or now >= until):
                    u32.SetLayeredWindowAttributes(ch, 0, 0, self._LWA_ALPHA)
                    showing = False
                    self._showing = False
                    armed = False
                if iconic and showing:
                    u32.SetLayeredWindowAttributes(ch, 0, 0, self._LWA_ALPHA)
                    showing = False
                    self._showing = False
                    armed = False
                prev_iconic = iconic
                # 忙时（最小化中 / 快照待命或正盖着）12ms 轮询一次；空闲时阻塞在
                # MsgWaitForMultipleObjects：要么本线程的贴图窗收到消息（主窗最大化
                # /还原时系统会同步发消息给 owned 窗，过去固定 16ms 轮询每次都要
                # 干等，实测缩放时主线程被拖慢 25–60ms），要么主线程抓图后 SetEvent，
                # 要么 250ms 兜底自检 —— 无消息期间零 CPU、不抢 GIL。
                if iconic or showing or armed or self._handoff is not None:
                    time.sleep(0.012)
                elif hev_arr is not None:
                    u32.MsgWaitForMultipleObjects(
                        1, ctypes.cast(hev_arr, ctypes.c_void_p), False,
                        250, 0x04FF)                    # QS_ALLINPUT
                    u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1)
                else:
                    time.sleep(0.016)
        except Exception:  # noqa: BLE001  贴图窗只影响观感，出错静默退出
            pass
        finally:
            try:
                if sdc:
                    if cur_bmp:
                        g32.SelectObject(sdc, None)
                        g32.DeleteObject(cur_bmp)
                    g32.DeleteDC(sdc)
                self._sdc = 0
                self._cur_bmp = 0
                self._cur_size = (0, 0)
                self._showing = False
                if ch and u32.IsWindow(ch):
                    u32.DestroyWindow(ch)
                stale = self._handoff
                if stale:
                    self._handoff = None
                    g32.DeleteObject(stale[0])
            except Exception:  # noqa: BLE001
                pass

    def _cover_proc(self, h, msg, wp, lp):
        u32, g32 = self._u32, self._g32
        if msg == 0x000F:                                   # WM_PAINT
            try:
                ps = _SPaint()
                hdc = u32.BeginPaint(h, ctypes.byref(ps))
                w, hh = self._cur_size
                if self._cur_bmp and self._sdc and w and hh:
                    g32.BitBlt(hdc, 0, 0, w, hh, self._sdc, 0, 0, 0x00CC0020)
                u32.EndPaint(h, ctypes.byref(ps))
            except Exception:  # noqa: BLE001
                pass
            return 0
        if msg == 0x0014:                                   # WM_ERASEBKGND
            return 1                                        # 自己整张画满，不刷底
        return u32.DefWindowProcW(h, msg, wp, lp)


class App(tk.Tk):
    def __init__(self) -> None:
        _enable_dpi_awareness()
        super().__init__()
        # 字体由 Tk 自己按 dpi/72 放大；几何常量走 U.sp()，两边同一个倍数
        U.init_scale(self.winfo_fpixels("1i") / 96.0)
        tail = (f" · b{BUILD}" if BUILD else "")
        self.title(f"{APP_NAME} {P.version} · {VERSION_CODENAME}" + tail)
        self.configure(bg=T.BG)
        # 先隐藏窗口再搭界面：Tk 在 Toplevel 创建时就会映射一个空窗口，
        # 接着 300 多个控件逐个 map/repaint，用户看到的就是「黑（空）一闪，
        # 内容才慢慢冒出来」。搭完统一 update_idletasks() 再显示，整窗一次成画。
        self.withdraw()
        self.geometry(f"{U.sp(1180)}x{U.sp(780)}")
        self.minsize(U.sp(1020), U.sp(700))

        self.q: queue.Queue = queue.Queue()
        self.busy = 0
        self.pages: dict[str, tk.Frame] = {}
        self.current = ""
        # 关闭窗口的语义必须和用户的认知一致：点了 × 就是"关掉软件"，
        # 也就是"隧道停下、系统代理还原、浏览器立刻能上网"。
        # 想让它留着后台加速的人，到设置页把开关打开即可（默认关）。
        self.keep_on_close = bool(read_cfg_safe().get("close_keeps_running"))
        self._closing = False
        self._cover: _RestoreCover | None = None   # 最小化→还原快照覆盖窗
        self._cover_busy = False                   # 正在等主窗画完、准备撤下快照
        self._cover_t0 = 0.0                       # 本轮等待开始时刻
        self._cover_quiet = 0                      # 连续「Tk 没事干」的拍数
        # 主窗已关掉 DWM 过渡动画（见 _disable_dwm_transitions），还原瞬间就
        # 出现在原位；快照只盖到主窗画完（_cover_wait_paint 的安静检测）为止。
        # 最短停留从 0.55s 收紧到 0.16s：之前动画关掉后还硬留半秒多，用户看到
        # 的是还原后画面「冻住半秒才响应」。
        self._COVER_MIN_HOLD = 0.16                # 最短停留（秒）：至少盖住一轮重绘
        self._COVER_MAX_WAIT = 1.2                 # 等待 Tk 画完的上限（秒），到点必撤

        self._apply_icon()
        U.style_ttk(self)
        self._center()
        self._build()
        # 首屏显形前同步取一次运行状态（collect_status 是纯读，约 30ms）：
        # 否则窗口会先露出「正在读取…」，几十毫秒后才跳成真实状态与卡片高度。
        dash = self.pages.get("dash")
        if dash is not None and hasattr(dash, "prefetch_status"):
            dash.prefetch_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.show("dash")               # 先把首屏的内容摆好，再显示窗口
        self.after_idle(self._reveal)   # 一帧成画，随后淡入，杜绝黑屏闪
        # 其余页面改为**首次打开时**按需搭建（show 里懒挂载）：以前启动后
        # 约 0.8s 起逐个预构建六页，每页都是 200–300ms 的同步排版，不仅启动
        # 后一两秒内界面持续顿挫，还会让这些隐藏页面留在同一网格里 —— 之后
        # 最大化 / 还原时它们跟着一起重排重绘，实测窗口缩放卡顿因此从 ~70ms
        # 涨到 ~180ms。改为按需构建后启动只剩首屏，缩放也只重排真正看过的页。
        self.after(16, self._drain)
        self._start_hang_watchdog()
        self.after(30000, self._watch_resources)

    def _reveal(self) -> None:
        """首帧画完再一次显形：先在透明状态下把整窗画好，再一次性变不透明。

        不黑闪、也不用淡入：淡入的每一步改 alpha 都会让 Windows 重绘整张
        分层窗口，四步就是四遍整窗绘制（实测 0.6s 时还只画出半屏）。
        现在透明态下 update() 把首帧一次画全，alpha 一步到 1.0，
        窗口出现时就是完整界面。
        """
        try:
            dash = self.pages.get("dash")
            try:
                self.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            # 透明态先把「实时信息」同步填好（只改标签内容，无需几何），随后首次
            # update_idletasks 就把表格连同其余卡片一次画全 —— 以前先画占位句、
            # 解析完再整块重画一遍（实测多花 ~200ms 才显形）。
            if dash is not None and hasattr(dash, "settle_status"):
                try:
                    dash.settle_status()
                except Exception:  # noqa: BLE001
                    pass
            self.deiconify()
            self.lift()
            # 透明态下先把首帧画完再显形。只刷 idle（update_idletasks）：
            # update() 会顺带处理定时器与输入；启动阶段 worker 线程的结果一旦
            # 被 _drain 处理就会拉起动画/重排，在 update() 的泵里形成活锁。
            self.update_idletasks()
            # 窗口还完全透明（alpha=0）时把首屏高度算准：初始曲线/列表已按
            # 默认窗口取了下限值，通常无需再改；只有实际视口不同（非默认 DPI /
            # 窗口被系统限制）才需要补画一次。
            if dash is not None and hasattr(dash, "settle_initial"):
                if dash.settle_initial(refresh_status=False):
                    self.update_idletasks()
            self.attributes("-alpha", 1.0)
            self._drop_layered_style()
            self._install_restore_cover()
        except tk.TclError:
            pass

    def _install_restore_cover(self) -> None:
        """挂上「最小化→还原」防黑快照（_RestoreCover）。

        首帧已经画完、窗口已显形才挂：挂 WndProc + 起贴图窗线程不能挤占
        启动首帧的时间。任何失败都只是退回系统默认的重绘路径。
        """
        try:
            cov = _RestoreCover()
            cov.attach(self.winfo_id())
            self._cover = cov
            self._disable_dwm_transitions(getattr(cov, "_main", 0))
        except Exception:  # noqa: BLE001
            self._cover = None

    def _disable_dwm_transitions(self, hwnd: int) -> None:
        """关掉本窗的 DWM 最小化/还原过渡动画（DWMWA_TRANSITIONS_FORCEDISABLED=3）。

        开着动画时，系统会拿「主窗此刻的实时画面」从任务栏位置滑/缩放回原位，
        而且这层动画画面压在快照覆盖窗之上——还原最初 0.2–0.3s 里 Tk 还没画完，
        动画里就是一片黑条。关掉后窗口直接出现在原位，覆盖窗（已是不透明快照）
        和主窗同一帧到位；主窗画完由 _cover_wait_paint 撤下快照，全程无黑帧。
        """
        if os.name != "nt" or not hwnd:
            return
        try:
            import ctypes
            from ctypes import wintypes

            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                                  ctypes.c_void_p, wintypes.DWORD]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            val = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(hwnd, 3, ctypes.byref(val), ctypes.sizeof(val))
        except Exception:  # noqa: BLE001
            pass

    def _cover_wait_paint(self) -> None:
        """主窗已还原：反复泵 Tk 事件直到它「安静」下来，再撤下快照。

        实测 Tk 在窗口还原后要补一轮重绘（WmWaitMapProc 空闲回调 → 近千个
        <Map>/<Expose> → 各 Canvas 的 idle 重绘），整轮 0.2–0.5s 才画完，而且
        这些工作有的是 idle、有的是后面的定时器再续上的——所以 after_idle /
        update_idletasks 当「画完了」的屏障都会被它反超，单次 update() 也会在
        下一批重绘到来之前就返回。
        这里每 16ms 调一次 update() 泵事件，并用「这次 update 花了多久」判断
        Tk 还在不在干活：连续 3 拍（约 50ms）几乎没有活干才认为画完 → release()。
        覆盖窗此刻正不透明地挡着，中间帧不可见；兜底由贴图线程 _MAX_HOLD 负责。
        """
        cov = self._cover
        if cov is None or not cov.active():
            self._cover_busy = False
            return
        t0 = time.perf_counter()
        try:
            self.update()
        except tk.TclError:
            self._cover_busy = False
            return
        busy_ms = (time.perf_counter() - t0) * 1000.0
        if busy_ms >= 1.5:
            self._cover_quiet = 0                      # 这一拍 Tk 还在画/还在排队列
        else:
            self._cover_quiet += 1
        elapsed = t0 - self._cover_t0
        # Tk 安静下来还不够：Windows 的「还原动画」（窗口从任务栏那格滑/缩放回原位，
        # 约 0.2–0.5s）期间主窗画面并不在最终位置，撤早了露出的就是桌面和半截窗口。
        # 所以再过一道最短停留；最长等待兜底防卡死。
        if (self._cover_quiet >= 3 and elapsed >= self._COVER_MIN_HOLD) or elapsed >= self._COVER_MAX_WAIT:
            self._cover_busy = False
            try:
                cov.release()
            except Exception:  # noqa: BLE001
                pass
            return
        self.after(16, self._cover_wait_paint)

    def destroy(self) -> None:
        """销毁主窗前先收掉贴图窗线程、把 WndProc 摘回原样。"""
        cov = getattr(self, "_cover", None)
        if cov is not None:
            self._cover = None
            try:
                cov.close()
            except Exception:  # noqa: BLE001
                pass
        super().destroy()

    def _drop_layered_style(self) -> None:
        """摘掉 wm attributes -alpha 留下的 WS_EX_LAYERED。

        Tk 在 Windows 上设 `-alpha` 会给顶层窗口加 WS_EX_LAYERED，设回 1.0
        也不会摘。分层窗口从最小化还原时 DWM 不缓存它的位图，先给一帧黑、
        等程序重画——用户看到的就是「从任务栏还原先黑一下再出内容」。
        首帧已完整画好，这里把分层样式去掉（SetWindowLongPtr + SetWindowPos
        SWP_FRAMECHANGED 生效），之后最小化/还原就是普通窗口，DWM 直接缓存
        整窗画面；启动阶段透明画首帧的好处全部保留。
        """
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetAncestor(self.winfo_id(), 2)   # GA_ROOT
            if not hwnd:
                return
            GWL_EXSTYLE, WS_EX_LAYERED = -20, 0x00080000
            user32.GetWindowLongPtrW.restype = ctypes.c_void_p
            user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
            ex = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) or 0)
            if not (ex & WS_EX_LAYERED):
                return
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int,
                                                 ctypes.c_void_p]
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE,
                                     ctypes.c_void_p(ex & ~WS_EX_LAYERED))
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                            ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int,
                                            wintypes.UINT]
            user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
        except Exception:  # noqa: BLE001  去样式失败只影响观感，不能挡住启动
            pass

    # ---------- 关闭窗口 ----------

    def _on_close_window(self) -> None:
        """关窗口 = 退出软件；除非用户显式要求"保留后台加速"。

        为什么要真正停服务而不是只 destroy：只 destroy 的话，隧道进程和
        "系统代理指向 18888" 都会留在原地。用户以为关掉了，别人（或下一次
        安装）看到的是一台"代理开着、软件没了"的机器 —— 这正是历次"关掉
        之后网络坏了"的源头。停止动作走 ecat_control stop，它会按快照还原
        系统代理并做直连自证。
        """
        if self._closing:
            return
        self._closing = True

        if self.keep_on_close:
            self.destroy()
            return

        # 先给界面一个明确说法，再异步停；15 秒兜底强制退出，
        # 绝不能让"停止服务卡住"变成"窗口关不掉"。
        try:
            self.set_status("正在退出并恢复网络…", T.ACCENT)
            self.configure(cursor="watch")
        except tk.TclError:
            pass

        def _finish(_rc: int = -1) -> None:
            try:
                self.destroy()
            except tk.TclError:
                pass

        try:
            self.control(["stop"], on_done=_finish)
        except Exception:
            _finish()
        self.after(15000, _finish)

    # ---------- 出错与卡死取证 ----------

    def report_callback_exception(self, exc, val, tb) -> None:
        """打包成窗口程序后 Tk 的默认异常输出会落到 devnull：回调里只要抛一次，
        用户看到的就是"点了没反应、像卡住"，而我们手里一点线索都没有。
        一律补一份到 logs\\gui-error.log（超过 512KB 先清空）。"""
        try:
            body = "".join(traceback.format_exception(exc, val, tb))
            path = Path(P.log).parent / "gui-error.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file() and path.stat().st_size > 512 * 1024:
                path.write_text("", encoding="utf-8")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                         f"page={self.current}\n{body}")
        except Exception:  # noqa: BLE001  记日志失败不能反过来影响主流程
            pass

    def _start_hang_watchdog(self) -> None:
        """"切页偶尔卡死"这种问题没法靠复现：一旦卡住，用户只能强杀进程，
        现场跟着进程一起消失。这里从外部线程给窗口发 WM_NULL 做活性探测
        （SendMessageTimeout + SMTO_ABORTIFHUNG，400ms 不应答即算无响应），
        连续 4 次就落一份主线程 Python 栈到日志里：
        栈停在 mainloop = 卡在 Tcl/C 层（重绘、几何管理），
        停在某个回调里 = 就是那段代码。

        不用 IsHungAppWindow：那个标记要系统自己等满 5 秒才挂上，
        短一点的假死根本抓不到（实测 4s 按住仍报"正常"）。
        """
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            send = user32.SendMessageTimeoutW
            send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                             wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                             ctypes.POINTER(ctypes.c_size_t)]
            send.restype = ctypes.c_ssize_t
            hwnd = int(self.winfo_id())
        except Exception:  # noqa: BLE001
            return
        smto = 0x0002 | 0x0001      # ABORTIFHUNG | BLOCK
        res = ctypes.c_size_t(0)

        def alive() -> bool:
            try:
                return bool(send(hwnd, 0, 0, 0, smto, 400, ctypes.byref(res)))
            except Exception:  # noqa: BLE001
                return True

        def loop() -> None:
            misses = 0
            while not self._closing:
                time.sleep(0.5)
                if alive():
                    misses = 0
                    continue
                misses += 1
                if misses < 4:      # ≈2s 连续不应答
                    continue
                misses = 0
                try:
                    frames = sys._current_frames()
                    stack = "".join(traceback.format_stack(
                        frames.get(threading.main_thread().ident)))
                    path = Path(P.log).parent / "gui-hang.log"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path.is_file() and path.stat().st_size > 512 * 1024:
                        path.write_text("", encoding="utf-8")
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                                 f"page={self.current} 窗口无响应 ≥2s\n{stack}")
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(10)      # 同一段卡死只留一份，别把日志写爆

        threading.Thread(target=loop, daemon=True).start()

    # ---------- 图标 ----------

    def _apply_icon(self) -> None:
        """覆盖 Tk 自带的羽毛图标，并按系统实际像素尺寸装载。

        Tk 通常只交一张图给系统再缩放，150% 缩放下标题栏/任务栏会发虚；
        ico 里本来就有 16/24/32/48/64/128/256 七档，取正好那一档最锐。
        """
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "EdgeCat.TunnelClient")
            except (OSError, AttributeError, ImportError):
                pass

        if P.icon_ico.is_file():
            try:
                self.iconbitmap(default=str(P.icon_ico))
            except tk.TclError:
                pass

        # 键是 (slot, cx, cy)，值是 HICON。用 dict 而不是 list 有两个原因：
        # ① 同一尺寸只装一次，重复 Map 不再造新句柄；② 有界——最多
        # 「2 个槽位 × 几种 DPI 尺寸」，不会随运行时长增长。
        self._hicons: dict[tuple, int] = {}

        big = P.icon_big if P.icon_big.is_file() else P.icon_png
        if big.is_file():
            try:
                self._icon_img = tk.PhotoImage(file=str(big))
                self.iconphoto(True, self._icon_img)
            except tk.TclError:
                pass

        # iconphoto 必须排在 _win_icon 之前：它会把 256px 的 PNG 交给 Windows
        # 去缩成任务栏/标题栏需要的尺寸，全程无插值优化、边缘发虚；WM_SETICON
        # 后装才能把精确尺寸的 HICON 盖上去，Windows 就一个像素都不用缩放。
        self._win_icon()
        # <Map> 绑定在 root 上会**收到所有后代控件的 Map 事件**（Tk 事件沿
        # bindtags 冒泡），而 _build() 期间有三百多个子控件逐个映射 —— 旧写法
        # 每启动一次就 LoadImage 出 600 多个永不释放的 HICON，把 USER/GDI
        # 对象往 10000 上限推，几十分钟后 Tk 绘图拿到失效句柄即 0xC0000005。
        # 只处理 root 自身那一次。
        self.bind("<Map>", lambda e: (e.widget is self)
                  and self.after(60, self._win_icon), add="+")

    def _win_icon(self) -> None:
        if os.name != "nt" or not P.icon_ico.is_file():
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetAncestor(self.winfo_id(), 2)   # GA_ROOT
            if not hwnd:
                return
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            SM_CXICON, SM_CYICON, SM_CXSMICON, SM_CYSMICON = 11, 12, 49, 50
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                          wintypes.UINT, ctypes.c_int,
                                          ctypes.c_int, wintypes.UINT]
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                            wintypes.WPARAM, wintypes.LPARAM]
            # 两条路都要走，缺一条图标就会糊：
            #
            # ① WM_SETICON 装窗口图标。wParam：0 = ICON_SMALL（标题栏、托盘），
            #    1 = ICON_BIG（任务栏、Alt+Tab）。**顺序反了图标就糊**：曾经写成
            #    enumerate((64, 32))，等于把 64 塞给标题栏、32 塞给任务栏，两头都
            #    拿不到匹配的图层，全靠 Windows 硬缩放。
            #
            # ② SetClassLongPtr 装**类图标**。光有 WM_SETICON 不够：Tk 的
            #    iconphoto()/iconbitmap() 会在窗口映射时重设图标，把 WM_SETICON
            #    装好的句柄冲掉 —— 实测程序跑起来后 WM_GETICON 两个槽位都读回 0，
            #    图标一直在靠类图标撑着。类图标 Tk 不会覆盖，是真正稳的那一条。
            #
            # 尺寸怎么取：**不能照抄 SM_CXICON**。那是 48，可任务栏按钮里的图标
            # 实测是 36x36（150% 缩放），照 48 装等于让 Windows 把 48 硬缩到 36，
            # 猫头轮廓带一圈灰边。所以按 DPI 推算任务栏实际要的那一档，ICO 里
            # 16/24/32/36/40/48/64 都有，要多少给多少，Windows 一个像素都不用动。
            GCLP_HICONSM, GCLP_HICON = -34, -14
            user32.SetClassLongPtrW.restype = ctypes.c_void_p
            user32.SetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int,
                                                ctypes.c_void_p]
            dpi = user32.GetDpiForSystem() or 96
            small = user32.GetSystemMetrics(SM_CXSMICON) or 24
            # 任务栏图标 ≈ 24 逻辑像素（100% 下 24，150% 下 36，125% 下 30）。
            # 30 这一档 ICO 里没有，往上取 32 也比从 48 缩下来锐利。
            bar = round(24 * dpi / 96)
            bar = min((16, 24, 32, 36, 40, 48, 64),
                      key=lambda v: (abs(v - bar), v))
            for slot, cx, gcl in ((0, small, GCLP_HICONSM),
                                  (1, bar, GCLP_HICON)):
                cy = cx
                key = (slot, cx, cy)
                # **句柄只建一次，但每次调用都要重新应用。** 这是最容易踩的
                # 地方：早先写成「已装过就 continue」，结果 Tk 在窗口映射时会用
                # iconbitmap/iconphoto 的图重设类图标（实测把 BIG 顶回 48），
                # 而我们因为"已经装过"再也不会补回去 —— 表现就是改了代码图标
                # 一点没变。LoadImageW 每次都新建 HICON 且无人释放，所以句柄
                # 必须缓存；但 WM_SETICON / SetClassLongPtr 是幂等的，重放无害。
                h = self._hicons.get(key)
                if h is None:
                    h = user32.LoadImageW(None, str(P.icon_ico), IMAGE_ICON,
                                          cx, cy, LR_LOADFROMFILE)
                    if not h:
                        continue
                    self._hicons[key] = h
                user32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON,
                                    wintypes.WPARAM(slot), wintypes.LPARAM(h))
                user32.SetClassLongPtrW(wintypes.HWND(hwnd), gcl,
                                        ctypes.c_void_p(h))
        except Exception:  # noqa: BLE001  图标失败绝不能影响启动
            pass

    # ---------- 布局 ----------

    def _center(self) -> None:
        # 尺寸是写死的 1180×780，不需要先 update_idletasks() 去问 winfo_width；
        # 那一次强制布局在启动时要 100ms 以上，纯属浪费。
        w, h = U.sp(1180), U.sp(780)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        x = (sw - w) // 2
        y = max(0, (sh - h) // 2 - 24)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _build(self) -> None:
        shell = tk.Frame(self, bg=T.BG)
        shell.pack(fill="both", expand=True)

        try:
            # 侧栏 logo 按 DPI 选层。固定用 32px 那张的话，150% 下它只有物理
            # 32px，而旁边的文字、胶囊都放大到 1.5 倍 —— logo 明显小一号还发糊。
            # 选「不小于需求的最接近一层」，永远缩小显示，边缘最干净。
            # （不能放在 Paths 里算：那时 init_scale 还没跑，S 还是 1.0。）
            need = round(U.sp(32))
            side = P.icon_png
            for px in (32, 48, 64):
                cand = P.icon_base / f"edgecat_{px}.png"
                if cand.is_file():
                    side = cand
                    if px >= need:
                        break
            self._logo = tk.PhotoImage(file=str(side))
        except tk.TclError:
            self._logo = None

        self.nav = NavRail(
            shell, NAV_ITEMS, self.show, logo=self._logo, title=APP_NAME,
            sub=f"v{P.version} · {VERSION_CODENAME}"
                + (f" · b{BUILD}" if BUILD else ""))
        self.nav.pack(side="left", fill="y")

        self.main = tk.Frame(shell, bg=T.BG)
        self.main.pack(side="left", fill="both", expand=True)

        # 懒构建：首屏只搭总览，其余六页在 idle 时一帧一页补齐。
        # 原来启动一次要同步搭 7 页、300+ 控件，是启动最慢的一段主线程工作；
        # 拆开后首屏只需总览那一页，切到还没搭好的页时即时搭（几乎不会发生）。
        self._page_factories: dict[str, type] = {
            "wizard": WizardPage, "settings": SettingsPage, "acl": AclPage,
            "diag": DiagPage, "docs": DocsPage, "about": AboutPage,
        }
        self._mount("dash", DashboardPage, keep=True)

        # 页面实例全部常驻（保留控件与尺寸），但**只有当前页留在网格里**：
        # 切页时旧页 grid_remove()、新页 grid()，不销毁也不重建。
        # 为什么不留成「全部常驻同一格 + tkraise」：隐藏页虽然被盖住，仍是
        # mapped 的网格从属，顶层窗口最大化/还原时 Tk 会给每一页都发 Configure
        # 并整页重排 —— 7 页叠加时实测一次缩放主线程 150–200ms，连同桌面的
        # 窗口拖动/还原一起顿。只留当前页后缩放只排 1 页（实测 ~50–80ms）。
        # 仍保留 tkraise 作为保险（同格多页时后 raise 的在最上层）。
        # 稳定性：grid_remove 只是移出几何管理、不销毁控件；已做 800+ 次高频
        # 切页夹缩放压力测试无崩溃。
        self.main.grid_rowconfigure(0, weight=1)
        self.main.grid_columnconfigure(0, weight=1)

        self.nav.set_status("读取状态…", T.TEXT_3)

    def _mount(self, key: str, cls: type, keep: bool = False) -> tk.Frame:
        page = cls(self.main, self)
        self.pages[key] = page
        page.grid(row=0, column=0, sticky="nsew", padx=16, pady=(30, 24))
        if not keep:
            page.grid_remove()
        return page

    def _ensure_all_pages(self) -> None:
        """自检等需要一次性拿到全部页面的场合，强制补齐。"""
        while self._page_factories:
            key = next(iter(self._page_factories))
            self._mount(key, self._page_factories.pop(key))

    def show(self, key: str) -> None:
        if self.current == key and key in self.pages:
            return
        _crumb(f"switch -> {key}")
        was_mapped = self.winfo_ismapped()
        # 离开访问控制页时立刻撤掉卡片标题的定位高亮（不必等 20 秒到期）。
        prev = self.pages.get(self.current) if self.current else None
        if prev is not None and self.current != key and hasattr(prev, "on_hide"):
            try:
                prev.on_hide()
            except Exception:  # noqa: BLE001  收尾动作失败不能挡住切页
                pass
        self.current = key
        page = self.pages.get(key)
        if page is None:
            factory = self._page_factories.pop(key, None)
            if factory is None:
                return
            page = self._mount(key, factory, keep=True)
        else:
            # 只把当前页放回网格：同一格里的其它页全部移出（保留控件和已算好
            # 的尺寸），缩放/最大化时不再让隐藏页跟着重排。
            page.grid()
        for other in self.pages.values():
            if other is not page:
                other.grid_remove()
        page.tkraise()
        # 切页时滑块瞬时到位：220ms 的滑动动画会和页面的 expose 重绘挤在同一
        # 帧里，两者叠加正是"顿一顿"的观感。导航位置照常更新，只是不补间。
        self.nav.select(key, animate_=False)
        if hasattr(page, "on_show"):
            page.on_show()
        # 关键：切换时在 show() 返回前把这一帧真正画完（含 expose 重绘），
        # 否则 Tk 先擦掉旧页、等下一轮事件循环才画新页 —— 中间那帧就是
        # 「黑/空一闪」。
        # 只刷 idle，绝不用 self.update()：update() 会把待处理的输入事件、
        # 定时器（运行中时导航呼吸点 50ms、进度条 33ms 都在跑）和全部窗口消息
        # 一起泵一遍；泵里再进来的点击可能重入 show()，而持续到期的定时器
        # 又会让泵迟迟退不出来 —— 这就是「切页/缩放时界面卡死变未响应」的
        # 另一条入口。update_idletasks 只跑 idle（重绘 + 几何），不处理输入与定时器。
        if was_mapped:
            self.update_idletasks()

    def set_status(self, text: str, color: str, live: bool = False) -> None:
        self.nav.set_status(text, color)
        if live:
            self.nav.start_pulse(color)
        else:
            self.nav.stop_pulse()

    # ---------- 异步任务 ----------

    # 向导 API 的敏感参数不再走命令行：命令行对本机其它进程可见（任务管理器 /
    # WMI 都能看到完整参数）。改由环境变量 ECAT_API_SECRETS 的 JSON 传给子进程，
    # ecat_setup_api.py 里读出后立刻从环境里 pop 掉。
    _SECRET_FLAGS = {
        "--token": "token",
        "--tunnel-token": "tunnel_token",
        "--gh-token": "gh_token",
        "--render-key": "render_key",
    }

    def task(self, args: list[str], on_line=None, on_done=None,
             cwd: str | None = None, timeout: float | None = None,
             env_extra: dict | None = None) -> None:
        """在后台线程跑一个子进程，逐行回调，完成后回调退出码。"""
        self.busy += 1
        _crumb(f"task: {' '.join(str(a) for a in args[1:4])}")

        # 子进程 stdout 是管道，Python 默认按系统 locale(cp936) 编码，
        # 这里按 UTF-8 解码 —— 不统一就会整屏乱码。环境变量会被孙进程继承。
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        if env_extra:
            env.update(env_extra)

        def worker() -> None:
            rc = -1
            try:
                proc = subprocess.Popen(
                    args, cwd=cwd or str(P.root),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                    errors="replace", bufsize=1, env=env,
                    creationflags=_NO_WINDOW)
                assert proc.stdout is not None
                for raw in proc.stdout:
                    if on_line:
                        self.q.put((on_line, strip_ansi(raw.rstrip("\n"))))
                try:
                    rc = proc.wait(timeout=timeout) if timeout else proc.wait()
                except subprocess.TimeoutExpired:
                    # 超时线程必须自己收尸：留着不杀，子进程会一直抱着端口/日志句柄，
                    # 下一次操作就会撞上"端口被占用"。
                    proc.kill()
                    rc = -1
            except Exception as exc:  # noqa: BLE001
                if on_line:
                    self.q.put((on_line, f"[无法执行] {exc}"))
                rc = -1
            finally:
                # 之前只加不减，busy 只涨不落（虽然眼下没人读它，但一旦有人拿它
                # 判断"忙不忙"，就会永久卡在忙）。
                self.busy = max(0, self.busy - 1)
                if on_done:
                    self.q.put((on_done, rc))

        threading.Thread(target=worker, daemon=True).start()

    def _drain(self) -> None:
        # 每轮最多取 60 条：回调里可能要做 json 解析 + 整页重绘，队列再长也
        # 不能一直占着主线程。原来是无上限 while True，一个话多的子进程
        # （自检/修复网络）就能把主线程按在队列里连续几秒 —— 表现就是"界面没反应"。
        for _ in range(60):
            try:
                fn, arg = self.q.get_nowait()
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001  坏元素不能让整个轮询停摆
                continue
            try:
                if arg is None:
                    fn()
                else:
                    fn(arg)
            except Exception:  # noqa: BLE001  回调异常不能杀掉轮询循环
                pass
        # 最小化→还原：快照覆盖窗一旦以不透明快照盖住主窗，就等主窗把整窗重绘
        # 画完再撤（_cover_wait_paint），不能按固定时长硬撤——实测 Tk 画完整窗
        # 要 0.35–0.5s，固定 260ms 撤下正好露出还半黑的窗口。
        cov = self._cover
        if cov is not None and not self._cover_busy and cov.active():
            self._cover_busy = True
            self._cover_t0 = time.perf_counter()
            self._cover_quiet = 0
            self.after(0, self._cover_wait_paint)
        self.after(60, self._drain)

    def _watch_resources(self) -> None:
        """句柄水位监控 —— 崩溃的前兆指标。

        Tk 的崩溃形态是 0xC0000005 @ TkWinGetDrawableDC：绘制时 drawable 已失效，
        根因通常是 GDI/USER 对象被耗到接近进程上限（默认 10000）。正常水位
        GDI≈190、USER≈370；一旦冲到 6000 就说明有新东西在泄漏，记进面包屑，
        下次崩溃时能从 gui-crash.log 直接看到，不用再靠反汇编猜偏移。
        """
        try:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            u32.GetGuiResources.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            u32.GetGuiResources.restype = wintypes.DWORD
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            h = k32.GetCurrentProcess()
            gdi = int(u32.GetGuiResources(h, 0))
            usr = int(u32.GetGuiResources(h, 1))
            if gdi > 6000 or usr > 6000:
                _crumb(f"资源水位偏高 gdi={gdi} user={usr}")
        except Exception:  # noqa: BLE001
            pass
        self.after(30000, self._watch_resources)

    # ---------- 便捷封装 ----------

    def api(self, action: str, args: list[str], on_line=None, on_done=None) -> None:
        clean: list[str] = []
        secrets: dict[str, str] = {}
        i = 0
        while i < len(args):
            flag = args[i]
            if flag in self._SECRET_FLAGS and i + 1 < len(args):
                secrets[self._SECRET_FLAGS[flag]] = args[i + 1]
                i += 2
                continue
            clean.append(flag)
            i += 1
        env_extra = {"ECAT_API_SECRETS": json.dumps(secrets)} if secrets else None
        self.task([P.python, "-u", str(P.api), action] + clean,
                  on_line=on_line, on_done=on_done, env_extra=env_extra)

    def control(self, args: list[str], on_line=None, on_done=None) -> None:
        self.task([P.python, "-u", str(P.control)] + args,
                  on_line=on_line, on_done=on_done)

    def status(self, on_data=None, on_done=None) -> None:
        """状态查询：本进程后台线程直调 collect_status()，结果回主线程。

        旧路径 ``control(["status","--json"])`` 每次切总览都要新起一个 Python
        解释器，再让那个解释器跑一遍 PowerShell CIM —— 实测 3 秒以上，用户
        看到的就是「页面黑一下，状态才慢慢出来」。collect_status() 是纯读
        （配置/注册表/端口/进程），放在线程里跑完全安全，实测 30ms 左右。
        """
        def worker() -> None:
            st = None
            try:
                import ecat_control
                # 打包后 __file__ 指向 _internal，ROOT/CFG 会算到临时目录去；
                # 显式对齐到安装根与用户配置路径，版本、目录才显示真实值。
                ecat_control.ROOT = P.root
                ecat_control.RUN = P.run
                ecat_control.CFG = P.cfg
                st = ecat_control.collect_status()
            except Exception:  # noqa: BLE001
                st = None

            if st is not None:
                def finish(_st=st) -> None:
                    if on_data:
                        on_data(_st)
                    if on_done:
                        on_done(0)
                # 队列元素必须是 (回调, 参数) 二元组：_drain 按这个格式解包。
                self.q.put((finish, None))
                return

            # 回退：如果 exe 没把 ecat_control 打进去，磁盘上的脚本依然可用。
            # 慢一点（旧路径约 3 秒），但绝不出现"状态永远停在正在读取"。
            def line(text: str) -> None:
                if not text.startswith("@@STATUS@@") or not on_data:
                    return
                try:
                    d = json.loads(text[len("@@STATUS@@"):])
                except json.JSONDecodeError:
                    return
                self.q.put((on_data, d))

            def done(rc: int) -> None:
                if on_done:
                    self.q.put((on_done, rc))

            self.control(["status", "--json"], on_line=line, on_done=done)

        threading.Thread(target=worker, daemon=True).start()

    def toast_err(self, text: str) -> None:
        messagebox.showerror(APP_NAME, text)


# ============================ 复用片段 ============================

def kv_slot(parent: tk.Misc, key: str, var: tk.StringVar, wrap: int = 380) -> tk.Frame:
    """信息格：上行 8px 灰标签，下行 10px 值。网格里用。"""
    box = tk.Frame(parent, bg=T.CARD)
    tk.Label(box, text=key, bg=T.CARD, fg=T.TEXT_3, font=ui(8),
             anchor="w").pack(fill="x")
    tk.Label(box, textvariable=var, bg=T.CARD, fg=T.TEXT, font=ui(10),
             anchor="w", justify="left",
             wraplength=U.sp(wrap)).pack(fill="x", pady=(3, 0))
    return box


def hint(parent: tk.Misc, text: str, color: str = T.TEXT_2,
         wrap: int = 700) -> tk.Label:
    lb = tk.Label(parent, text=text, bg=T.CARD, fg=color, font=ui(9),
                  anchor="w", justify="left", wraplength=U.sp(wrap))
    lb.pack(fill="x", pady=(10, 0))
    return lb


def btn_row(parent: tk.Misc, bg: str = T.CARD) -> tk.Frame:
    row = tk.Frame(parent, bg=bg)
    row.pack(fill="x")
    return row


def kv_state_slot(parent: tk.Misc, key: str, var: tk.StringVar,
                  state_var: tk.StringVar, tone_var: tk.StringVar,
                  wrap: int = 300) -> tk.Frame:
    """信息格（带状态点版）：上行灰标签，下行「小圆点 + 值 + 状态词」。

    v10 为什么要单独一支：用户说「监听端口 / 系统代理下面那行状态加个颜色容易
    认」。这里只给**圆点和那两个字的词**上色，值本身仍然是正文黑 ——
    一屏里最抢眼的必须是左上角的大标题与它的胶囊，信息格只做「扫一眼分得出
    好坏」，不能反过来压过主信息。三支静音色定义在 ecat_ui.T 的 TONE_*。

    tone_var 存的是色值本身（TONE_OK / TONE_WARN / TONE_IDLE），空字符串
    表示这次没有状态可报，圆点直接隐藏 —— 不画一个"无所谓"的灰点冒充状态。
    """
    box = tk.Frame(parent, bg=T.CARD)
    tk.Label(box, text=key, bg=T.CARD, fg=T.TEXT_3, font=ui(8),
             anchor="w").pack(fill="x")
    row = tk.Frame(box, bg=T.CARD)
    row.pack(fill="x", pady=(3, 0))
    dot = tk.Label(row, text="●", bg=T.CARD, fg=T.TEXT_3, font=ui(6))
    dot.pack(side="left", anchor="n", pady=(4, 0))
    word = tk.Label(row, textvariable=state_var, bg=T.CARD, fg=T.TEXT_2,
                    font=ui(8), anchor="w")
    word.pack(side="left", padx=(U.sp(4), U.sp(8)), anchor="n", pady=(1, 0))
    val = tk.Label(row, textvariable=var, bg=T.CARD, fg=T.TEXT, font=ui(10),
                   anchor="w", justify="left", wraplength=U.sp(wrap))
    val.pack(side="left", fill="x", expand=True, anchor="n")

    def _paint(*_a) -> None:
        tone = tone_var.get()
        if tone:
            dot.configure(fg=tone)
            word.configure(fg=tone)
        else:
            dot.configure(fg=T.CARD)      # 白底 = 看不见，等于隐藏
            word.configure(fg=T.TEXT_3)

    tone_var.trace_add("write", _paint)
    state_var.trace_add("write", _paint)
    _paint()
    return box


class InfoTable(tk.Frame):
    """总览「实时信息」表格：表头钉住 + 七列网格（v1.0.3 修订：出站程序/路径/访问站点/出口/节点/耗时）。

    旧实现每行是一整条等宽字符串 `f"{✓} {host:<24} {腿} {耗时}"`，两个毛病：
    ① 站点名硬切 22 字符，`upos-hz-mirrorakam.akamaized.net` 这种长域名只剩
       半截，看着像"认错了网站"；
    ② 中文腿名与等宽域名混排，列与列永远对不齐，一屏十几行读起来费劲。

    现在每列独立定位（place 按像素摆，不用 grid —— grid 的列宽由内容请求
    决定，表头与表体是两个容器，内容不同必然错位，`uniform` 也压不住），
    列宽按窗口宽度现算：宽窗口把余量给「站点」和「节点」，窄窗口一起收。
    表头在滚动区之外，滚列表时它不会跟着走掉。

    _fit() 用真实字体的 measure 做二分截断，看起来是"恰好放下 + …"，
    而不是"切在第 22 个字符"。
    """

    # (表头, 固定宽(设计px) / 0=弹性, 弹性权重, 对齐, 字体)
    # v1.0.3 修订：去掉「备注」，新增「出站程序」「路径」，站点列改名「访问站点」。
    # 顺序：出站程序 → 路径 → 访问站点 → 出口 → 节点 → 耗时。
    # 权重按「实际内容长度」分配：路径与域名最长（可省略显示），
    # 出站程序名、节点次之；出口与耗时是固定短词。
    COLS = (("",        18,  0, "center", "mono"),
            ("出站程序", 0, 18, "w",      "ui"),
            ("路径",     0, 32, "w",      "mono"),
            ("访问站点", 0, 30, "w",      "mono"),
            ("出口",    74,  0, "w",      "ui"),
            ("节点",     0, 22, "w",      "mono"),
            ("耗时",    44,  0, "e",      "mono"))
    GAP = 10        # 列间距（设计 px）
    HEAD_H = 24     # 表头行高（设计 px）
    ROW_H = 20      # 行高（设计 px）：8pt 字 + 一点呼吸，行距恒定才叫"规整"

    def __init__(self, parent: tk.Misc, bg: str = T.CARD) -> None:
        super().__init__(parent, bg=bg)
        self._bg = bg
        self._f = {"mono": tkfont.Font(font=mono(8)),
                   "ui": tkfont.Font(font=ui(8))}
        self._f["head"] = tkfont.Font(font=ui(8))
        self._width = 0
        self._widths: list[int] = []
        self._last: dict[int, tuple] = {}
        self._rows: list[list[tk.Label]] = []
        self._rsz_target = 0      # 缩放期间待落定的宽度
        self._rsz_job = None

        # 表头：故意装在滚动区**外面**（见类注释）。宽度由 _apply_layout 显式
        # 设成 canvas 宽度 —— 不能用 fill="x"，那会因为滚动条占掉 10px 而与
        # 表体错开一列。
        self.head = tk.Frame(self, bg=bg, height=U.sp(self.HEAD_H))
        self.head.pack(anchor="w")
        self.head.pack_propagate(False)
        self._head_lb: list[tk.Label] = []
        for title, _fw, _wt, align, kind in self.COLS:
            lb = tk.Label(self.head, text=title, bg=bg, fg=T.TEXT_3,
                          font=self._f["head"], anchor=align)
            self._head_lb.append(lb)
        # 表头下的 1px 分隔线：让"表头是表头"这件事不用猜
        self.rule = tk.Frame(self, bg=T.LINE_SOFT, height=1)
        self.rule.pack(fill="x")

        self.scroll = ScrollFrame(self, bg=bg)
        self.scroll.pack(fill="x")
        self.canvas = self.scroll.canvas
        self.scroll.canvas.bind("<Configure>", self._on_canvas, add="+")

    # ---------- 列宽测算 ----------

    def _layout(self, width: int) -> list[int]:
        """按当前视口**物理像素**宽算每列像素宽，表头与表体共用同一份。

        注意单位：COLS 里的固定列宽、GAP 都是设计像素，要过 sp() 换成物理像素
        再参与算术。第一版这里直接拿 canvas 的物理宽当设计宽用，结果列宽被
        放大 S 倍（S=1.25 时多出 25%），最后一列整列跑到视口外面。
        """
        gap = U.sp(self.GAP) * (len(self.COLS) - 1)
        fixed = sum(U.sp(c[1]) for c in self.COLS)
        weight = sum(c[2] for c in self.COLS) or 1
        flex = max(0, width - fixed - gap)
        return [U.sp(fw) if fw else int(flex * wt / weight)
                for _t, fw, wt, _a, _k in self.COLS]

    def _on_canvas(self, event) -> None:
        # canvas 宽度 = 视口宽；窗口缩放时重排，滚动条出现/消失也只差 10px，
        # 重排一次的代价远小于"表头与表体差一列"的观感损失。
        w = int(event.width)
        base = self._rsz_target or self._width
        if abs(w - base) < 2:
            return
        if self._width <= 0:
            # 首次拿到宽度：立即排好，首帧表格就是完整列宽
            self._width = w
            self._rsz_target = 0
            self._apply_layout()
            self._paint_all(force=True)
            return
        # 缩放/最大化过程中 <Configure> 连发：每个事件都整表重排 + 最多 24 行
        # 逐列截断测量（140%+ DPI 下可达 20–40ms/次）会把拖动拖成一格一格。
        # 只记目标宽度，24ms 尾沿统一落定一次。
        self._rsz_target = w
        if self._rsz_job is None:
            try:
                self._rsz_job = self.after(24, self._rsz_apply)
            except tk.TclError:
                self._rsz_job = None

    def _rsz_apply(self) -> None:
        self._rsz_job = None
        w = self._rsz_target
        self._rsz_target = 0
        if w <= 0 or not self.winfo_exists() or abs(w - self._width) < 2:
            return
        self._width = w
        self._apply_layout()
        self._paint_all(force=True)

    def _apply_layout(self) -> None:
        if self._width <= 40:
            return
        # 表头宽度显式对齐到视口宽（不含滚动条），否则滚动条一出现就错列
        self.head.configure(width=self._width)
        widths = self._layout(self._width)
        self._widths = widths          # 整轮重绘（最多 24 行）共用一份，不逐行重算
        x = 0
        self._xs = []
        for lb, w in zip(self._head_lb, widths):
            self._xs.append(x)
            lb.place(x=x, y=0, width=w, height=U.sp(self.HEAD_H))
            x += w + U.sp(self.GAP)

    def _fit(self, text: str, kind: str, px: int) -> str:
        """按像素预算截断，带省略号。px 已经扣过分隔余量，不会贴到下一列。"""
        if px <= 6 or not text:
            return text
        f = self._f["mono" if kind == "mono" else "ui"]
        if f.measure(text) <= px:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(text[:mid] + "…") <= px:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo] + "…") if lo > 0 else "…"

    def _fit_path(self, path: str, px: int) -> str:
        """exe 路径单行美化省略：超宽时优先保留尾部目录与文件名。"""
        if px <= 6 or not path:
            return path
        f = self._f["mono"]
        if f.measure(path) <= px:
            return path
        norm = path.replace("/", "\\")
        parts = [p for p in norm.split("\\") if p]
        if not parts:
            return self._fit(norm, "mono", px)
        for keep in range(2, len(parts) + 1):
            cand = "…\\" + "\\".join(parts[-keep:])
            if f.measure(cand) <= px:
                return cand
        base = parts[-1]
        tail = "…\\" + base
        if f.measure(tail) <= px:
            return tail
        room = px - f.measure("…\\")
        return "…\\" + self._fit(base, "mono", room) if room > 12 else "…"

    # ---------- 行 ----------

    def _row_labels(self, i: int) -> list[tk.Label]:
        while len(self._rows) <= i:
            row: list[tk.Label] = []
            for title, _fw, _wt, align, kind in self.COLS:
                lb = tk.Label(self.scroll.body, bg=self._bg, fg=T.TEXT_2,
                              font=self._f[kind], anchor=align)
                row.append(lb)
            self._rows.append(row)
        return self._rows[i]

    def set_rows(self, rows: list[tuple]) -> None:
        """rows 每项：(状态色, 出站程序, 路径, 访问站点, 出口, 节点, 耗时, 正文色)。"""
        self._last_rows = rows
        need = len(rows)
        for i in range(len(self._rows)):
            for c, lb in enumerate(self._rows[i]):
                if i >= need:
                    lb.place_forget()
                    # 行被收起时同步清掉绘制缓存，避免行数再涨回来时
                    # 同内容命中旧 key 而跳过 place()，造成该行空白
                    self._last.pop((i, c), None)
        # place() 不参与父容器的尺寸计算：body 必须自己把高度报上去，
        # 否则 scrollregion 高度为 0，滚轮一格都滚不动。
        self.scroll.body.configure(
            height=max(U.sp(self.ROW_H), U.sp(need * self.ROW_H)))
        for i, item in enumerate(rows):
            self._place_row(i, item, force=False)

    def _paint_all(self, force: bool = False) -> None:
        for i, item in enumerate(getattr(self, "_last_rows", [])):
            self._place_row(i, item, force=force)

    def _place_row(self, i: int, item: tuple, force: bool) -> None:
        if not getattr(self, "_xs", None):
            return                     # 还没量到宽度，等首帧 <Configure>
        mark_c, proc, path, host, leg, node, cost, fg = item
        widths = self._widths or self._layout(self._width)
        y = U.sp(i * self.ROW_H)
        values = (("●", mark_c), (proc, T.TEXT_2), (path, T.TEXT_3),
                  (host, fg), (leg, fg), (node, T.TEXT_3), (cost, fg))
        labels = self._row_labels(i)
        for c, (text, color) in enumerate(values):
            lb = labels[c]
            px = max(8, widths[c] - U.sp(6))   # 留 6px，避免贴到下一列
            fixed = (self._fit_path(text, px) if c == 2
                     else self._fit(text, self.COLS[c][4], px))
            key = (c, fixed, color)
            if not force and self._last.get((i, c)) == key:
                continue
            self._last[(i, c)] = key
            lb.configure(text=fixed, fg=color)
            lb.place(x=self._xs[c], y=y, width=widths[c],
                     height=U.sp(self.ROW_H))


def form_row(parent: tk.Misc, label: str = "", bg: str = T.CARD,
             label_w: int = 104) -> tk.Frame:
    """表单行：标签用**像素**宽度，而不是字符宽度。

    Tk 的 Label width 按字符数算，中英混排时「Worker 地址」「隧道令牌」这类
    一定会被截成「Worker 地」。所以左边放一个定宽容器，标签靠左垂直居中，
    右边第 1 列吃掉剩余宽度（控件 grid 时 sticky="ew" 就会自动拉伸）。
    """
    row = tk.Frame(parent, bg=bg)
    row.pack(fill="x")
    row.columnconfigure(1, weight=1)
    if label:
        box = tk.Frame(row, bg=bg, width=label_w, height=36)
        box.grid(row=0, column=0, sticky="w")
        box.pack_propagate(False)
        tk.Label(box, text=label, bg=bg, fg=T.TEXT_3, font=ui(9),
                 anchor="w").place(x=0, rely=0.5, anchor="w")
    return row



# ============================ 快捷访问瓦片 ============================

QUICK_SITES = (
    ("duckduckgo", "DuckDuckGo", "https://duckduckgo.com"),
    ("google", "Google", "https://www.google.com"),
    ("chatgpt", "ChatGPT", "https://chatgpt.com"),
    ("claude", "Claude", "https://claude.ai"),
    ("antigravity", "Antigravity", "https://antigravity.google.com/"),
)

_APP_TILE_COLORS = ("#5b6ee1", "#2a9d8f", "#e76f51", "#8e6bd1",
                    "#3a86c8", "#d9822b", "#4a9c6d", "#b0568f", "#6c7a89")

# 快捷访问两栏容器：与实时流量指标块同一套浅灰底/描边，瓦片悬停变白托盘。
QA_PANEL_BG = "#f7f8fa"
QA_PANEL_LINE = "#edf0f5"
QA_TILE_GAP = 3          # 相邻瓦片间距（设计 px）


def _mtime(path) -> int:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return 0


def _fit_icon_photo(master: tk.Misc, path, target_px: float):
    """把 PNG 图标调到接近 target_px（Tk 只支持整数 zoom/subsample 组合）。"""
    base = tk.PhotoImage(master=master, file=str(path))
    w = max(1, base.width())
    best = (1, 1, abs(w - target_px))
    for z in range(1, 5):
        for s in range(1, 9):
            val = w * z / s
            err = abs(val - target_px)
            if err < best[2] - 0.01:
                best = (z, s, err)
    z, s, _ = best
    img = base
    if z > 1:
        img = img.zoom(z, z)
    if s > 1:
        img = img.subsample(s, s)
    return img, base


class QuickTile(tk.Canvas):
    """快捷访问的一格（Dock 风格）：官方图标 + 下方 8pt 小字。

    kind: site（官方站点图标，圆角矩形）/ app（本机程序原生图标裁成圆形，
    失败退回首字母圆形色块）/ add（添加本机应用）/ more（还有更多启动脚本）。
    宽度响应式（面板按可用宽度调 set_width_px），悬停只放大图标、小字加深，
    不加蓝色边框或托盘 —— 左栏圆角矩形、右栏圆形，一眼区分网页与本机应用。
    """

    CELL_H = 68            # 逻辑高度（设计 px）：图标与下方 8pt 标签之间留白，标签不再贴底被裁
    TILE = 40              # 常态图标边长（设计 px）
    HOVER_TILE = 48        # 悬停放大后的边长（设计 px）：比常态 40 放大 20%，不顶到标签
    MAX_W = 96             # 单格最大逻辑宽：放宽后五格能铺满左栏，标签不再被截断

    def __init__(self, parent: tk.Misc, kind: str, label: str, *,
                 key: str = "", bg: str = "#f7f8fa", command=None,
                 menu=None, icon_path=None, photos: list | None = None) -> None:
        s = U.S
        self._s = float(s)
        self._cw = float(self.MAX_W)
        self._kx = float(s)
        self._pxw = max(8, int(round(self.MAX_W * s)))
        self._pxh = max(8, int(round(self.CELL_H * s)))
        super().__init__(parent, width=self._pxw, height=self._pxh, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._bg = bg
        self._kind = kind
        self._key = key
        self._label = label
        self._fit_txt = self._fit_label(label)   # 按粗体宽度预留：悬停加粗也不截断
        self._command = command
        self._menu_cb = menu
        self._hover = False
        self._photo_n = None
        self._photo_h = None
        self._keep: list = []
        if kind == "site":
            self._load_site_photos(photos)
        elif kind == "app" and icon_path is not None:
            self._load_app_photos(icon_path, photos)
        elif kind == "app":
            self._photo_n = self._photo_h = None
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        if self._menu_cb is not None:
            self.bind("<Button-3>", self._on_menu)
        self._paint()

    # ---- 尺寸 / 图标 ----

    def set_width_px(self, px: int) -> None:
        """按面板可用宽度调整单格宽度（像素）；横向缩放跟随，图标尺寸只跟 DPI。"""
        px = max(8, int(px))
        if abs(px - self._pxw) < 1:
            return
        self._pxw = px
        self._kx = px / self._cw
        self._fit_txt = self._fit_label(self._label)
        try:
            self.configure(width=px)
        except tk.TclError:
            return
        self._paint()

    def _load_site_photos(self, photos: list | None) -> None:
        s = self._s
        n = self._site_photo(self.TILE * s)
        h = self._site_photo(self.HOVER_TILE * s)
        self._photo_n, self._photo_h = n, (h or n)
        for img in (n, h):
            if img is not None:
                self._keep.append(img)
                if photos is not None:
                    photos.append(img)

    def _site_photo(self, px: float):
        res = site_icons.nearest_size(self._key, int(round(px)))
        if not res:
            return None
        try:
            return tk.PhotoImage(master=self, data=res[1])
        except tk.TclError:
            return None

    def _circle_photo(self, img: tk.PhotoImage) -> tk.PhotoImage:
        """把方形图标裁成圆形（纯标准库，不依赖 Pillow）。

        便携版内置 Python 运行时没有 Pillow；这里用 Tk 的 PhotoImage 像素写入
        把圆外区域刷成容器底色（QA_PANEL_BG），视觉上就是干净的圆形裁切。
        按行批量写颜色列表，40px 图标只需 ~80 次 Tcl 调用。
        """
        w, h = img.width(), img.height()
        out = tk.PhotoImage(master=self, width=w, height=h)
        self.tk.call(str(out), "copy", str(img))
        bg = self._bg
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        r2 = (min(w, h) / 2.0) ** 2
        for y in range(h):
            rad2 = r2 - (y - cy) ** 2
            dx = math.sqrt(max(0.0, rad2))
            left = max(0, int(math.ceil(cx - dx)))
            right = min(w, int(math.floor(cx + dx)) + 1)
            if left > 0:
                out.put(" ".join([bg] * left), to=(0, y, left, y + 1))
            if right < w:
                out.put(" ".join([bg] * (w - right)),
                        to=(right, y, w, y + 1))
        return out

    def _load_app_photos(self, path, photos: list | None) -> None:
        s = self._s
        for target, attr in ((self.TILE * s, "_photo_n"),
                             (self.HOVER_TILE * s, "_photo_h")):
            try:
                img, base = _fit_icon_photo(self, path, target)
                img = self._circle_photo(img)
            except tk.TclError:
                continue
            setattr(self, attr, img)
            self._keep.extend([img, base])
            if photos is not None:
                photos.append(img)
        if self._photo_n is None:
            self._photo_n = self._photo_h
        if self._photo_h is None:
            self._photo_h = self._photo_n

    # ---- 事件 ----

    def _on_enter(self, _e=None) -> None:
        if self._hover:
            return
        self._hover = True
        self._paint()

    def _on_leave(self, _e=None) -> None:
        if not self._hover:
            return
        self._hover = False
        self._paint()

    def _on_click(self, _e=None) -> None:
        if self._command is not None:
            self._command()

    def _on_menu(self, event) -> None:
        if self._menu_cb is not None:
            self._menu_cb(event)

    # ---- 绘制 ----

    def _fit_label(self, text: str) -> str:
        # 一律按粗体量：悬停时标签加粗，按常规字重算宽会在变粗后溢出挨裁；
        # 结果缓存到 _fit_txt，_paint 每帧不再 measure。
        font = U.font(ui(8, "bold"))
        limit = max(10, self._pxw - int(8 * self._s))
        try:
            if font.measure(text) <= limit:
                return text
        except tk.TclError:
            return text
        if limit <= 8:
            return "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + "…") <= limit:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo] + "…") if lo else "…"

    def _paint(self) -> None:
        try:
            self.delete("all")
        except tk.TclError:
            return
        kx, ky = self._kx, self._s
        cx = self._cw / 2.0
        hover = self._hover
        cy = 24.5 if hover else 25.0   # 悬停放大时略上移，给标签留出空隙
        kind = self._kind
        tile = self.HOVER_TILE if hover else self.TILE
        half = tile / 2.0

        # 悬停只放大图标、小字加深，不再叠蓝色托盘或描边（用户要求「只是放大下」）
        if kind == "site":
            if self._photo_n is not None:
                self.create_image(cx * kx, cy * ky,
                                  image=self._photo_h if hover else self._photo_n)
            else:
                self._paint_site(cx, cy, half, kx, ky)
        elif kind == "app":
            if self._photo_n is not None:
                self.create_image(cx * kx, cy * ky,
                                  image=self._photo_h if hover else self._photo_n)
                # 一圈极淡的中性灰边，让浅色圆形图标的轮廓依然清楚
                self.create_oval((cx - half) * kx, (cy - half) * ky,
                                 (cx + half) * kx, (cy + half) * ky,
                                 outline="#dfe4ec", width=max(1, round(1.0 * ky)))
            else:
                self._paint_fallback(cx, cy, half, kx, ky)
        elif kind == "more":
            box = half * 0.82
            fill = "#ffffff" if hover else "#eef1f7"
            line = "#d3d8e2" if hover else "#d9dfe9"
            self.create_oval((cx - box) * kx, (cy - box) * ky,
                             (cx + box) * kx, (cy + box) * ky,
                             fill=fill, outline=line,
                             width=max(1, round(1.0 * kx)))
            col = T.TEXT if hover else T.TEXT_2
            r = 2.0 * ky
            for dx in (-7.0, 0.0, 7.0):
                px, py = (cx + dx) * kx, cy * ky
                self.create_oval(px - r, py - r, px + r, py + r,
                                 fill=col, outline="")
        else:  # add
            box = half * 0.92
            fill = "#ffffff" if hover else "#eef1f7"
            line = "#c8cfdb" if hover else "#d3dae5"
            self.create_oval((cx - box) * kx, (cy - box) * ky,
                             (cx + box) * kx, (cy + box) * ky,
                             fill=fill, outline=line,
                             width=max(1, round((1.3 if hover else 1.0) * kx)))
            col = T.TEXT if hover else T.TEXT_2
            lw = max(1.4, 1.9 * ky)
            arm = (6.4 if hover else 6.0) * ky
            self.create_line(cx * kx - arm, cy * ky, cx * kx + arm, cy * ky,
                             fill=col, width=lw, capstyle="round")
            self.create_line(cx * kx, cy * ky - arm, cx * kx, cy * ky + arm,
                             fill=col, width=lw, capstyle="round")

        # 小字标签：悬停变深且加粗（字重差一级，反馈明确但不加蓝色/边框）
        if hover:
            col = T.TEXT
        elif kind in ("add", "more"):
            col = T.TEXT_3
        else:
            col = T.TEXT_2
        self.create_text(cx * kx, 59.0 * ky, text=self._fit_txt,
                         fill=col,
                         font=U.font(ui(8, "bold" if hover else "normal")),
                         anchor="center")

    def _paint_site(self, cx, cy, half, kx, ky) -> None:
        """无内嵌 PNG 时的退路：品牌色圆角块 + 首字母。"""
        colors = {"duckduckgo": "#de5833", "google": "#4285f4",
                  "chatgpt": "#10a37f", "claude": "#d97757",
                  "antigravity": "#1f2430"}
        col = colors.get(self._key, T.ACCENT)
        U.rrect(self, (cx - half) * kx, (cy - half) * ky,
                (cx + half) * kx, (cy + half) * ky, 10 * ky,
                fill=col, outline="")
        self.create_text(cx * kx, cy * ky, text=(self._label[:1] or "?").upper(),
                         fill="#ffffff", font=U.font(ui(12, "bold")),
                         anchor="center")

    def _paint_fallback(self, cx, cy, half, kx, ky) -> None:
        name = self._label or self._key or "?"
        clean = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", name)
        if not clean:
            clean = "?"
        ascii_name = all(ord(ch) < 128 for ch in clean)
        ini = clean[:2].upper() if ascii_name else clean[0]
        h = 0
        for ch in (self._key or name):
            h = (h * 131 + ord(ch)) & 0xFFFFFFFF
        color = _APP_TILE_COLORS[h % len(_APP_TILE_COLORS)]
        self.create_oval((cx - half) * kx, (cy - half) * ky,
                         (cx + half) * kx, (cy + half) * ky,
                         fill=color, outline="")
        self.create_text(cx * kx, cy * ky, text=ini, fill="#ffffff",
                         font=U.font(ui(13, "bold")), anchor="center")


class AclShortcut(tk.Canvas):
    """总览「访问控制」快捷入口：圆角小卡 + 图标 + 名称 + 状态徽标。

    底色与「实时流量」四个指标块一致（#f7f8fa / #eef0f4），让用户一眼知道
    可点；悬停只把灰底略加深（#e9ecf1 / #d8dde6）、名称加粗变黑，不泛蓝。
    状态徽标：启用 = 浅蓝圆形对勾（文字仍为绿色「已启用」），
    待生效 = 橙色感叹号，未启用 = 灰色空心圆。
    """

    PAD = 7
    GAP = 4
    H = 28
    BG = "#f7f8fa"
    BG_HOVER = "#e9ecf1"
    LINE = "#eef0f4"
    LINE_HOVER = "#d8dde6"
    BADGE_ON = "#4b9fff"
    STATE_TEXT = {
        "on": ("已启用", T.GREEN),
        "warn": ("待生效", T.ORANGE),
        "off": ("未启用", T.TEXT_3),
    }

    def __init__(self, parent: tk.Misc, title: str, icon_name: str,
                 command=None, bg: str = T.CARD) -> None:
        s = U.S
        self._s = float(s)
        self._title = title
        self._icon = icon_name
        self._command = command
        self._state = "off"
        self._hover = False
        try:
            ft = U.font(ui(9, "bold"))   # 按悬停加粗后的字宽预留，避免加粗时挤出卡片
            fs = U.font(ui(8))
            tw = int(ft.measure(title))
            sw = max(int(fs.measure(v[0])) for v in self.STATE_TEXT.values())
        except tk.TclError:
            tw, sw = int(len(title) * 12 * s), int(3 * 11 * s)
        self._tw, self._sw = tw, sw
        self._glyph_px = 13.0 * s
        self._badge_r = 5.6 * s
        w = int(round((self.PAD * 2 + 13 + self.GAP) * s + tw + 7 * s
                      + self._badge_r * 2 + 4 * s + sw + 2))
        h = max(8, int(round(self.H * s)))
        super().__init__(parent, width=w, height=h, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._cw_px, self._ch_px = w, h
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._paint()

    def set_state(self, state: str) -> None:
        state = state if state in self.STATE_TEXT else "off"
        if state == self._state:
            return
        self._state = state
        self._paint()

    def _on_enter(self, _e=None) -> None:
        if self._hover:
            return
        self._hover = True
        self._paint()

    def _on_leave(self, _e=None) -> None:
        if not self._hover:
            return
        self._hover = False
        self._paint()

    def _on_click(self, _e=None) -> None:
        if self._command is not None:
            self._command()

    def _paint(self) -> None:
        try:
            self.delete("all")
        except tk.TclError:
            return
        s = self._s
        w, h = self._cw_px, self._ch_px
        bg = self.BG_HOVER if self._hover else self.BG
        line = self.LINE_HOVER if self._hover else self.LINE
        U.rrect(self, 0.5, 0.5, w - 0.5, h - 0.5, 8 * s,
                fill=bg, outline=line, width=1)
        cy = h / 2.0
        x = self.PAD * s
        U.draw_glyph(self, self._icon, T.TEXT_2,
                     self._glyph_px / 16.0, x, cy - self._glyph_px / 2.0)
        x += self._glyph_px + self.GAP * s
        # 悬停只加粗、保持黑字（不泛蓝），与「灰色略加深」的底纹配合
        self.create_text(x, cy, text=self._title,
                         fill=T.TEXT,
                         font=U.font(ui(9, "bold") if self._hover else ui(9)),
                         anchor="w")
        x += self._tw + 7 * s
        text, color = self.STATE_TEXT[self._state]
        st = self._state
        r = self._badge_r
        bx, by = x + r, cy
        if st == "on":
            self.create_oval(bx - r, by - r, bx + r, by + r,
                             fill=self.BADGE_ON, outline="")
            lw = max(1.3, 1.55 * s)
            self.create_line(bx - 0.46 * r, by + 0.02 * r,
                             bx - 0.12 * r, by + 0.36 * r,
                             bx + 0.48 * r, by - 0.34 * r,
                             fill="#ffffff", width=lw, capstyle="round",
                             joinstyle="round")
        elif st == "warn":
            self.create_oval(bx - r, by - r, bx + r, by + r,
                             fill=T.ORANGE, outline="")
            lw = max(1.4, 1.6 * s)
            self.create_line(bx, by - 0.42 * r, bx, by + 0.08 * r,
                             fill="#ffffff", width=lw, capstyle="round")
            dot = max(1.0, 1.05 * s)
            dy = by + 0.44 * r
            self.create_oval(bx - dot, dy - dot, bx + dot, dy + dot,
                             fill="#ffffff", outline="")
        else:
            self.create_oval(bx - r, by - r, bx + r, by + r,
                             fill="", outline="#b6bdc9", width=max(1.0, 1.25 * s))
        self.create_text(bx + r + 4 * s, cy, text=text, fill=color,
                         font=U.font(ui(8)), anchor="w")


# ---- 后台连接识别（实时信息降噪）----
# 浏览器与系统服务（Edge/Chrome/Firefox 遥测、更新检查、证书吊销、连通性探测）
# 每隔几秒就会新开一批连接；实测一分钟能刷 30+ 条 [status]，会把用户刚打开的
# 站点挤出「实时信息」可视区，看起来就像列表不跟手。这里识别出纯后台连接，
# 从站点列表里折叠掉，只在概括里给出条数；用户真正访问的域名始终排在最前。
_NOISE_HOSTS = frozenset((
    "edge.microsoft.com", "config.edge.skype.com", "substrate.office.com",
    "mss.office.com", "edge-consumer-static.azureedge.net",
    "functional.events.data.microsoft.com",
    "prod.rewardsplatform.microsoft.com", "login.live.com",
    "browser.events.data.msn.com", "assets.msn.com",
    "clients2.google.com", "clients2.googleusercontent.com",
    "update.googleapis.com", "chromewebstore.googleapis.com",
    "safebrowsing.googleapis.com", "www.googleapis.com",
    "push.services.mozilla.com", "firefox.settings.services.mozilla.com",
    "mozilla-ohttp.fastly-edge.com",
))
_NOISE_SUFFIX = (
    ".msftconnecttest.com", ".msftncsi.com",
    ".delivery.mp.microsoft.com", ".events.data.microsoft.com",
    ".events.data.msn.com", ".telemetry.mozilla.org", ".pki.goog",
    ".googleapis.com",
    # Edge 遥测 / SmartScreen / 云端配置下发（每几秒一批新连接）
    ".dsp.mp.microsoft.com", ".smartscreen.microsoft.com",
)
_NOISE_PREFIX = ("crl.", "ocsp.", "crl3.", "crl4.", "ocsp2.")


def _is_background_host(host: str) -> bool:
    """是否属于浏览器 / 系统的后台遥测、更新、证书类连接（不是用户访问的站点）。"""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h in _NOISE_HOSTS:
        return True
    if h.startswith(_NOISE_PREFIX):
        return True
    return h.endswith(_NOISE_SUFFIX)


# ============================ 总览 ============================

class DashboardPage(tk.Frame):
    METRICS = [("rate", "速率"), ("lat", "延迟"), ("conn", "连接")]
    WINDOWS = [("60", "1 分钟"), ("300", "5 分钟"), ("600", "10 分钟")]
    QA_COLS = 6

    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app
        self.state: dict = {}
        self._polling = False
        self._metric = "rate"
        self._window = 60
        self._tick = None
        self._last_data: dict | None = None
        self._last_ok = 0.0

        page_header(self, "总览",
                    "召唤一只徘徊在边缘节点间的猫，从你家门口出发，借最近的一处"
                    "边缘落脚，替你走完剩下的远路。")

        # 曲线 + 日志加起来比一屏高，用滚动容器兜住 1020×700 的小窗口；
        # 内容装得下时不显示滚动条（ScrollFrame 自己判断）。
        self.scroll = ScrollFrame(self)
        self.scroll.pack(fill="both", expand=True)
        page = self.scroll.body

        # ---- 状态主卡（仪表舱）----
        # 左上角是会动的状态猫（行走 = 运行中，端坐 = 未运行，蜷睡 = 未安装/故障），
        # 旁边 20pt 状态词 + 接管胶囊；右上是启动 / 停止 / 重启总闸。
        # 三列事实按内容自然排开（不再均分整行，上游 Worker 不再被推到右边），
        # 底部左「访问控制」三项是带各自图标的快捷入口（点击直达访问控制页对应
        # 卡片），右侧「进程」与上游 Worker 共用第三列栅格 —— 左缘始终对齐。
        card = Card(page, pad=7)
        card.pack(fill="x", pady=(0, 5))
        self._card_status = card
        body = card.body

        top = tk.Frame(body, bg=T.CARD)
        top.pack(fill="x")

        left = tk.Frame(top, bg=T.CARD)
        left.pack(side="left", anchor="n", fill="x", expand=True)
        hrow = tk.Frame(left, bg=T.CARD)
        hrow.pack(anchor="w")
        # 最小化时停掉逐帧动画（否则 64ms 一次重画在后台白烧 CPU，还原/缩放时抢主线程）
        self.cat = CatSprite(
            hrow, bg=T.CARD,
            active=lambda: (getattr(self.app, "current", "") == "dash"
                            and self.app.state() != "iconic"))
        self.cat.pack(side="left", padx=(0, U.sp(3)), pady=(0, 0))
        self.headline = tk.Label(hrow, text="正在读取…", bg=T.CARD, fg=T.TEXT,
                                 font=ui(20, "bold"), anchor="w")
        self.headline.pack(side="left")
        # 8pt 小字 + 24px 高度：状态主标题 20pt 旁边的胶囊不再和标题抢份量
        self.pill = Pill(hrow, "读取中", T.TEXT_3, T.FILL, bg=T.CARD,
                         font_spec=ui(8, "bold"), height=24)
        self.pill.pack(side="left", padx=(10, 0), pady=(7, 0))
        self.subline = tk.Label(left, text="", bg=T.CARD, fg=T.TEXT_2,
                                font=ui(9), anchor="w", justify="left")
        self.subline.pack(anchor="w", pady=(2, 0))
        autowrap(self.subline, left, pad=4, min_w=240)

        right = tk.Frame(top, bg=T.CARD)
        right.pack(side="right", anchor="n")
        self.btn_start = Button(right, "启动", self.do_start, kind="primary",
                                height=34, width=92)
        self.btn_start.pack(side="left")
        self.btn_stop = Button(right, "停止", self.do_stop, kind="secondary",
                               height=34, width=88)
        self.btn_stop.pack(side="left", padx=(8, 0))
        self.btn_restart = Button(right, "重启", self.do_restart,
                                  kind="secondary", height=34, width=88)
        self.btn_restart.pack(side="left", padx=(8, 0))

        tk.Frame(body, bg=T.LINE_SOFT, height=1).pack(fill="x", pady=(7, 6))

        self.v_version = tk.StringVar(value="—")
        self.v_port = tk.StringVar(value="—")
        self.v_proxy = tk.StringVar(value="—")
        self.v_proc = tk.StringVar(value="—")
        # 状态词：三列都有（空串 = 尚未拿到状态，圆点先隐藏）。
        self.s_port = tk.StringVar(value="")
        self.t_port = tk.StringVar(value="")
        self.s_proxy = tk.StringVar(value="")
        self.t_proxy = tk.StringVar(value="")
        self.s_up = tk.StringVar(value="")
        self.t_up = tk.StringVar(value="")

        # 三列事实：前两列按内容自然宽，第三列（上游 Worker）吃掉余量并单行省略。
        # 列间距 28，第三列同时承载下方「进程」，两者左缘共用同一条栅格线。
        gap = 28
        grid = tk.Frame(body, bg=T.CARD)
        grid.pack(fill="x")
        self._stat_grid = grid
        grid.columnconfigure(0, weight=0)
        grid.columnconfigure(1, weight=0)
        grid.columnconfigure(2, weight=1)

        self._state_dots: list[tk.Label] = []
        self._state_words: list[tk.Label] = []
        words = (self.s_port, self.s_proxy, self.s_up)
        rows = (("监听端口", self.v_port), ("系统代理", self.v_proxy),
                ("上游 Worker", None))
        for col, (title, var) in enumerate(rows):
            cell = tk.Frame(grid, bg=T.CARD)
            cell.grid(row=0, column=col,
                      sticky=("ew" if col == 2 else "w"),
                      padx=(0 if col == 0 else gap, 0))
            tk.Label(cell, text=title, bg=T.CARD, fg=T.TEXT_3,
                     font=ui(9), anchor="w").pack(fill="x")
            vrow = tk.Frame(cell, bg=T.CARD)
            vrow.pack(fill="x", pady=(1, 0))
            head = tk.Frame(vrow, bg=T.CARD)
            head.pack(side="left", anchor="w")
            dot = tk.Label(head, text="●", bg=T.CARD, fg=T.CARD, font=ui(6))
            dot.pack(side="left", padx=(0, 4))
            # 状态词（监听中 / 开 / 已配置）比标题与地址小一档，次要信息不抢主值
            word = tk.Label(head, textvariable=words[col], bg=T.CARD,
                            fg=T.TEXT_3, font=ui(8), anchor="w")
            word.pack(side="left")
            self._state_dots.append(dot)
            self._state_words.append(word)
            if var is not None:
                val = tk.Label(vrow, textvariable=var, bg=T.CARD, fg=T.TEXT,
                               font=ui(9), anchor="w", justify="left")
                val.pack(side="left", padx=(8, 0))
                if col == 0:
                    self.port_val = val
                else:
                    self.proxy_val = val
            else:
                self.up_val = tk.Label(vrow, text="—", bg=T.CARD, fg=T.TEXT,
                                       font=ui(9), anchor="w", justify="left")
                self.up_val.pack(side="left", padx=(8, 0), fill="x", expand=True)
                self.up_val.bind("<Configure>", self._fit_upstream, add="+")

        # 访问控制三项：圆角等宽小卡（底色同下方实时流量四个指标块），挂锁 /
        # 三路滑块 / 清单三个线性图标 + 状态徽标，整块可点、悬停底色明显加深；
        # 项间用黑色短竖线分隔。点击跳到「访问控制」页对应卡片并高亮标题。
        acl_row = tk.Frame(grid, bg=T.CARD)
        acl_row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        tk.Label(acl_row, text="访问控制", bg=T.CARD, fg=T.TEXT_3,
                 font=ui(9), anchor="w").pack(side="left", padx=(0, 8))
        self._acl_items: dict[str, AclShortcut] = {}
        self._make_acl_link(acl_row, "strict", "严格出口", "exit", "strict")
        self._make_acl_sep(acl_row)
        self._make_acl_link(acl_row, "allow", "进程白名单", "list", "allow")
        self._make_acl_sep(acl_row)
        self._make_acl_link(acl_row, "env", "全局环境变量", "sliders", "env")

        self._proc_cell = tk.Frame(grid, bg=T.CARD)
        self._proc_cell.grid(row=1, column=2, sticky="w", pady=(8, 0),
                             padx=(gap, 0))
        self._proc_title = tk.Label(self._proc_cell, text="进程", bg=T.CARD,
                                    fg=T.TEXT_3, font=ui(9), anchor="w")
        self._proc_title.pack(side="left")
        self._proc_lbl = tk.Label(self._proc_cell, textvariable=self.v_proc,
                                  bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                                  anchor="w", justify="left")
        self._proc_lbl.pack(side="left", padx=(8, 0))

        self.t_port.trace_add("write",
                              lambda *_: self._paint_state(0, self.t_port.get()))
        self.t_proxy.trace_add("write",
                               lambda *_: self._paint_state(1, self.t_proxy.get()))
        self.t_up.trace_add("write",
                            lambda *_: self._paint_state(2, self.t_up.get()))

        # ---- 快捷访问：一行两栏（左「网页网址」，右「本机应用」）----
        # 默认五个站点（DuckDuckGo / Google / ChatGPT / Claude / Antigravity），
        # 使用官方 PNG 圆角矩形图标；右栏是 launchers 目录里的启动脚本
        # （自动取原 exe 图标并裁成圆形）+「添加应用」。两栏各自装在有圆角的
        # 独立容器里，格子悬停只放大图标、不加蓝色托盘。
        qcard = Card(page, pad=5)
        qcard.pack(fill="x", pady=(0, 5))
        self._card_quick = qcard
        qb = qcard.body
        qhead = tk.Frame(qb, bg=T.CARD)
        qhead.pack(fill="x")
        tk.Label(qhead, text="快捷访问", bg=T.CARD, fg=T.TEXT,
                 font=ui(11, "bold"), anchor="w").pack(side="left")
        tk.Label(qhead, text="左栏网页在浏览器打开 · 右栏一键启动本机应用（右键可管理图标或删除）",
                 bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w").pack(
            side="left", padx=(10, 0), pady=(3, 0))
        panels = tk.Frame(qb, bg=T.CARD)
        panels.pack(fill="x", pady=(3, 0))
        panels.grid_columnconfigure(0, weight=1, uniform="qa")
        panels.grid_columnconfigure(1, weight=1, uniform="qa")
        panels.grid_rowconfigure(0, weight=1)
        self._qa_panels = panels
        self._qa_tiles: list[list[QuickTile]] = [[], []]
        self._qa_left = self._make_qa_panel(
            panels, 0, "网页网址", "web", "点击在浏览器打开", (0, 4),
            glyph_color=T.ACCENT)
        self._qa_right = self._make_qa_panel(
            panels, 1, "本机应用", "app", "启动脚本 · 右键管理/删除", (4, 0))
        self._qa_photos: list = []
        self._qa_sig = None
        self._qa_ready = False
        self._rebuild_quick(True)

        # ---- 实时流量卡：四块仪表盘指标 + 曲线 + 图例 ----
        tcard = Card(page, pad=5)
        tcard.pack(fill="x", pady=(0, 5))
        self._card_traffic = tcard
        tb = tcard.body

        thead = tk.Frame(tb, bg=T.CARD)
        thead.pack(fill="x")
        tcol = tk.Frame(thead, bg=T.CARD)
        tcol.pack(side="left", anchor="w")
        tk.Label(tcol, text="实时流量", bg=T.CARD, fg=T.TEXT,
                 font=ui(11, "bold"), anchor="w").pack(side="left")
        self.t_hint = tk.Label(tcol, text="每秒采样 · 字节取自本机代理客户端一侧",
                               bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w")
        self.t_hint.pack(side="left", padx=(10, 0), pady=(3, 0))

        self.seg_window = Segmented(thead, self.WINDOWS, value="60",
                                    command=self._on_window, width=186,
                                    height=28, bg=T.CARD)
        self.seg_window.pack(side="right", anchor="n")
        self.seg_metric = Segmented(thead, self.METRICS, value="rate",
                                    command=self._on_metric, width=150,
                                    height=28, bg=T.CARD)
        self.seg_metric.pack(side="right", anchor="n", padx=(0, 8))

        # 仪表盘四块：下行 / 上行 / 首包延迟 / 活跃连接（色点 + 数值 + 趋势）
        tiles = tk.Frame(tb, bg=T.CARD)
        tiles.pack(fill="x", pady=(6, 0))
        self.tiles: dict[str, StatTile] = {}
        for ti, (key, label, color) in enumerate((
                ("down", "下行速率", T.ACCENT),
                ("up", "上行速率", UP_COLOR),
                ("lat", "首包延迟", LAT_COLOR),
                ("conn", "活跃连接", CONN_COLOR))):
            tiles.columnconfigure(ti, weight=1, uniform="tile")
            tile = StatTile(tiles, label, color, bg=T.CARD)
            tile.grid(row=0, column=ti, sticky="ew",
                      padx=(0 if ti == 0 else 10, 0))
            self.tiles[key] = tile

        # 首屏初始高度直接贴近最终值（曲线取下限、列表取最小 4 行）：以前初始
        # 列表按 10 行、曲线按 96px 建，首次显形后 settle_initial 再把两者改小，
        # 整页要再重排重绘一轮（实测 +200ms，肉眼就是窗口出来后内容「缩一下」）。
        self.chart = U.Chart(tb, height=self._CHART_MIN_PX, bg=T.CARD)
        self.chart.pack(fill="x", pady=(4, 0))

        legend = tk.Frame(tb, bg=T.CARD)
        legend.pack(fill="x", pady=(1, 0))
        self._lg: list[tk.Label] = []
        for i, color in enumerate((T.ACCENT, UP_COLOR, T.TEXT_3)):
            lb = tk.Label(legend, text="", bg=T.CARD, fg=color, font=ui(9),
                          anchor="w")
            lb.pack(side="left", padx=(0, 16) if i else 0)
            self._lg.append(lb)

        # 曲线吃掉窗口的富余高度：小窗口保底 84px（其余靠滚动），
        # 大窗口/最大化时它会一直长到把页面填满。
        # 初始值与 _CHART_MIN_PX 对齐（物理像素），首次显形时不再大幅改高度
        self._chart_h = U.sp(self._CHART_MIN_PX)
        self._chart_guard = False
        # 纵向重排排程状态（见 _fit_chart / _fit_run）：<Configure> 只登记需求并
        # 排一拍，绝不在回调里 update_idletasks 泵事件；同一时刻最多一个待跑任务。
        self._fit_job = None
        self._fit_pass = 0
        self._fit_dirty = False
        self._fit_sig = None
        self._traffic_overhead: int | None = None
        self._log_overhead: int | None = None
        # 高度过渡动画（最大化/还原、内容增减后平滑补齐，不再瞬间跳变）
        self._anim_job = None
        self._anim_t0 = 0.0
        self._anim_from = (0, 0)
        self._anim_to = (0, 0)
        self._anim_time = 0.22
        # 上游地址按当前列宽单行省略（不折行）：只缓存上一次的 (原文, 宽度)。
        # _up_raw 必须先给初值：卡片首次布局时 up_val 的 <Configure> 可能早于
        # 第一次状态刷新，缺初值会在回调里抛 AttributeError（gui-error.log）。
        self._up_raw = "—"
        self._up_key = None
        # 只监听**顶层窗口**的几何变化：最大化/还原/拖拽时 DWM 会派发一串
        # <Configure>，尾沿防抖把它们合并成窗口落定后的一次结算。不再监听
        # canvas/body 的 <Configure> —— 卡片异步重排/滚动条显隐也会派发那些事件，
        # 会在还原动画中途触发一次"半程"结算，造成用户看到的高度二次跳变。
        # 内容自身长高（状态句换行、表格/占位切换）由 _apply / _set_info 主动排程。
        self.app.bind("<Configure>", self._fit_chart, add="+")
        # 视口（滚动画布）尺寸变化本身就是最可靠的触发：窗口最大化/还原时
        # 顶层 Configure 可能早于布局传播到达，这里在画布真正改尺寸时再合并一拍。
        self.scroll.canvas.bind("<Configure>", self._fit_chart, add="+")

        # ---- 实时信息（v6：挪到实时流量下面）----
        # 两处改动：① 不再用副标题解释「每条腿是什么」，那几句话只占版面；
        # ② 列表做成固定高度的滚动容器 —— 一页网站几十个域名，行数一多卡片
        # 就往上顶，把曲线挤走；固定高度 + 鼠标悬停可滚，信息还在，版面不动。
        self._INFO_MIN = U.sp(self._INFO_MIN_PX)
        self._INFO_MAX = U.sp(self._INFO_MAX_PX)
        self._CHART_MIN = U.sp(self._CHART_MIN_PX)

        log_card = Card(page, pad=8)
        log_card.pack(fill="x")
        self._card_log = log_card
        # 标题与统计胶囊同一行：胶囊原来独占一行（26px + 间距），把这块高度
        # 还给表格之后，同样窗口下多出一行半的站点。
        head = tk.Frame(log_card.body, bg=T.CARD)
        head.pack(fill="x")
        tk.Label(head, text="实时信息", bg=T.CARD, fg=T.TEXT, font=ui(11, "bold"),
                 anchor="w").pack(side="left")
        self.leg_pill = Pill(head, "读取中", T.TEXT_3, T.FILL, bg=T.CARD)
        self.leg_pill.pack(side="right")
        tk.Frame(log_card.body, bg=T.CARD, height=U.sp(5)).pack(fill="x")

        # v10：表格（表头 + 七列）。列宽按视口现算，站点名不再被切成半截。
        # 关键：表格与占位提示共用同一个**固定高度**容器（高度由 _info_h
        # 决定）。以前占位时把表格 pack_forget、有数据再 pack 回来，日志卡
        # 高度会突变并触发整页重排 —— 启动后异步结果一到，曲线/列表就跳一下。
        # 现在占位提示用 place 覆盖在表格上方，切换只换内容、不改几何。
        self.info_box = tk.Frame(log_card.body, bg=T.CARD)
        self.info_box.pack(fill="x")
        self.info_box.pack_propagate(False)
        self.info_table = InfoTable(self.info_box, bg=T.CARD)
        self.info_table.pack(fill="both", expand=True)
        self.info_note = tk.Label(self.info_box, text="", bg=T.CARD,
                                  fg=T.TEXT_3, font=ui(9), anchor="w",
                                  justify="left", wraplength=U.sp(760))
        self.info_scroll = self.info_table.scroll
        self._info_head_h = U.sp(InfoTable.HEAD_H) + 1
        self._info_h = self._INFO_MIN      # 初始先按 4 行，settle_initial 只做微调
        self.info_scroll.canvas.configure(height=self._info_h)
        self.info_box.configure(height=self._info_h + self._info_head_h)
        self.info_note.configure(text="（正在读取实时信息…）")
        self.info_note.place(x=0, y=0, relwidth=1, relheight=1)
        self.info_note.lift()
        self._last_status = 0.0
        self._status_busy = False
        self._status_gen = 0
        self._qa_ready = True

    # 纵向空间分配的三条边界（**物理**像素，在 __init__ 里按当前 DPI 算）。
    #
    # 为什么必须放进 __init__：写成类属性时，`U.sp()` 在**导入那一刻**就执行了，
    # 而 init_scale() 要到建界面前才调用 —— 于是 150% 缩放下这三条边界仍是
    # 96dpi 的数值，视口被 DPI 放大、预算没有，实时信息只剩三行。这是 v10
    # 量出来的既有缺陷，顺手一起修了。
    _INFO_MIN_PX = 80       # 4 行（ROW_H=20）：再小就只剩半截行了
    _INFO_MAX_PX = 200      # 10 行（ROW_H=20）
    _CHART_MIN_PX = 64

    def _fit_chart(self, event=None) -> None:
        """窗口/内容高度变了：合并排程、下一拍立即结算（不泵事件、不延迟动画）。

        历史坑：最早在回调里 update_idletasks 改来改去把主线程卡死；上一版改成
        120ms 尾沿防抖 + 两次采样 + 220ms 过渡动画，不卡了，但窗口（尤其启动 /
        最大化 / 还原）出现后要等 0.4~1s 内容才「跳」到位，观感就是组件跳动。
        现在：
        1. 回调里绝不泵事件、绝不量尺寸，只登记并排一个 1ms 的 after（连续
           Configure 合并成一拍，after_cancel 重置计时）；
        2. _fit_run 只读几何、一次写回目标高度；
        3. 写回后下一拍复核收敛（换行 / 卡片高度异步回写时兜底），不做任何
           「先旧高度显示、再慢慢长到新高度」的延迟动画 —— 内容与窗口同帧到位。
        """
        if getattr(self.app, "_closing", False):
            return
        # Tk 的 bindtags 会把所有子控件的 <Configure> 都冒泡到顶层绑定上，
        # 这里只认顶层窗口与滚动画布（视口）自身的事件；内容变化由 _apply 主动调用。
        if event is not None:
            w = getattr(event, "widget", None)
            if w is not self.app and w is not getattr(self, "scroll", None).canvas:
                return
        self._fit_dirty = True
        if self._fit_job is not None:
            try:
                self.after_cancel(self._fit_job)
            except (tk.TclError, ValueError):
                pass
            self._fit_job = None
        try:
            self._fit_job = self.after(1, self._fit_run)
        except tk.TclError:
            self._fit_job = None

    def _fit_run(self) -> None:
        """结算：按视口高度算曲线 / 列表目标高度并立即落定（同帧完成）。"""
        self._fit_job = None
        try:
            if getattr(self.app, "_closing", False) or not self.chart.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            # 视口高度一律以 scroll canvas 的实际高度为准。
            viewport = self.scroll.canvas.winfo_height()
            if viewport <= 20:
                return
            chart_now = int(self.chart.winfo_reqheight())
            info_now = int(self.info_scroll.canvas.winfo_reqheight())
            # 流量卡 / 日志卡里除曲线、列表之外的固定开销：第一次量准后缓存。
            # 不能每次用 (卡片need - 当前高度) 现算 —— 改完高度后 body 的
            # reqheight 要到下一轮 idle 才更新，中间那一拍会算出负数偏差，
            # 导致最大化/还原时高度先冲过头再弹回来（实测 306→682→306）。
            if self._traffic_overhead is None:
                self._traffic_overhead = max(
                    0, self._card_traffic.need_height() - chart_now)
            if self._log_overhead is None:
                self._log_overhead = max(
                    0, self._card_log.need_height() - info_now)
            # 固定开销 = 状态卡 + 快捷访问 + 流量卡固定部分 + 日志卡固定部分 + 卡间距。
            fixed = (self._card_status.need_height()
                     + self._card_quick.need_height()
                     + self._traffic_overhead
                     + self._log_overhead
                     + 3 * U.sp(5))
            avail = viewport - fixed - U.sp(2)
            # 列表按整行分配（ROW_H 的整数倍），行数在 [4, 10]，图表拿余量
            # （不低于 CHART_MIN）。默认 1180×780 窗口下正好 4 整行。
            row_h = max(1, U.sp(InfoTable.ROW_H))
            lo_rows = max(1, int(round(self._INFO_MIN / row_h)))
            hi_rows = max(lo_rows, int(round(self._INFO_MAX / row_h)))
            rows = max(lo_rows, min(hi_rows, (avail - self._CHART_MIN) // row_h))
            info_want = rows * row_h
            chart_want = int(max(self._CHART_MIN, avail - info_want))
        except tk.TclError:
            return
        if (abs(chart_want - self._chart_h) <= 1
                and abs(info_want - self._info_h) <= 1):
            # 已到位（≤1px）：只补齐整数舍入，不再排程
            try:
                if info_want != self._info_h:
                    self._set_info_height(info_want)
                if chart_want != self._chart_h:
                    self._chart_h = chart_want
                    self.chart.configure(height=chart_want)
            except tk.TclError:
                pass
            self._fit_dirty = False
            self._fit_pass = 0
            return
        self._start_fit_anim(chart_want, info_want)
        # 写回高度可能让卡片 / 换行重排一拍：下一拍复核一次（仍不延迟、无动画）
        if self._fit_pass < 2:
            self._fit_pass += 1
            try:
                # 复核要等 Tk 把这次高度写回引起的重排跑完（idle），
                # 不能再用 1ms 定时器抢在几何传播之前。
                self._fit_job = self.after_idle(self._fit_run)
            except tk.TclError:
                self._fit_job = None
        else:
            self._fit_pass = 0

    def _set_info_height(self, px: int) -> None:
        """设置实时信息列表高度（同步撑住固定高度的日志卡内容区）。"""
        px = int(px)
        self._info_h = px
        self.info_scroll.canvas.configure(height=px)
        self.info_box.configure(height=px + self._info_head_h)

    def _start_fit_anim(self, chart_to: int, info_to: int) -> None:
        """把曲线 / 列表高度落到目标值（函数名沿用旧接口）。

        不再做 220ms 过渡动画：窗口缩放 / 最大化 / 还原时，「先显示旧高度、
        再慢慢长到新高度」的动画正是用户看到的内容跳动。这里直接写最终高度，
        只冻结外层滚动条显隐一拍，避免中间帧闪一下滚动条。
        """
        if getattr(self.app, "_closing", False):
            return
        chart_to, info_to = int(chart_to), int(info_to)
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except (tk.TclError, ValueError):
                pass
            self._anim_job = None
        try:
            self.scroll.hold_bar(True)
        except (tk.TclError, AttributeError):
            pass
        try:
            if chart_to != self._chart_h:
                self._chart_h = chart_to
                self.chart.configure(height=chart_to)
            if info_to != self._info_h:
                self._set_info_height(info_to)
        except tk.TclError:
            return
        self._fit_dirty = False
        try:
            self._anim_job = self.after(0, self._anim_step)
        except tk.TclError:
            self._anim_job = None

    def _anim_step(self) -> None:
        """高度落定后的收尾：解冻滚动条显隐。"""
        self._anim_job = None
        try:
            self.scroll.hold_bar(False)
        except (tk.TclError, AttributeError):
            pass

    def prefetch_status(self) -> None:
        """首屏显形前同步取一次运行状态（collect_status 为纯读，约 30ms）。

        避免窗口先露出「正在读取…」再跳成真实状态（状态句换行还会改状态卡
        高度）。失败时静默退回 on_show 里的异步刷新。
        """
        if getattr(self, "_prefetched", False):
            return
        self._prefetched = True
        try:
            import ecat_control
            ecat_control.ROOT = P.root
            ecat_control.RUN = P.run
            ecat_control.CFG = P.cfg
            st = ecat_control.collect_status()
        except Exception:  # noqa: BLE001
            return
        if st:
            self.state = st
            try:
                self._apply()
            except tk.TclError:
                pass

    def settle_status(self) -> None:
        """同步解析一次日志尾并填表（纯数据，可在窗口尚未显示时调用）。"""
        try:
            self._status_gen = getattr(self, "_status_gen", 0) + 1
            self._status_busy = False
            res = self._parse_status()
            self._apply_status(res)
            self._last_status = time.time()
        except Exception:  # noqa: BLE001
            pass

    def settle_initial(self, refresh_status: bool = True) -> bool:
        """窗口仍透明时把首屏最终布局一次算准（曲线 / 列表高度、信息表格）。

        返回高度是否发生了变化（调用方据此决定要不要再补一次 update_idletasks）。
        """
        for attr in ("_fit_job", "_anim_job"):
            jid = getattr(self, attr, None)
            if jid is not None:
                try:
                    self.after_cancel(jid)
                except (tk.TclError, ValueError):
                    pass
                setattr(self, attr, None)
        self._fit_pass = 0
        self._fit_dirty = False
        # 同步解析一次日志尾（10~30ms），把「实时信息」直接填成表格而不是先
        # 显示占位句；之前启动的后台解析结果作废。
        if refresh_status:
            self.settle_status()
        before = (self._chart_h, self._info_h)
        # 连续两次：第一次按已传播的几何落定，第二次兜底卡片 / 换行回写差值
        for _ in range(2):
            try:
                self._fit_run()
            except tk.TclError:
                break
        jid = getattr(self, "_fit_job", None)
        if jid is not None:
            try:
                self.after_cancel(jid)
            except (tk.TclError, ValueError):
                pass
            self._fit_job = None
        try:
            self.scroll.hold_bar(False)
        except (tk.TclError, AttributeError):
            pass
        return (self._chart_h, self._info_h) != before

    def on_show(self) -> None:
        self.refresh()
        self._render_traffic()
        self._rebuild_quick(False)
        # 切回总览立刻拉取一次实时信息，不等下一轮 0.8s 轮询
        self._load_status()
        if self._tick is None:
            self._tick = self.after(1000, self._tick_traffic)

    # ---------- 实时流量 ----------

    def _on_metric(self) -> None:
        self._metric = self.seg_metric.get()
        self._render_traffic()

    def _on_window(self) -> None:
        try:
            self._window = int(self.seg_window.get())
        except (TypeError, ValueError):
            self._window = 60
        self._render_traffic()

    def _tick_traffic(self) -> None:
        self._tick = self.after(1000, self._tick_traffic)
        # 页面现在是常驻的（不 unmap），所以不能再用 winfo_ismapped 判断可见性；
        # 换成"当前页是不是总览"，否则后台每秒都会解析 17KB 的 traffic.json
        # 并重绘 600 个点（单次 80ms），白白烧 CPU。
        if self.app.current != "dash":
            return
        self._render_traffic()
        if time.time() - getattr(self, "_last_status", 0.0) >= 0.8:
            self._load_status()

    def _render_traffic(self) -> None:
        now = time.time()
        # 代理每秒都在 os.replace 这个文件，读的一瞬间可能正好撞上（杀毒软件
        # 也会短暂持有句柄）。读失败就沿用上一帧，不要把"读不到"画成"没在跑"。
        data = ecat_traffic.load(str(P.user_dir / "traffic.json"))
        if data is not None:
            self._last_data, self._last_ok = data, now
        elif self._last_data is not None and now - self._last_ok < 3.5:
            data = self._last_data
        series: list = (data.get("series") if data else None) or []
        interval = float(data.get("interval") or 1.0) if data else 1.0
        last_ts = float(series[-1][0]) if series else 0.0
        # 代理退出后文件会留在原地。最后一帧超过 3.5 秒没更新就认为"没在跑"，
        # 否则曲线会停在最后一格，看起来像"卡住了的实时数据"。
        live = bool(series) and (now - last_ts) <= max(3.5, interval * 3)

        # 每秒一次的重绘只在新数据/新视图需要时才做：服务没开、或代理这秒
        # 没写新样本时（traffic.json 是原地替换的），上一秒画好的画面原样作数。
        # 实测每帧 delete("all") + 重建曲线 8~10ms，空转时的每秒重画纯属白烧。
        sig = (live, self._metric, self._window, last_ts, len(series))
        if sig == getattr(self, "_traffic_sig", None):
            return
        self._traffic_sig = sig

        if not live:
            self.chart.draw([], self._window)
            self.chart.set_empty_text("服务未运行，暂无实时数据")
            self._set_legend([("服务未运行", T.TEXT_3)])
            self._update_tiles(None, "服务未运行")
            return
        self.chart.set_empty_text("这一时段还没有样本")

        win = float(self._window)
        take = [s for s in series if last_ts - float(s[0]) < win]
        n = max(2, int(round(win / interval)) + 1)
        take = take[-n:]
        # Canvas 每秒 delete/create 几百个 item 是肉眼不易察觉、但真实存在的
        # 卡顿源（切页、输入框都会跟着顿一下）。图上最多 800px，140 个点已经
        # 密到无法分辨，等距抽稀、保留首尾，曲线形状完全不变。
        if len(take) > 140:
            step = len(take) / 140
            take = [take[min(len(take) - 1, int(i * step))] for i in range(140)]
        cols: dict[str, list] = {"up": [], "down": [], "lat": [], "conn": []}
        for smp in take:
            # 采样格式是我们自己写的 5 元组；万一读到别的版本（字段少了），
            # 宁可少画一条线，也不要在这里抛异常把整页刷不出来。
            if len(smp) < 4:
                continue
            cols["up"].append(float(smp[1]))
            cols["down"].append(float(smp[2]))
            cols["conn"].append(float(smp[3]))
            lat = smp[4] if len(smp) > 4 else None
            cols["lat"].append(None if lat is None else float(lat))
        if not cols["down"]:
            self.chart.draw([], win)
            self.chart.set_empty_text("这一时段还没有样本")
            self._set_legend([("等待数据", T.TEXT_3)])
            self._update_tiles(None, "等待数据")
            return

        self._update_tiles(cols)

        if self._metric == "lat":
            vals = cols["lat"]
            seen = [v for v in vals if v is not None]
            if not seen:
                self.chart.draw([], win)
                self.chart.set_empty_text("暂时没有可测的请求")
                self._set_legend([("等待数据", T.TEXT_3)])
                return
            self.chart.set_fmt(fmt_ms)
            self.chart.draw([("首包 p50", LAT_COLOR, vals, True)], win,
                            scale=1, mid_label=True)
            self._set_legend([(f"首包 p50　{fmt_ms(seen[-1])}", LAT_COLOR),
                              (f"最低 {fmt_ms(min(seen))}　最高 {fmt_ms(max(seen))}",
                               T.TEXT_3)])
            return

        if self._metric == "conn":
            self.chart.set_fmt(fmt_int)
            self.chart.draw([("活跃连接", CONN_COLOR, cols["conn"], True)], win,
                            scale=1, mid_label=False)
            peak = max(cols["conn"]) if cols["conn"] else 0
            self._set_legend([(f"活跃连接　{int(cols['conn'][-1])} 条", CONN_COLOR),
                              (f"峰值 {int(peak)} 条", T.TEXT_3)])
            return

        self.chart.set_fmt(fmt_rate)
        self.chart.draw([("下行", T.ACCENT, cols["down"], True),
                         ("上行", UP_COLOR, cols["up"], True)], win, scale=1024,
                        mid_label=False)
        peak = max(cols["down"] + cols["up"]) if cols["down"] else 0
        self._set_legend([(f"↓ 下行　{fmt_rate(cols['down'][-1])}", T.ACCENT),
                          (f"↑ 上行　{fmt_rate(cols['up'][-1])}", UP_COLOR),
                          (f"峰值 {fmt_rate(peak)}", T.TEXT_3)])

    def _set_legend(self, items: list[tuple[str, str]]) -> None:
        for i, lb in enumerate(self._lg):
            if i < len(items):
                text, color = items[i]
                lb.configure(text=text, fg=color)
            else:
                lb.configure(text="")

    # ---------- 仪表盘 / 快捷开关 ----------

    def _update_tiles(self, cols: dict | None, empty: str = "等待数据") -> None:
        """把四块仪表盘填上最新值（下行 / 上行 / 首包延迟 / 活跃连接）。

        数据与曲线同源（已经按当前时间窗抽稀过的 cols），每帧只做几次
        取最大/取末值与字符串格式化；值没变时 StatTile.set 直接返回。
        """
        tiles = getattr(self, "tiles", None)
        if not tiles:
            return
        if not cols or not cols.get("down"):
            for t in tiles.values():
                t.set("—", empty, [])
            return
        down, up = cols["down"], cols["up"]
        conn, lat = cols["conn"], cols["lat"]
        try:
            tiles["down"].set(fmt_rate(down[-1]),
                              f"峰值 {fmt_rate(max(down))}", down)
            tiles["up"].set(fmt_rate(up[-1]),
                            f"峰值 {fmt_rate(max(up))}", up)
            seen = [v for v in lat if v is not None]
            if seen:
                tiles["lat"].set(fmt_ms(seen[-1]),
                                 f"最低 {fmt_ms(min(seen))} · 最高 {fmt_ms(max(seen))}",
                                 lat)
            else:
                tiles["lat"].set("—", "暂无延迟样本", [])
            cv = [int(c) for c in conn]
            if cv:
                tiles["conn"].set(f"{cv[-1]} 条", f"峰值 {max(cv)} 条", cv)
            else:
                tiles["conn"].set("—", "暂无连接样本", [])
        except (tk.TclError, ValueError, TypeError, KeyError):
            pass

    def _make_acl_link(self, parent: tk.Frame, key: str, title: str,
                       icon_name: str, section: str) -> None:
        """访问控制快捷入口：圆角小卡（图标 + 名称 + 状态徽标），整块可点。"""
        item = AclShortcut(parent, title, icon_name,
                           command=lambda s=section: self._open_acl(s))
        item.pack(side="left")
        self._acl_items[key] = item

    def _make_acl_sep(self, parent: tk.Frame) -> None:
        """三项之间的黑色短竖线（Canvas 画，宽度至少 1px，居中留白）。"""
        h = max(8, int(round(28 * U.S)))
        c = tk.Canvas(parent, width=max(7, int(round(7 * U.S))), height=h,
                      bg=T.CARD, highlightthickness=0, bd=0)
        cx = max(7, int(round(7 * U.S))) / 2.0
        y1, y2 = h * 0.28, h * 0.72
        c.create_line(cx, y1, cx, y2, fill=T.TEXT,
                      width=max(1, int(round(1.3 * U.S))))
        c.pack(side="left")

    def _open_acl(self, section: str) -> None:
        """跳到「访问控制」并滚到对应卡片（launcher = 单应用启动脚本页签）。"""
        self.app.show("acl")
        page = self.app.pages.get("acl")
        if page is not None and hasattr(page, "focus_section"):
            page.focus_section(section)

    # ---------- 快捷访问 ----------

    def _make_qa_panel(self, parent: tk.Frame, col: int, title: str,
                       glyph_name: str, hint: str, padx: tuple,
                       glyph_color: str = T.TEXT_2) -> dict:
        """快捷访问的一栏容器：圆角浅灰底 + 标题行（图标 + 名称 + 操作提示）"""
        card = Card(parent, pad=3, radius=11, bg=QA_PANEL_BG,
                    line=QA_PANEL_LINE, flat=True)
        card.grid(row=0, column=col, sticky="nsew", padx=padx)
        body = card.body
        head = tk.Frame(body, bg=QA_PANEL_BG)
        head.pack(fill="x", padx=2)
        Glyph(head, glyph_name, size=12, color=glyph_color,
              bg=QA_PANEL_BG).pack(side="left")
        tk.Label(head, text=title, bg=QA_PANEL_BG, fg=T.TEXT,
                 font=ui(9), anchor="w").pack(side="left", padx=(5, 0))
        tk.Label(head, text=hint, bg=QA_PANEL_BG, fg=T.TEXT_3, font=ui(8),
                 anchor="e").pack(side="right", pady=(1, 0))
        row = tk.Frame(body, bg=QA_PANEL_BG)
        row.pack(pady=(1, 0))
        info = {"card": card, "body": body, "row": row}
        body.bind("<Configure>",
                  lambda _e, _i=info: self._layout_qa_rows(), add="+")
        return info

    def _layout_qa_rows(self) -> None:
        """按栏宽重算每格宽度：默认宽裕（80px 格），窄窗口自动收紧不溢出。"""
        for idx, attr in enumerate(("_qa_left", "_qa_right")):
            info = getattr(self, attr, None)
            if info is None:
                continue
            try:
                tiles = self._qa_tiles[idx]
            except (AttributeError, IndexError):
                continue
            if not tiles:
                continue
            try:
                avail = int(info["body"].winfo_width())
            except (tk.TclError, KeyError):
                continue
            if avail <= 4:
                continue
            s = float(U.S)
            n = len(tiles)
            gap = U.sp(QA_TILE_GAP)
            total_gap = gap * (n - 1)
            cell = int((avail - total_gap) // max(1, n))
            cell = max(int(round(44 * s)),
                       min(int(round(QuickTile.MAX_W * s)), cell))
            for t in tiles:
                try:
                    t.set_width_px(cell)
                except tk.TclError:
                    pass

    def _rebuild_quick(self, force: bool = False) -> None:
        left = getattr(self, "_qa_left", None)
        right = getattr(self, "_qa_right", None)
        if left is None or right is None:
            return
        try:
            if not left["row"].winfo_exists() or not right["row"].winfo_exists():
                return
            launchers = app_launcher.list_launchers()
        except (tk.TclError, OSError, KeyError):
            launchers = []
        sig = tuple(
            (str(l["script"]), l["name"], l["target"], _mtime(l["script"]),
             _mtime(app_launcher.custom_icon_path(l["script"])))
            for l in launchers)
        if not force and sig == self._qa_sig:
            return
        self._qa_sig = sig
        try:
            for info in (left, right):
                for ch in info["row"].winfo_children():
                    ch.destroy()
        except (tk.TclError, KeyError):
            return
        self._qa_photos = []
        site_tiles: list[QuickTile] = []
        for key, label, url in QUICK_SITES:
            site_tiles.append(QuickTile(
                left["row"], "site", label, key=key, bg=QA_PANEL_BG,
                command=lambda u=url: self._open_url(u),
                photos=self._qa_photos))
        app_tiles: list[QuickTile] = []
        shown, extra = launchers, []
        if len(launchers) > 4:
            shown, extra = launchers[:3], launchers[3:]
        for item in shown:
            app_tiles.append(QuickTile(
                right["row"], "app", item["name"], key=item["name"],
                bg=QA_PANEL_BG, icon_path=self._launcher_icon(item),
                command=lambda d=item: self._launch_app(d),
                menu=lambda e, d=item: self._quick_menu(e, d),
                photos=self._qa_photos))
        if extra:
            app_tiles.append(QuickTile(
                right["row"], "more", f"更多 {len(extra)}", key="more",
                bg=QA_PANEL_BG,
                command=lambda e=extra, s=shown: self._more_apps_menu(e, s),
                photos=self._qa_photos))
        app_tiles.append(QuickTile(
            right["row"], "add", "添加应用", key="add", bg=QA_PANEL_BG,
            command=self._open_add_launcher))
        self._qa_tiles = [site_tiles, app_tiles]
        try:
            for i, tile in enumerate(site_tiles):
                tile.pack(side="left",
                          padx=(0, 0 if i == len(site_tiles) - 1
                                else QA_TILE_GAP))
            for i, tile in enumerate(app_tiles):
                tile.pack(side="left",
                          padx=(0, 0 if i == len(app_tiles) - 1
                                else QA_TILE_GAP))
        except tk.TclError:
            return
        self._layout_qa_rows()
        if self._qa_ready:
            self._fit_chart()

    def _more_apps_menu(self, extra: list, shown: list) -> None:
        """「更多」瓦片：列出超出栏宽的启动脚本，点击直接启动。"""
        menu = tk.Menu(self, tearoff=0)
        for item in list(shown) + list(extra):
            menu.add_command(label=f"启动 {item['name']}",
                             command=lambda d=item: self._launch_app(d))
        menu.add_separator()
        menu.add_command(label="管理全部应用…",
                         command=lambda: self._open_acl("launcher"))
        try:
            menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _launcher_icon(self, item: dict):
        """启动脚本的图标：自定义图标优先，其次从目标 exe 提取原生图标。"""
        try:
            cp = app_launcher.custom_icon_path(item["script"])
            if cp.is_file():
                return cp
        except OSError:
            pass
        try:
            return app_icons.cached_exe_icon(item.get("target") or "")
        except Exception:  # noqa: BLE001
            return None

    def _open_url(self, url: str) -> None:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            messagebox.showwarning(APP_NAME, f"无法打开浏览器：\n{url}")

    def _launch_app(self, item: dict) -> None:
        """直接拉起启动脚本指向的 exe，并在子进程环境里注入本端口代理变量。

        不经过 cmd.exe：不闪黑框，也不受系统对批处理链路的策略限制；启动脚本
        本身仍保留，双击行为与这里等价。
        """
        target = item.get("target") or ""
        if not target or not os.path.isfile(target):
            messagebox.showwarning(
                APP_NAME,
                f"找不到程序：\n{target}\n\n请到「访问控制 → 单应用启动脚本」重新生成。")
            return
        port = 0
        try:
            port = int(self.state.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not port:
            try:
                addr = str(read_cfg_safe().get("listen") or "")
                port = int(addr.rsplit(":", 1)[1])
            except (ValueError, IndexError, AttributeError):
                port = 18888
        env = os.environ.copy()
        proxy = f"http://127.0.0.1:{port}"
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[k] = proxy
        try:
            np = env_proxy.no_proxy_value()
        except Exception:  # noqa: BLE001
            np = "localhost,127.0.0.1,::1"
        for k in ("NO_PROXY", "no_proxy"):
            env[k] = np
        try:
            subprocess.Popen([target], env=env,
                             cwd=os.path.dirname(target) or None,
                             close_fds=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"启动失败：{exc}")

    def _open_add_launcher(self) -> None:
        self._open_acl("launcher")

    def _quick_menu(self, event, item: dict) -> None:
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="更换图标…",
                         command=lambda: self._change_app_icon(item))
        menu.add_command(label="恢复默认图标",
                         command=lambda: self._reset_app_icon(item))
        menu.add_separator()
        menu.add_command(label="打开启动脚本位置",
                         command=lambda: self._open_script_folder(item))
        menu.add_command(label="删除",
                         command=lambda: self._delete_launcher(item))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _change_app_icon(self, item: dict) -> None:
        path = filedialog.askopenfilename(
            title="选择图标（PNG / ICO / EXE）",
            filetypes=[("图标或程序", "*.png *.ico *.exe"), ("PNG 图片", "*.png"),
                       ("图标文件", "*.ico"), ("程序", "*.exe"),
                       ("所有文件", "*.*")], parent=self)
        if not path:
            return
        data = None
        if path.lower().endswith(".png"):
            try:
                raw = Path(path).read_bytes()
                if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    data = raw
            except OSError:
                data = None
        if data is None:
            data = app_icons.icon_png(path)
        if not data:
            messagebox.showerror(APP_NAME, "无法读取该图标，请换一个 PNG / ICO / EXE 试试。")
            return
        try:
            app_launcher.set_custom_icon(item["script"], data)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"保存图标失败：{exc}")
            return
        self._rebuild_quick(True)

    def _reset_app_icon(self, item: dict) -> None:
        app_launcher.clear_custom_icon(item["script"])
        self._rebuild_quick(True)

    def _open_script_folder(self, item: dict) -> None:
        try:
            os.startfile(str(Path(item["script"]).parent))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def _delete_launcher(self, item: dict) -> None:
        """移除这个本机应用的启动脚本（只删脚本与自定义图标，不动目标程序）。"""
        name = item.get("name") or Path(item["script"]).stem
        if not messagebox.askyesno(
                APP_NAME,
                f"确定从快捷访问中删除「{name}」吗？\n\n"
                "只删除本软件生成的启动脚本与自定义图标，不会删除原程序。",
                parent=self):
            return
        try:
            ok = app_launcher.delete_launcher(item["script"])
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"删除失败：{exc}")
            return
        if not ok:
            messagebox.showwarning(APP_NAME, "找不到该启动脚本，可能已被删除。")
        self._rebuild_quick(True)

    # ---------- 状态 ----------

    def refresh(self) -> None:
        """刷新状态：直调 collect_status（约 30ms），不再启子进程（约 3s）。"""
        if self._polling:
            return
        self._polling = True

        def done(_rc: int) -> None:
            self._polling = False

        def data(st: dict) -> None:
            self.state = st
            self._apply()

        self.app.status(on_data=data, on_done=done)

    def _apply(self) -> None:
        st = self.state
        state = st.get("state", "unconfigured")
        self._state_name = state
        mapping = {
            "running": ("运行中", T.GREEN, T.GREEN_SOFT,
                        "浏览器应可直接访问境外站点；关闭本窗口不影响服务。"),
            "stopped": ("未运行", T.ORANGE, T.ORANGE_SOFT,
                        "配置已就绪，点击「启动」即可。"),
            "unconfigured": ("尚未安装", T.RED, T.RED_SOFT,
                             "请先到「安装向导」完成配置。"),
        }
        text, color, soft, sub = mapping.get(state, ("未知", T.TEXT_2, T.FILL, ""))

        if state == "running" and st.get("proxy_owner") == "port_only":
            sub = "端口在监听，但本目录没有对应进程 —— 可能启动了另一份安装。"
            color, soft = T.ORANGE, T.ORANGE_SOFT
        if st.get("foreign_listener") and state != "running":
            sub += f" 注意：{st.get('host')}:{st.get('port')} 被其他程序占用。"

        # 胶囊只说「系统代理有没有被本软件接管」，大标题说「进程在不在跑」——
        # 两处信息互补；都写"运行中"是重复，也浪费了这个位置。
        # 注意先判未配置：此时系统代理可能是别的东西在管，不能说"已接管"。
        if state == "unconfigured":
            self.pill.set("尚未配置", T.RED, T.RED_SOFT)
        elif st.get("proxy_ours"):
            self.pill.set("系统代理已接管", T.GREEN, T.GREEN_SOFT)
        else:
            # 这颗胶囊是**警示**，不分运行与否一律琥珀：它说的是"现在你的流量
            # 没有经过本软件"，用户随时点开窗口都该一眼看见这件事。
            # （下面两个状态槽是按"该不该"判的，二者刻意不同 —— 槽说的是部件
            # 状态，胶囊说的是当前实际生效的接管情况。）
            self.pill.set("系统代理未接管", T.ORANGE, T.ORANGE_SOFT)
        # 说明句跟着「此刻真实会发生什么」写：运行中但代理没被接管时不能还说
        # "可直接访问境外站点"；关窗行为也按当前开关（退出停服 / 留后台）说清。
        if state == "running" and st.get("proxy_owner") != "port_only":
            if not st.get("proxy_ours"):
                sub = "进程在运行，但系统代理没有指向本软件 —— 浏览器流量目前不经过隧道。"
            elif self.app.keep_on_close:
                sub = "浏览器应可直接访问境外站点；关闭本窗口后隧道继续在后台加速。"
            else:
                sub = "浏览器应可直接访问境外站点；关闭窗口会停止服务并还原系统代理。"
        # 大标题保持深色（Apple 的标题不用状态色），状态色只出现在胶囊与侧栏点上
        self.headline.configure(text=text, fg=T.TEXT)
        self.subline.configure(text=sub)

        self.v_version.set(st.get("version", "—"))
        self._set_upstream(st.get("upstream") or "")
        # 值只留地址，状态放进单独的两个字 —— 这样状态能单独上色，
        # 而地址仍然是正文黑（主要信息不被小字抢走）。
        host, port = st.get("host"), st.get("port")
        self.v_port.set(f"{host}:{port}" if host and port else "—")
        listening = bool(st.get("listening"))
        self.s_port.set("监听中" if listening else "未监听")
        # 进程该在跑却没在听 = 真问题（Apple 橙）；没在跑时"未监听"属正常（灰）。
        self.t_port.set(T.TONE_OK if listening else
                        (T.TONE_WARN if state == "running" else T.TONE_IDLE))
        self.v_proxy.set(st.get("proxy_server") or "—")
        self.s_proxy.set("开" if st.get("proxy_enabled") else "关")
        # 已在跑但系统代理没被本软件接管 = 就是"打不开网页"的直接原因（橙）；
        # 没在跑时"关"是对的，不该报警（灰）。
        self.t_proxy.set(T.TONE_OK if st.get("proxy_ours") else
                         (T.TONE_WARN if state == "running" else T.TONE_IDLE))
        self.v_proc.set("、".join(f"{p['role']} {p['pid']}"
                                 for p in st.get("procs", [])) or "无")
        acl = st.get("access_control", "off")
        env_on = bool(st.get("env_proxy_on"))
        env_act = bool(st.get("env_proxy_active"))
        self._paint_acl_flag("strict", "on" if st.get("strict_egress") else "off")
        self._paint_acl_flag("allow", "on" if acl == "on" else "off")
        self._paint_acl_flag("env", "on" if (env_on and env_act) else
                             ("warn" if env_on else "off"))
        # 状态猫：运行中 = 绿猫迈步；未运行 = 橙猫端坐望你；未安装 / 故障 = 红猫蜷睡
        port_only = state == "running" and st.get("proxy_owner") == "port_only"
        foreign = bool(st.get("foreign_listener")) and state != "running"
        if state == "unconfigured" or port_only or foreign:
            self.cat.set("sleep", T.RED)
        elif state == "running":
            self.cat.set("walk", T.TONE_OK)
        elif state == "stopped":
            self.cat.set("sit", T.TONE_WARN)
        else:
            self.cat.set("sit", T.TONE_IDLE)

        ready = state != "unconfigured"
        self.btn_start.set_enabled(ready and state != "running")
        self.btn_stop.set_enabled(state == "running")
        self.btn_restart.set_enabled(ready)

        label, dot = {"running": ("运行中", T.GREEN),
                      "stopped": ("已停止", T.ORANGE),
                      "unconfigured": ("未安装", T.RED)}.get(state, ("未知", T.TEXT_3))
        self.app.set_status(label, dot, live=(state == "running"))
        # 状态句/脚注内容可能换行改变卡片高度：主动排一次重排（窗口几何没变时
        # 顶层 <Configure> 不会来，不能只靠它）。
        self._fit_chart()

    # ---------- 状态卡排版辅助 ----------

    def _paint_acl_flag(self, key: str, state: str) -> None:
        """访问控制快捷入口状态：启用 = 蓝色徽标 + 绿色「已启用」文字。"""
        entry = getattr(self, "_acl_items", {}).get(key)
        if not entry:
            return
        try:
            entry.set_state(state)
        except (tk.TclError, AttributeError):
            pass

    def _paint_state(self, idx: int, tone: str) -> None:
        """状态点与状态词用静音色；空串表示该项不展示状态（如尚未配置）。"""
        try:
            dot, word = self._state_dots[idx], self._state_words[idx]
            if tone:
                dot.configure(fg=tone)
                word.configure(fg=tone)
            else:
                dot.configure(fg=T.CARD)      # 与卡片同色 = 隐藏，不画假状态点
                word.configure(fg=T.TEXT_3)
        except (tk.TclError, IndexError):
            pass

    def _set_upstream(self, raw: str) -> None:
        raw = (raw or "").strip()
        self._up_raw = raw or "—"
        ok = bool(raw)
        self.s_up.set("已配置" if ok else "未配置")
        if ok:
            self.t_up.set(T.TONE_OK)
        elif getattr(self, "_state_name", "") == "running":
            self.t_up.set(T.TONE_WARN)
        else:
            self.t_up.set(T.TONE_IDLE)
        self._fit_upstream()

    @staticmethod
    def _wrap_url(raw: str, width: int) -> str:
        """（保留给旧调用/自检）单行省略：超宽时截断并加省略号，绝不折行。"""
        try:
            # 复用缓存字体（见 ecat_ui.font），不在热路径新建 Tk 字体句柄。
            f = U.font(mono(9))
        except tk.TclError:
            return raw
        if width <= 6 or f.measure(raw) <= width:
            return raw
        lo, hi = 0, len(raw)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(raw[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return (raw[:lo] + "…") if lo > 0 else "…"

    def _fit_upstream(self, _e=None) -> None:
        """上游地址单行显示：宽度变化时只做省略，不折行（不会把卡片撑高）。"""
        try:
            w = self.up_val.winfo_width()
            if _e is not None and getattr(_e, "width", 0):
                w = int(_e.width)
        except (tk.TclError, AttributeError):
            return
        if w <= 8:
            return
        w = max(40, w)
        key = (self._up_raw, w)
        if key == self._up_key:
            return
        try:
            text = self._wrap_url(self._up_raw, w - 2)
        except tk.TclError:
            return
        self._up_key = key
        try:
            self.up_val.configure(text=text)
        except tk.TclError:
            pass

    # 腿的中文名。用户只需要认这四种："没经过软件"和"经软件的四条出口"。
    LEG_CN = {"direct": "本机直连", "edge": "Worker 直连",
              "landing": "自建落点", "proxy": "公用反代"}

    def _set_info(self, rows: list[tuple]) -> None:
        """填表 / 或者退成一句提示。

        rows 有两种形态：空数据时是 `[(提示语, 颜色)]`（两元组），有数据时是
        表格行（八元组，见 InfoTable.set_rows）。用元组长度区分，比传一个
        "是不是占位"的布尔参数更不容易在调用点写错。
        """
        if rows and len(rows[0]) == 8:
            # 有数据：收起占位提示，表格填进固定高度的容器（不改卡片高度）
            try:
                self.info_note.place_forget()
            except tk.TclError:
                pass
            self.info_table.set_rows(rows)
            return
        # 占位模式：用提示覆盖整个固定高度区域（不 pack_forget 表格，
        # 否则日志卡高度会突变并触发整页重排 —— 启动后异步结果到达时就跳一下）。
        text, color = (rows[0] if rows else ("（暂无连接信息）", T.TEXT_3))
        self.info_table.set_rows([])
        self.info_note.configure(text=text, fg=color)
        try:
            self.info_note.place(x=0, y=0, relwidth=1, relheight=1)
            self.info_note.lift()
        except tk.TclError:
            pass

    def _read_log_tail(self, limit: int = 260_000) -> str:
        """（薄封装）尾部读取，见模块级 read_log_tail。"""
        return read_log_tail(limit)

    def _load_status(self) -> None:
        """把客户端打的 `[status] host|kind|ok|ms|note|node` 翻译成人话。

        为什么不直接显示日志：日志里 90% 是路由判据与重试细节，用户看不懂也不需要看。
        他真正想知道的是"我刚才打开的那个站，到底从哪儿出去的、成没成"。

        解析放后台线程：高频轮询要读 260KB 日志尾部、解 UTF-8、切几千行、建
        dict —— 单次 10~30ms，放主线程就是每隔不到一秒卡一帧（悬停、滚动都跟着顿）。
        现在主线程只负责「把算好的行吐给控件」：后台结果经 app.q 回到 _drain。
        """
        self._last_status = time.time()
        if getattr(self, "_status_busy", False):
            return                              # 上一轮还在解析：跳过这一拍，不堆积
        self._status_busy = True
        gen = getattr(self, "_status_gen", 0) + 1
        self._status_gen = gen

        def work() -> None:
            try:
                res = self._parse_status()
            except Exception:  # noqa: BLE001
                res = ("err", [], "", 0)

            def apply() -> None:
                self._status_busy = False
                # 过期结果（已经有更新的一轮）或窗口正在关：丢弃
                if getattr(self, "_status_gen", 0) != gen:
                    return
                if getattr(self.app, "_closing", False):
                    return
                try:
                    self._apply_status(res)
                except tk.TclError:
                    pass

            try:
                self.app.q.put((apply, None))
            except Exception:  # noqa: BLE001
                self._status_busy = False

        threading.Thread(target=work, name="ecat-status-parse", daemon=True).start()

    def _parse_status(self) -> tuple:
        """（后台线程）读日志尾并归并成最近 24 个站点：纯数据，不碰任何控件。"""
        raw = self._read_log_tail()
        if not raw:
            return ("norun", [], "", 0)

        # 每行八段：host|kind|ok|ms|note|node|proc|path。proc/path 是 v1.0.3 修订
        # 追加的第 7/8 段（出站程序名与完整路径），老客户端只打前 5/6 段——
        # 缺了就当空字符串，界面显示「—」，不会报错也不会错位。
        rows: list[tuple[str, str, bool, int, str, str, str, str]] = []
        for line in raw.splitlines()[-4000:]:
            i = line.find("[status] ")
            if i < 0:
                continue
            body = line[i + len("[status] "):].strip()
            parts = body.split("|")
            if len(parts) < 4:
                continue
            host, kind, ok, ms = parts[0], parts[1], parts[2], parts[3]
            note = parts[4] if len(parts) > 4 else ""
            node = parts[5] if len(parts) > 5 else ""
            proc = parts[6] if len(parts) > 6 else ""
            path = parts[7] if len(parts) > 7 else ""
            try:
                # 用 float 兼容旧版小数毫秒；inf/nan 转 int 会抛 OverflowError，
                # 一并接住（损坏的日志行最多被跳过，不能让整张表一直空白）。
                ms_val = int(float(ms))
                if not (0 <= ms_val <= 86_400_000):
                    continue
                rows.append((host, kind, ok == "1", ms_val,
                             note, node, proc, path))
            except (ValueError, OverflowError):
                continue

        if not rows:
            return ("norows", [], "", 0)

        # 先把后台遥测 / 更新 / 证书类连接折叠掉：它们每秒都在新开连接，不折叠
        # 就会把用户刚访问的站点挤出列表。若当前确实只有后台连接（例如刚打开
        # 浏览器还没浏览），则原样展示，不让面板空着。
        real = [r for r in rows if not _is_background_host(r[0])]
        hidden = len(rows) - len(real)
        if real:
            rows = real
        else:
            hidden = 0

        # 同一站点只留最近一条；顺序为「最近一次连接在最上面」（视口只有几行，
        # 按首次出现排序会让刚打开的站点排到最后，看起来"实时信息不反应"）。
        latest: dict[str, tuple] = {}
        pos: dict[str, int] = {}
        for idx, r in enumerate(rows):
            latest[r[0]] = r
            pos[r[0]] = idx          # 越大的行号越新
        newest = sorted(pos, key=pos.__getitem__, reverse=True)[:24]

        lines: list[tuple] = []
        cnt: dict[str, int] = {}
        fails = 0
        for h in newest:
            host, kind, ok, ms, note, node, proc, path = latest[h]
            leg = self.LEG_CN.get(kind, kind)
            # v10：各列都不在这里截断——表格按像素预算做带省略号的截断。
            cost = f"{ms / 1000:.1f}s" if ms else "—"
            if not ok:
                cost = "—"
            lines.append((T.TONE_OK if ok else T.RED,
                          proc or "—",
                          path or "—",
                          host,
                          leg,
                          node or "—",
                          cost,
                          T.TEXT_2 if ok else T.RED))
            cnt[kind] = cnt.get(kind, 0) + 1
            if not ok:
                fails += 1

        # 一句话概览：最近这些连接里各条腿各占多少、有没有失败（失败数常驻）
        parts = [f"{self.LEG_CN.get(k, k)} {v}" for k, v in
                 sorted(cnt.items(), key=lambda kv: -kv[1])]
        text = ("最近 " + str(len(newest)) + " 个站点 · "
                + " · ".join(parts) + f" · 失败 {fails}")
        if hidden:
            text += f" · 已折叠 {hidden} 条后台连接"
        return ("ok", lines, text, fails)

    def _apply_status(self, res: tuple) -> None:
        """（主线程）把后台解析结果吐给控件。"""
        mode, lines, text, fails = res
        if mode == "norun":
            self._set_info([("（隧道未运行，暂无连接信息）", T.TEXT_3)])
            self.leg_pill.set("未运行", T.TEXT_3)
            return
        if mode == "norows":
            self._set_info([("还没有站点连接记录。打开一个网站，这里会实时显示它走的哪条腿。",
                            T.TEXT_3)])
            self.leg_pill.set("等待首个连接", T.TEXT_3)
            return
        if mode != "ok":
            return
        self._set_info(lines)
        self.leg_pill.set(text, T.RED if fails else T.GREEN)

    # ---------- 动作 ----------

    def do_start(self) -> None:
        self.headline.configure(text="正在启动…", fg=T.ACCENT)

        def done(rc: int) -> None:
            self.refresh()
            if rc != 0:
                messagebox.showwarning(APP_NAME, "启动未成功，请到「诊断维护」查看原因。")

        self.app.control(["start", "--bg"], on_done=done)

    def do_stop(self) -> None:
        self.headline.configure(text="正在停止…", fg=T.TEXT_2)
        self.app.control(["stop"], on_done=lambda _rc: self.refresh())

    def do_restart(self) -> None:
        self.headline.configure(text="正在重启…", fg=T.ACCENT)
        self.app.control(["restart", "--bg"], on_done=lambda _rc: self.refresh())


# ============================ 安装向导 ============================

# ============================ 安装向导：落点平台指引 ============================

# 第 5 步的五个平台与 landing_providers.KINDS 同序；这里只补安装阶段的
# 部署步骤与凭证权限建议。平台规则变化时与 docs/07、landing_providers.py 一起核对。
LANDING_TABS = (
    ("render", "Render"),
    ("cloady", "Cloady"),
    ("clawcloud", "ClawCloud"),
    ("oracle", "Oracle ARM"),
    ("vps", "VPS / 其它"),
)

LANDING_PLATFORM_META = {
    "render": "Render 免费实例：0.1 CPU / 512 MB · 15 分钟无流量休眠，访问时自动唤醒（约 20–40 秒）。",
    "cloady": "Cloady：0.5 vCPU / 1 GB · 每月 10 GB 流量、100 万请求、4 CPU 小时；"
              "7 天无流量暂停（客户端运行时会自动保活），超限停到月底。",
    "clawcloud": "ClawCloud Run：0.5 vCPU / 1 GB 约 $4/月，每月 $5 免费额度"
                 "（GitHub 账号需注册满 180 天）；不休眠，额度用完暂停、次月或充值恢复。",
    "oracle": "Oracle Cloud Always Free ARM：2 OCPU / 12 GB / 每月 10 TB 出站；"
              "永不休眠，7 天负载过低可能被回收；需绑卡做 $1 预授权（不扣费）。",
    "vps": "VPS / 其它：自备服务器（Python 3.10+）与域名；出口 IP 固定，"
           "不休眠，保活每 5 分钟一次。",
}

# 平台控制台 / 控制台入口（仅列有明确官方地址的；没有留空，不猜地址）
LANDING_PLATFORM_CONSOLE = {
    "render": (RENDER_LINK, "打开 Render API Keys"),
    "cloady": ("https://cloady.com", "打开 Cloady"),
    "clawcloud": ("", ""),
    "oracle": ("https://cloud.oracle.com", "打开 Oracle Cloud"),
    "vps": ("", ""),
}

# Render 落点的两个凭证建议：把「权限怎么选」写在明面上，避免照旧教程用
# 全权限 Key 或 Fine-grained Token（后者不能新建仓库）在部署时才失败。
_RENDER_KEY_TIPS = (
    ("Render API Key · 权限建议",
     "Account Settings → API Keys → Create API key：Workspace 选要部署落点的那个；"
     "权限至少勾 Services（Read & write，用于创建服务、写环境变量、触发部署），"
     "Workspaces 保持 Read。Key 只在创建时显示一次，部署完成后可撤销。"
     "只有提示 402 时才需先到 Billing 绑定付款方式（$0 验证，不扣费）。"),
    ("GitHub Token · 权限建议",
     "Settings → Developer settings → Tokens (classic)，只勾 repo 大类"
     "（Fine-grained Token 不能新建仓库）。它只用于创建私有仓库、存放落点代码，"
     "部署完成后可随时删除。"),
)

LANDING_MANUAL_STEPS: dict[str, tuple[str, ...]] = {
    "cloady": (
        "点下方「准备代码仓库」：向导用 GitHub Token 把 6 个落点文件推送到你的私有仓库"
        "（已有同名仓库则复用并更新）。",
        "打开 Cloady 并登录 → Deploy → 选择该仓库与 main 分支，构建方式选 Dockerfile。",
        "规格选 0.5 vCPU / 1 GB；免费额度区域选德国 EU1、美东 USE1 或美西 USW1"
        "（USW1 常排队，优先 USE1 / EU1；区域不决定是否需要绑卡）。",
        "环境变量新增 TUNNEL_TOKEN = 第 2 步的隧道令牌（点下方「复制令牌」），"
        "再加 PORT=3000（Cloady 容器固定监听 3000，漏设会 502）；健康检查路径填 /。",
        "部署完成后，复制面板给出的 https://…cloady.io 域名，填到下方「落点地址」并点「写入 Worker」。",
    ),
    "clawcloud": (
        "先确认 GitHub 账号注册已满 180 天（否则没有每月 $5 免费额度）。",
        "点下方「准备代码仓库」：向导用 GitHub Token 把 6 个落点文件推送到你的私有仓库"
        "（已有则复用更新）。",
        "到 ClawCloud Run 控制台新建应用，选择该仓库并用 Dockerfile 构建；"
        "规格选 0.5 vCPU / 1 GB。",
        "端口填 8080；环境变量填 TUNNEL_TOKEN = 第 2 步的隧道令牌（点下方「复制令牌」）；"
        "健康检查路径 /。",
        "分配域名后（形如 https://…clawcloudrun.com），填到下方「落点地址」并点「写入 Worker」。",
    ),
    "oracle": (
        "创建 Always Free 的 Ampere A1 实例（Ubuntu 22.04 或 24.04），记录公网 IPv4；"
        "安全组只放行 443 和 SSH。",
        "把安装包 dist\\自建落点 里的 tunnel_server.py、ws.py、aesgcm.py、"
        "target_policy.py、requirements.txt 传到 /opt/ecat，并执行 "
        "pip install -r requirements.txt。",
        "用 systemd 常驻 tunnel_server.py（--listen 127.0.0.1 --port 8443 "
        "--token 第 2 步的隧道令牌）；用 Caddy 或 nginx 监听 443 并终结 TLS，"
        "把 /tunnel2 反代到 127.0.0.1:8443。",
        "域名 A 记录指向实例公网 IP，先不要开 Cloudflare 代理（灰云直连）；"
        "证书可用 Let's Encrypt。",
        "把 https://你的域名 填到下方「落点地址」并点「写入 Worker」；"
        "完整命令见 docs/07 第 4.4 节。",
    ),
    "vps": (
        "准备一台带独立公网 IPv4 的服务器并安装 Python 3.10+；安全组放行 443 和 SSH，"
        "域名 A 记录指向服务器公网 IP。",
        "把安装包 dist\\自建落点 里的 tunnel_server.py、ws.py、aesgcm.py、"
        "target_policy.py、requirements.txt 传到 /opt/ecat，并执行 "
        "pip install -r requirements.txt。",
        "用 systemd 常驻 tunnel_server.py（--listen 127.0.0.1 --port 8443 "
        "--token 第 2 步的隧道令牌）；用 Caddy 或 nginx 监听 443 并终结 TLS，"
        "把 /tunnel2 反代到 127.0.0.1:8443。",
        "把 https://你的域名 填到下方「落点地址」并点「写入 Worker」；"
        "完整命令见 docs/07 第 4.5 节。",
    ),
}

LANDING_MANUAL_ADDR_HINT = {
    "cloady": "填平台分配的域名即可，例如 https://xxx.cloady.io；路径会自动补成 wss://…/tunnel2。",
    "clawcloud": "填平台分配的域名即可，例如 https://xxx.clawcloudrun.com；路径会自动补成 wss://…/tunnel2。",
    "oracle": "填已解析到实例公网 IP 的域名，例如 https://landing.example.com；路径会自动补成 wss://…/tunnel2。",
    "vps": "填已解析到服务器公网 IP 的域名，例如 https://landing.example.com；路径会自动补成 wss://…/tunnel2。",
}


def _wizard_step(parent: tk.Misc, num: int, text: str,
                 bg: str = T.CARD) -> None:
    """向导指引的编号条目：左列定宽序号，右列正文随卡片宽度折行。"""
    row = tk.Frame(parent, bg=bg)
    row.pack(fill="x", pady=(0, 6))
    tk.Label(row, text=f"{num}.", bg=bg, fg=T.TEXT_3, font=ui(9),
             width=2, anchor="nw").pack(side="left", anchor="n")
    holder = tk.Frame(row, bg=bg)
    holder.pack(side="left", fill="x", expand=True)
    lb = tk.Label(holder, text=text, bg=bg, fg=T.TEXT, font=ui(9),
                  anchor="w", justify="left", wraplength=U.sp(600))
    lb.pack(fill="x")
    autowrap(lb, holder, pad=2)


STEPS = ["环境", "令牌", "Cloudflare", "Worker", "落点（可选）", "完成"]


class WizardPage(tk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app
        self.step = 0
        self._prog = 0.0
        self.state: dict = {"port": 18888, "script_name": "edgecat",
                            "landing_name": "edgecat-landing", "autostart": True}
        self._step_busy = False
        # 第 6 步收尾状态：_finishing 表示 4 步链正在跑，_done 表示已跑完。
        # 两者分开，避免"完成后再点完成"既不重跑、又不给任何反馈。
        self._finishing = False
        self._done = False

        head = tk.Frame(self, bg=T.BG)
        head.pack(fill="x")
        tk.Label(head, text="安装向导", bg=T.BG, fg=T.TEXT,
                 font=ui(20, "bold"), anchor="w").pack(side="left")
        self.step_label = tk.Label(head, text="", bg=T.BG, fg=T.TEXT_3,
                                   font=ui(9))
        self.step_label.pack(side="right", pady=(10, 0))

        self.bar = tk.Canvas(self, height=72, bg=T.BG, highlightthickness=0)
        self.bar.pack(fill="x", pady=(10, 4))
        self.bar.bind("<Configure>", lambda _e: self._draw_bar())

        # 各步内容高矮不一（第 5 步落点最长），窗口矮一点底部就会被裁掉 ——
        # 用滚动容器兜住；内容装得下时滚动条自己隐藏，视觉上仍是整页。
        self._scroll = ScrollFrame(self)
        self._scroll.pack(fill="both", expand=True, pady=(6, 0))
        self.body = self._scroll.body

        nav = tk.Frame(self, bg=T.BG)
        nav.pack(fill="x", pady=(14, 0))
        self.btn_back = Button(nav, "上一步", self.prev, kind="secondary",
                               height=36, width=100)
        self.btn_back.pack(side="left")
        self.btn_next = Button(nav, "下一步", self.next, kind="primary",
                               height=36, width=108)
        self.btn_next.pack(side="right")

        self.frames = [
            self._step_env(), self._step_token(), self._step_cf(),
            self._step_deploy(), self._step_landing(), self._step_finish(),
        ]
        self._goto(0)

    # ---------- 步骤条 ----------

    def _draw_bar(self, prog: float | None = None) -> None:
        """顶部步骤条：圆点 + 连接线，进度线用动画延伸。"""
        cv = self.bar
        cv.delete("all")
        n = len(STEPS)
        w = max(cv.winfo_width(), 700)
        margin = 52
        span = (w - 2 * margin) / max(1, n - 1)
        y = 26
        p = self._prog if prog is None else prog

        for i in range(n - 1):
            x1 = margin + i * span + 13
            x2 = margin + (i + 1) * span - 13
            cv.create_line(x1, y, x2, y, fill="#e6e6eb", width=2)
            frac = max(0.0, min(1.0, p - i))
            if frac > 0:
                cv.create_line(x1, y, x1 + (x2 - x1) * frac, y,
                               fill=T.ACCENT, width=2)

        for i, name in enumerate(STEPS):
            x = margin + i * span
            done = i < self.step
            active = i == self.step
            r = 13 if active else 11
            if done or active:
                cv.create_oval(x - r, y - r, x + r, y + r,
                               fill=T.ACCENT, outline="", width=1)
                cv.create_text(x, y + 1, text="✓" if done else str(i + 1),
                               fill="#ffffff", font=ui(8, "bold"))
            else:
                cv.create_oval(x - r, y - r, x + r, y + r,
                               fill=T.CARD, outline="#dcdce1", width=1)
                cv.create_text(x, y + 1, text=str(i + 1),
                               fill=T.TEXT_3, font=ui(8))
            cv.create_text(x, y + 30, text=name,
                           fill=T.TEXT if active else T.TEXT_3,
                           font=ui(9, "bold" if active else "normal"))

    def _goto(self, idx: int) -> None:
        self.step = max(0, min(idx, len(self.frames) - 1))
        for f in self.frames:
            f.pack_forget()
        # 只 fill="x"：一旦 expand=True，步骤帧会被撑成"视口高度"，内容
        # 超出部分直接被裁掉，滚动容器也就永远看不到溢出（等于没装）。
        self.frames[self.step].pack(fill="x")
        try:
            self._scroll.canvas.yview_moveto(0)     # 换步回到顶部
        except (AttributeError, tk.TclError):
            pass

        self.step_label.configure(text=f"第 {self.step + 1} 步 / 共 {len(STEPS)} 步")
        self.btn_back.set_enabled(self.step > 0)
        self.btn_next.set_text(
            ("完成并进入总览" if self._done else "完成")
            if self.step == len(STEPS) - 1 else "下一步")

        start = self._prog
        target = float(self.step)

        def step(e: float, _r: float) -> None:
            self._prog = start + (target - start) * e
            self._draw_bar()

        U.animate(self.bar, 260, step, done=lambda: self._draw_bar(float(self.step)))

    def prev(self) -> None:
        if not self._step_busy:
            self._goto(self.step - 1)

    def next(self) -> None:
        if self._step_busy:
            return
        if self.step == 2 and not self.state.get("account"):
            messagebox.showinfo(APP_NAME, "请先完成 Cloudflare 令牌校验。")
            return
        if self.step == 3:
            # 地址可能来自自动部署（已回填输入框），也可能是手填的。
            # 判据必须看输入框本体，只看 state 会在部署成功后误报"还没部署"。
            worker = (self.upstream_var.get().strip()
                      or self.state.get("worker_url", "")).strip()
            if not worker:
                if not messagebox.askyesno(APP_NAME,
                                           "还没有部署 Worker（或未填写地址）。\n"
                                           "没有 Worker 时软件无法工作，确定继续？"):
                    return
            else:
                self.state["worker_url"] = worker
        if self.step == len(self.frames) - 1:
            # 右下「完成」按钮的语义是结束向导，不是重跑安装：
            # 跑完前点它要给明确反馈，跑完后点它直接回总览（有可见的页面切换）。
            if self._finishing:
                messagebox.showinfo(
                    APP_NAME, "安装收尾正在进行中，请等待下方日志出现「安装完成」提示。")
                self.finish_text.append("安装收尾仍在进行中，请稍候…")
                return
            if self._done:
                self.app.show("dash")
                return
            self._finish()
            return
        self._goto(self.step + 1)

    def on_show(self) -> None:
        self.after(60, lambda: self._draw_bar(float(self.step)))
        if not self.token_var.get():
            self._gen_token()

    # ---------- Step 1：环境 ----------

    def _step_env(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "环境检查",
                    "确认运行环境、加密后端与外网连通性。加密后端为 native 时速度正常；"
                    "显示 pure 或 unknown 说明缺少 cryptography，速度会下降一个数量级。")
        card.pack(fill="x", pady=(0, 12))

        self.env_text = LogView(card.body, rows=7, bg=T.CARD)
        self.env_text.pack(fill="x", pady=(16, 0))
        self.env_text.append("点击「开始检查」，几秒钟后在这里看结果。")

        row = btn_row(card.body)
        Button(row, "开始检查", self._check_env, kind="primary",
               height=36, width=110).pack(side="left", pady=(14, 0))

        # 这段文案必须跟着软件本身走：它列的是"要准备什么"，清单错了人就会
        # 在中间卡住。v8 出口只剩三种选法（自建 / 已有 / 不建），原来并列的
        # 「公用中转」已并入「跳过」——不建落点时它自动接上。
        card2 = Card(f, "向导会做什么",
                     "六步完成检查、部署与配置，只需动手粘贴令牌。")
        card2.pack(fill="x")
        return f

    def _check_env(self) -> None:
        self.env_text.clear()
        self.env_text.append("正在检查…")

        def done(_rc: int) -> None:
            self._step_busy = False

        self._step_busy = True
        # 把当前配置的端口传给自检：用户可能已经在「设置 → 本地端口」改过它，
        # 写死 18888 会让自检结果和实际使用的端口对不上。
        try:
            cur_port = int(str(read_cfg_safe().get("listen", "")).rsplit(":", 1)[-1])
        except (TypeError, ValueError):
            cur_port = 0
        self.app.api("env", (["--port", str(cur_port)] if cur_port else []),
                     on_line=lambda s: self._env_result(s)
                     if s.startswith("@@RESULT@@") else self.env_text.append(s),
                     on_done=done)

    def _env_result(self, line: str) -> None:
        try:
            data = json.loads(line[len("@@RESULT@@"):])
        except json.JSONDecodeError:
            return
        self.state["env"] = data
        if data.get("backend") != "native":
            self.env_text.append(
                "！加密后端不是 native，传输会明显变慢。打包版正常应显示 native；"
                "若为 unknown，请重新解压完整安装包。")
        net = data.get("net", {})
        if not net.get("cloudflare"):
            self.env_text.append(
                "！无法连接 Cloudflare 80 端口。若你正开着其他代理，请先关闭再继续。")
        self.env_text.append("环境检查完成。")

    # ---------- Step 2：令牌 ----------

    def _step_token(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "隧道令牌",
                    "这是你自己软件的密钥，由本机随机生成，不经过任何第三方。"
                    "它会被写进三处：客户端配置、Cloudflare Worker 的密钥、落点环境变量。"
                    "三处必须完全一致，否则握手失败。")
        card.pack(fill="x", pady=(0, 12))

        row = tk.Frame(card.body, bg=T.CARD)
        row.pack(fill="x")
        self.token_var = tk.StringVar()
        self.tok_field = Field(row, self.token_var, height=36, width=520,
                               font_spec=mono(10), bg=T.CARD)
        self.tok_field.pack(side="left", fill="x", expand=True)
        Button(row, "重新生成", self._gen_token, kind="secondary",
               height=36).pack(side="left", padx=(10, 0))
        Button(row, "复制", self._copy_token, kind="ghost",
               height=36, width=70).pack(side="left", padx=(6, 0))

        hint(card.body, "向导已自动生成，通常不需要改动。只有在你打算复用已有 Worker 时，"
                        "才需要手工填入原令牌。")
        return f

    def _gen_token(self) -> None:
        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("token"):
                    self.token_var.set(d["token"])
                    self.state["token"] = d["token"]

        self.app.api("token-gen", [], on_line=line)

    def _copy_token(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.token_var.get())

    # ---------- Step 3：Cloudflare ----------

    def _step_cf(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "Cloudflare 账号",
                    "EdgeCat 用 Cloudflare 的免费 Worker 作为入口。你需要一个 Cloudflare 账号"
                    "（免费注册，不需要信用卡），并创建一个 API 令牌交给本向导。")
        card.pack(fill="x", pady=(0, 12))
        body = card.body

        for i, text in enumerate((
                "① 打开令牌页面 → 点「创建令牌」→ 拉到页面最下面，选「创建自定义令牌」",
                "② 权限只加两条：",
                "　　账户 → 开发者平台 → Workers 脚本 → 编辑",
                "　　账户 → 账户设置 → 读取",
                "③ 创建后复制令牌，粘贴到下面")):
            tk.Label(body, text=text, bg=T.CARD, fg=T.TEXT, font=ui(9),
                     anchor="w", justify="left",
                     wraplength=U.sp(760)).pack(fill="x", pady=(0, 5))

        Button(body, "打开 Cloudflare 令牌页",
               lambda: webbrowser.open(CN_LINK), kind="ghost",
               height=34).pack(anchor="w", pady=(6, 0))

        row = tk.Frame(body, bg=T.CARD)
        row.pack(fill="x", pady=(14, 0))
        self.cf_var = tk.StringVar()
        self.cf_field = Field(row, self.cf_var, show="•", height=36,
                              width=420, font_spec=mono(10), bg=T.CARD)
        self.cf_field.pack(side="left", fill="x", expand=True)

        self.cf_show = tk.BooleanVar(value=False)
        show_box = tk.Frame(row, bg=T.CARD)
        show_box.pack(side="left", padx=(14, 0))
        self.cf_sw = Switch(show_box, value=False, bg=T.CARD,
                            command=self._toggle_cf_show)
        self.cf_sw.pack(side="left")
        tk.Label(show_box, text="显示", bg=T.CARD, fg=T.TEXT_2,
                 font=ui(9)).pack(side="left", padx=(6, 0))

        Button(row, "校验", self._check_cf, kind="primary",
               height=36, width=86).pack(side="left", padx=(14, 0))

        # 令牌可见多个 Cloudflare 账号时，这里按账号逐行列出按钮供点选。
        # 以前后端校验遇到多账号直接 input() 问序号，图形界面没有 stdin，
        # 进程当场退出、界面上只剩一句「请选择要部署的账号」却无处可操作。
        self.cf_pick = tk.Frame(body, bg=T.CARD)
        self.cf_pick_label = tk.Label(self.cf_pick, text="", bg=T.CARD, fg=T.TEXT,
                                      font=ui(9, "bold"), anchor="w")
        self.cf_pick_label.pack(anchor="w", pady=(0, 6))
        self.cf_pick_rows = tk.Frame(self.cf_pick, bg=T.CARD)
        self.cf_pick_rows.pack(fill="x")

        self.cf_text = LogView(body, rows=6, bg=T.CARD)
        self.cf_text.pack(fill="x", pady=(14, 0))
        return f

    def _toggle_cf_show(self) -> None:
        on = self.cf_sw.get()
        self.cf_show.set(on)
        self.cf_field.set_show("" if on else "•")

    def _hide_cf_pick(self) -> None:
        try:
            self.cf_pick.pack_forget()
        except tk.TclError:
            pass

    def _show_cf_pick(self, accounts: list) -> None:
        """列出令牌可见的多个账号，点一行即用该账号重新校验。"""
        for w in self.cf_pick_rows.winfo_children():
            w.destroy()
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            aid = str(acc.get("id", "") or "")
            if not aid:
                continue
            label = str(acc.get("label") or f"{acc.get('name', '')}  ({aid[:8]}…)")
            btn = Button(self.cf_pick_rows, label,
                         lambda _aid=aid: self._check_cf(_aid),
                         kind="secondary", height=34, font_spec=ui(9), bg=T.CARD)
            btn.pack(anchor="w", pady=(0, 6))
        if not self.cf_pick_rows.winfo_children():
            return
        self.cf_pick_label.configure(text="检测到多个 Cloudflare 账号，请选择要部署的账号：")
        self.cf_pick.pack(fill="x", pady=(12, 0), before=self.cf_text)

    def _check_cf(self, account: str = "") -> None:
        token = self.cf_var.get().strip()
        if not token:
            messagebox.showinfo(APP_NAME, "请先粘贴 Cloudflare API 令牌。")
            return
        self._hide_cf_pick()
        self.cf_text.clear()
        self.cf_text.append("正在校验…（约 1–3 秒）")

        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("need_account"):
                    self.state.pop("account", None)
                    self.cf_text.append(d.get("error")
                                        or "检测到多个 Cloudflare 账号，请选择要部署的账号。")
                    if account:
                        self.cf_text.append("所选账号不可用，请重新点选。")
                    self._show_cf_pick(d.get("accounts") or [])
                elif d.get("ok"):
                    self.state["cf_token"] = token
                    self.state["account"] = d.get("account", "")
                    self.state["cf_account_name"] = d.get("account_name", "")
                    self.state["cf_subdomain"] = d.get("subdomain", "")
                    name = d.get("account_name") or ""
                    self.cf_text.append(
                        f"校验通过。账号：{name}（{d.get('account')}）" if name
                        else f"校验通过。账号 ID：{d.get('account')}")
                    if d.get("subdomain"):
                        self.cf_text.append(f"已有子域：{d['subdomain']}")
                else:
                    self.state.pop("account", None)
                    self.cf_text.append(f"失败：{d.get('error')}")
            else:
                self.cf_text.append(s)

        args = ["--token", token] + (["--account", account] if account else [])
        self.app.api("cf-check", args, on_line=line)

    # ---------- Step 4：部署 Worker ----------

    def _step_deploy(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "部署 Cloudflare Worker",
                    "向导会把 Worker 脚本上传到你的 Cloudflare 账号，并启用 workers.dev 子域。"
                    "整个过程约 10–40 秒。脚本名称全局唯一即可，默认 edgecat。")
        card.pack(fill="x", pady=(0, 12))
        body = card.body

        row = form_row(body, "脚本名")
        self.script_var = tk.StringVar(value=self.state.get("script_name", "edgecat"))
        cell = tk.Frame(row, bg=T.CARD)
        cell.grid(row=0, column=1, sticky="w")
        Field(cell, self.script_var, height=36, width=220, font_spec=mono(10),
              bg=T.CARD).pack(side="left")
        Button(cell, "开始部署", self._deploy_worker, kind="primary",
               height=36, width=110).pack(side="left", padx=(12, 0))

        self.deploy_text = LogView(body, rows=7, bg=T.CARD)
        self.deploy_text.pack(fill="x", pady=(14, 0))

        mrow = form_row(body, "Worker 地址")
        mrow.pack_configure(pady=(14, 0))
        self.upstream_var = tk.StringVar(value=self.state.get("worker_url", ""))
        Field(mrow, self.upstream_var, height=36, width=420, font_spec=mono(9),
              bg=T.CARD).grid(row=0, column=1, sticky="ew")

        hint(body, "若子域尚未创建，向导会用上面的脚本名创建（创建后不可修改）；名称被占用时"
                   "会提示换一个。也可以把已有 Worker 地址直接填在上面。")
        return f

    def _deploy_worker(self) -> None:
        token = self.state.get("cf_token") or self.cf_var.get().strip()
        account = self.state.get("account")
        if not token or not account:
            messagebox.showinfo(APP_NAME, "请先在「Cloudflare」步骤完成令牌校验。")
            return
        tunnel_token = self.token_var.get().strip()
        if not tunnel_token:
            messagebox.showinfo(APP_NAME, "隧道令牌为空，请回到上一步生成。")
            return

        script = self.script_var.get().strip() or "edgecat"
        self.state["script_name"] = script
        self.deploy_text.clear()
        self.deploy_text.append("开始部署…")

        def phase1(line: str) -> None:
            if line.startswith("@@RESULT@@"):
                try:
                    d = json.loads(line[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    self.state["worker_url"] = d.get("worker_url", "")
                    self.upstream_var.set(self.state["worker_url"])
                    self.deploy_text.append(f"完成。访问地址：{d.get('worker_url')}")
                elif "子域" in str(d.get("error", "")):
                    self.deploy_text.append("子域未创建，正在尝试创建…")
                    self._create_subdomain(token, account, script, tunnel_token)
                else:
                    self.deploy_text.append(f"失败：{d.get('error')}")
            else:
                self.deploy_text.append(line)

        self.app.api("cf-deploy",
                     ["--token", token, "--account", account, "--script", script,
                      "--tunnel-token", tunnel_token],
                     on_line=phase1)

    def _create_subdomain(self, token: str, account: str, script: str,
                          tunnel_token: str) -> None:
        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    self.deploy_text.append(
                        f"子域已就绪：{d.get('subdomain')}，重新部署…")
                    self._deploy_worker()
                else:
                    self.deploy_text.append(f"创建子域失败：{d.get('error')}")
            else:
                self.deploy_text.append(s)

        self.app.api("cf-subdomain",
                     ["--token", token, "--account", account, "--name", script],
                     on_line=line)

    # ---------- Step 5：落点 ----------

    def _step_landing(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "自建落点（可选）",
                    "落点让 ChatGPT、Claude 等按出口 IP 判定的站点从独立出口访问。"
                    "Render 可一键部署；Cloady / ClawCloud / Oracle / VPS 可切换查看部署步骤；"
                    "已有落点直接填入，暂不自建就跳过，改走公用反代。")
        card.pack(fill="x")
        body = card.body

        # 平台切换：五个平台与设置页「添加落点」的选项同源（landing_providers.KINDS），
        # 每个平台只展示自己的部署步骤，避免把五套说明堆在同一屏里。
        self.state.setdefault("landing_kind", "render")
        self.landing_seg = Segmented(
            body, LANDING_TABS, value=self.state.get("landing_kind", "render"),
            command=self._on_landing_platform, width=600, height=34, bg=T.CARD)
        self.landing_seg.pack(anchor="w")

        # 已有落点弹窗的输入值（保留旧属性名：_ask_existing_landing 等复用）
        self.landing_url_var = tk.StringVar(value=self.state.get("landing_url", ""))
        self._landing_panels: dict[str, tk.Frame] = {}
        self._landing_addr_vars: dict[str, tk.StringVar] = {}
        self._landing_gh_vars: dict[str, tk.StringVar] = {}
        self._landing_repo_vars: dict[str, tk.StringVar] = {}
        for kind, _label in LANDING_TABS:
            panel = tk.Frame(body, bg=T.CARD)
            self._landing_panels[kind] = panel
            if kind == "render":
                self._build_render_panel(panel)
            else:
                self._build_manual_landing_panel(panel, kind)

        # 已有落点 / 跳过：对五个平台都适用，固定在平台面板下方一行。
        self._landing_util = tk.Frame(body, bg=T.CARD)
        self._landing_util.pack(fill="x", pady=(12, 0))
        tk.Label(self._landing_util, text="已有落点或暂不自建：", bg=T.CARD,
                 fg=T.TEXT_3, font=ui(9)).pack(side="left")
        Button(self._landing_util, "使用已有落点", self._ask_existing_landing,
               kind="ghost", height=30, width=104,
               font_spec=ui(9)).pack(side="left", padx=(4, 0))
        Button(self._landing_util, "跳过（用公用反代）", self._skip_landing,
               kind="ghost", height=30, width=150,
               font_spec=ui(9)).pack(side="left", padx=(2, 0))

        self.landing_text = LogView(body, rows=3, bg=T.CARD)
        self.landing_text.pack(fill="x", pady=(12, 0))

        foot = tk.Label(
            body,
            text="部署通常需要 3–10 分钟，期间可以切到别的页面；「跳过」不用注册、"
                 "不用填任何东西，但 AI 站点只能走第三方公用反代，能否打开没有保证；"
                 "出口策略装完可在「设置 → 落点设置」调整。",
            bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w", justify="left")
        foot.pack(fill="x", pady=(10, 0))
        autowrap(foot, body, pad=2)

        self._on_landing_platform()
        return f

    def _build_render_panel(self, panel: tk.Frame) -> None:
        """Render：凭证权限建议 + 自动部署表单。"""
        # 两块灰底建议：标题加粗、正文二级灰，比原来的整段三级灰更易读，
        # 又与下面的输入框分隔开。
        tips_box = tk.Frame(panel, bg=T.FILL)
        tips_box.pack(fill="x", pady=(12, 0))
        inner = tk.Frame(tips_box, bg=T.FILL)
        inner.pack(fill="x", padx=12, pady=10)
        for i, (title, desc) in enumerate(_RENDER_KEY_TIPS):
            tk.Label(inner, text=title, bg=T.FILL, fg=T.TEXT,
                     font=ui(9, "bold"), anchor="w").pack(
                         fill="x", pady=(8 if i else 0, 2))
            lb = tk.Label(inner, text=desc, bg=T.FILL, fg=T.TEXT_2, font=ui(9),
                          anchor="w", justify="left", wraplength=U.sp(580))
            lb.pack(fill="x")
            autowrap(lb, inner, pad=2)

        tk.Label(panel, text="Render API Key", bg=T.CARD, fg=T.TEXT_2,
                 font=ui(9), anchor="w").pack(fill="x", pady=(14, 5))
        r1 = tk.Frame(panel, bg=T.CARD)
        r1.pack(fill="x")
        self.render_var = tk.StringVar()
        Field(r1, self.render_var, show="•", height=36, width=420,
              font_spec=mono(10), bg=T.CARD).pack(side="left", fill="x", expand=True)
        Button(r1, "获取", lambda: webbrowser.open(RENDER_LINK), kind="secondary",
               height=36, width=72).pack(side="left", padx=(10, 0))

        tk.Label(panel, text="GitHub Token（用于创建私有代码仓库）", bg=T.CARD,
                 fg=T.TEXT_2, font=ui(9), anchor="w").pack(fill="x", pady=(12, 5))
        r2 = tk.Frame(panel, bg=T.CARD)
        r2.pack(fill="x")
        self.gh_var = tk.StringVar()
        Field(r2, self.gh_var, show="•", height=36, width=420,
              font_spec=mono(10), bg=T.CARD).pack(side="left", fill="x", expand=True)
        Button(r2, "获取", lambda: webbrowser.open(GITHUB_LINK), kind="secondary",
               height=36, width=72).pack(side="left", padx=(10, 0))

        r3 = tk.Frame(panel, bg=T.CARD)
        r3.pack(fill="x", pady=(12, 0))
        tk.Label(r3, text="服务名", bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                 anchor="w").pack(side="left", padx=(0, 14))
        self.landing_name = tk.StringVar(
            value=self.state.get("landing_name", "edgecat-landing"))
        Field(r3, self.landing_name, height=36, width=220, font_spec=mono(10),
              bg=T.CARD).pack(side="left")
        Button(r3, "开始部署", self._deploy_landing, kind="primary",
               height=36, width=110).pack(side="left", padx=(12, 0))

    def _build_manual_landing_panel(self, panel: tk.Frame, kind: str) -> None:
        """其它落点平台：平台规则 + 编号步骤 + 仓库/地址填写。"""
        meta = tk.Label(panel, text=LANDING_PLATFORM_META[kind], bg=T.CARD,
                        fg=T.TEXT_2, font=ui(9), anchor="w", justify="left",
                        wraplength=U.sp(600))
        meta.pack(fill="x", pady=(12, 0))
        autowrap(meta, panel, pad=2)

        steps = tk.Frame(panel, bg=T.CARD)
        steps.pack(fill="x", pady=(10, 0))
        for i, text in enumerate(LANDING_MANUAL_STEPS[kind], 1):
            _wizard_step(steps, i, text)

        url, label = LANDING_PLATFORM_CONSOLE.get(kind, ("", ""))
        if url:
            Button(panel, label, lambda _u=url: webbrowser.open(_u), kind="ghost",
                   height=30, width=150,
                   font_spec=ui(9)).pack(anchor="w", pady=(2, 0))

        if kind in ("cloady", "clawcloud"):
            # 容器平台：向导代用户把 6 个落点文件推到 GitHub 私有仓库，
            # 用户只需到平台选仓库构建。
            tk.Label(panel, text="GitHub Token（用于创建私有落点仓库）", bg=T.CARD,
                     fg=T.TEXT_2, font=ui(9), anchor="w").pack(
                         fill="x", pady=(12, 5))
            gh_row = tk.Frame(panel, bg=T.CARD)
            gh_row.pack(fill="x")
            gh_var = tk.StringVar()
            self._landing_gh_vars[kind] = gh_var
            Field(gh_row, gh_var, show="•", height=36, width=420,
                  font_spec=mono(10), bg=T.CARD).pack(
                      side="left", fill="x", expand=True)
            Button(gh_row, "获取", lambda: webbrowser.open(GITHUB_LINK),
                   kind="secondary", height=36, width=72).pack(
                       side="left", padx=(10, 0))
            gh_tip = tk.Label(
                panel,
                text="用 Tokens (classic)，只勾 repo 大类（Fine-grained Token 不能新建仓库）；"
                     "仓库默认私有，准备完可随时撤销令牌。",
                bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w", justify="left",
                wraplength=U.sp(600))
            gh_tip.pack(fill="x", pady=(5, 0))
            autowrap(gh_tip, panel, pad=2)

            repo_row = tk.Frame(panel, bg=T.CARD)
            repo_row.pack(fill="x", pady=(10, 0))
            tk.Label(repo_row, text="仓库名", bg=T.CARD, fg=T.TEXT_2,
                     font=ui(9), anchor="w").pack(side="left", padx=(0, 14))
            repo_var = tk.StringVar(value="edgecat-landing")
            self._landing_repo_vars[kind] = repo_var
            Field(repo_row, repo_var, height=36, width=200, font_spec=mono(10),
                  bg=T.CARD).pack(side="left")
            Button(repo_row, "准备代码仓库",
                   lambda _k=kind: self._push_landing_repo(_k),
                   kind="secondary", height=36, width=120).pack(
                       side="left", padx=(12, 0))

        # 隧道令牌提示：平台环境变量必须与第 2 步、Worker 完全一致
        tok_row = tk.Frame(panel, bg=T.CARD)
        tok_row.pack(fill="x", pady=(12, 0))
        tk.Label(tok_row, text="平台环境变量 TUNNEL_TOKEN = 第 2 步的隧道令牌",
                 bg=T.CARD, fg=T.TEXT_2, font=ui(9)).pack(side="left")
        Button(tok_row, "复制令牌", self._copy_tunnel_token, kind="ghost",
               height=28, width=84, font_spec=ui(9)).pack(
                   side="left", padx=(8, 0))

        # 落点地址 → 写入 Worker（重传脚本，让 LANDING_URL 生效）
        tk.Label(panel, text="落点地址", bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                 anchor="w").pack(fill="x", pady=(10, 5))
        addr_row = tk.Frame(panel, bg=T.CARD)
        addr_row.pack(fill="x")
        addr_var = tk.StringVar()
        self._landing_addr_vars[kind] = addr_var
        Field(addr_row, addr_var, height=36, width=420, font_spec=mono(9),
              bg=T.CARD).pack(side="left", fill="x", expand=True)
        Button(addr_row, "写入 Worker",
               lambda _k=kind: self._apply_manual_landing(_k),
               kind="primary", height=36, width=112).pack(
                   side="left", padx=(10, 0))
        addr_tip = tk.Label(panel, text=LANDING_MANUAL_ADDR_HINT[kind],
                            bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w",
                            justify="left", wraplength=U.sp(600))
        addr_tip.pack(fill="x", pady=(5, 0))
        autowrap(addr_tip, panel, pad=2)

    def _on_landing_platform(self) -> None:
        """切换平台面板：只显示当前选中的那一块，其余 pack_forget。"""
        kind = self.landing_seg.get()
        if kind not in self._landing_panels:
            kind = "render"
        self.state["landing_kind"] = kind
        for k, panel in self._landing_panels.items():
            if k == kind:
                panel.pack(fill="x", pady=(12, 0), before=self._landing_util)
            else:
                panel.pack_forget()

    def _copy_tunnel_token(self) -> None:
        tok = self.token_var.get().strip()
        if not tok:
            messagebox.showinfo(APP_NAME, "隧道令牌为空，请回到「令牌」步骤生成。")
            return
        self.clipboard_clear()
        self.clipboard_append(tok)
        self.landing_text.append("已复制隧道令牌到剪贴板：填到平台环境变量 TUNNEL_TOKEN。")

    def _push_landing_repo(self, kind: str) -> None:
        """把落点文件推到 GitHub 私有仓库（供 Cloady / ClawCloud 等平台构建）。"""
        gh = self._landing_gh_vars[kind].get().strip()
        if not gh:
            messagebox.showinfo(APP_NAME,
                                "请先填写 GitHub Token（classic，勾选 repo 大类）。")
            return
        repo = self._landing_repo_vars[kind].get().strip() or "edgecat-landing"
        self.landing_text.clear()
        self.landing_text.append("正在准备 GitHub 私有仓库（推送落点文件，约 10–40 秒）…")

        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    url = d.get("repo_url", "")
                    self.state["landing_repo_url"] = url
                    self.landing_text.append(f"仓库已就绪：{url}")
                    self.landing_text.append(
                        "接着到平台选择该仓库部署；环境变量 TUNNEL_TOKEN 填第 2 步的隧道令牌。")
                else:
                    self.landing_text.append(f"失败：{d.get('error')}")
            elif s.strip():
                self.landing_text.append("    " + s.strip())

        self.app.api("push-landing", ["--gh-token", gh, "--repo", repo], on_line=line)

    def _apply_manual_landing(self, kind: str) -> None:
        """把手动部署平台的落点地址写入 Worker，并记进向导状态。"""
        raw = self._landing_addr_vars[kind].get().strip()
        if not raw:
            example = ("https://xxx.cloady.io" if kind == "cloady" else
                       "https://xxx.clawcloudrun.com" if kind == "clawcloud" else
                       "https://landing.example.com")
            messagebox.showinfo(APP_NAME, f"请先填写平台分配的落点地址，例如 {example}。")
            return
        if " " in raw or any(ord(c) < 32 for c in raw):
            messagebox.showinfo(APP_NAME, "落点地址里不能有空格或换行。")
            return
        url = _norm_landing(raw)
        host = url[len("wss://"):].split("/")[0] if url.startswith("wss://") else ""
        if not host or ("." not in host and host != "localhost"):
            messagebox.showinfo(
                APP_NAME, "落点地址格式不对，请填写平台分配的域名，例如 https://xxx.cloady.io。")
            return
        self._landing_addr_vars[kind].set(url)
        self.landing_url_var.set(url)
        self.state["landing_url"] = url
        self.state["landing_kind"] = kind
        self.state["landing_mode"] = "manual"
        self.state.pop("proxy_ip", None)       # 从「跳过」切回来时清掉反代标记
        name = dict(LANDING_TABS).get(kind, kind)
        self.landing_text.clear()
        self.landing_text.append(f"落点地址：{url}（平台：{name}）")
        self._apply_landing(url)

    def _skip_landing(self) -> None:
        """不建落点：Worker 侧只保留公用反代这条兜底腿。

        v8 按用户要求拿掉了原来并列的「公用中转」按钮 —— 它和「跳过」在界面上
        是两个选项，结果却只差一条：Worker 允不允许走公用反代。两个按钮并排，
        用户得先读完两段说明才分得清，反而更容易点错。现在「跳过」是唯一的退路，
        语义固定：**没有自建落点，CF 上的站点靠公用反代出网** —— 否则 ChatGPT、
        Claude 这类站装完就打不开，等于花了十分钟装了个只能开一半网站的软件。

        真要换成别的出口，去「设置 → 落点设置」：全走自建落点 / 全走公用
        PROXYIP / 自动分配三选一，装完随时可改，不必重跑向导。
        """
        if not messagebox.askyesno(
                "不建自建落点",
                "跳过 = 不建自建落点（Render / Cloady / ClawCloud / Oracle / VPS 都不部署）。\n\n"
                "普通站点（Google、YouTube、GitHub）由 Worker 直接出网；\n"
                "托管在 Cloudflare 上的站点（ChatGPT、Claude、Discord）改由"
                "公用反代出网，出口优先选美国节点（香港节点会被 OpenAI 判成 VPN）。\n\n"
                "注意：公用反代是第三方免费服务，不是本软件提供的。出口 IP 由大量"
                "用户共用，Claude 这类站常返回 403，ChatGPT 登录也可能被反复验证。"
                "能用，但不保证稳定。\n\n"
                "这条路需要 Worker 脚本 v1.18.0 以上；旧脚本没有这个入口，境外站点"
                "会全部打不开（日志会提示，可在设置里重传脚本升级）。\n\n"
                "代价：这些站的目标域名对反代运营方可见（内容仍是加密的）。\n\n"
                "以后想换成自建落点：设置 → 落点设置。\n\n"
                "确定不建落点？", parent=self):
            return
        self.state["landing_mode"] = "proxyip"
        self.state["landing_url"] = ""
        # proxy_ip=True 同时决定两件事：Worker 侧允许 ?proxy=1 兜底，以及
        # 写配置时把落点策略落成 "proxyip"（全走公用反代）。
        self.state["proxy_ip"] = True
        try:
            self.landing_url_var.set("")
        except tk.TclError:
            pass
        self.landing_text.clear()
        self.landing_text.append(
            "已选择不建落点：普通站点由 Worker 出网，CF 上的站点走公用反代。"
            "出口策略以后可在「设置 → 落点设置」调整。")
        self._apply_landing("")

    def _ask_existing_landing(self) -> None:
        cur = self.state.get("landing_url", "") or ""
        raw = simpledialog.askstring(
            "使用已有落点",
            "粘贴落点地址（例如 https://xxx.onrender.com 或 https://你的域名）：",
            initialvalue=cur, parent=self)
        if not raw:
            return
        self.landing_url_var.set(_norm_landing(raw))
        self._use_existing_landing()

    def _use_existing_landing(self) -> None:
        raw = self.landing_url_var.get().strip()
        if not raw:
            messagebox.showinfo(APP_NAME,
                                "请填写落点地址，例如 https://xxx.onrender.com/tunnel2")
            return
        url = _norm_landing(raw)
        self.landing_url_var.set(url)
        self.state["landing_url"] = url
        self.state["landing_mode"] = "existing"
        self.state.pop("proxy_ip", None)       # 从「跳过」切回来时清掉反代标记
        self.landing_text.clear()
        self.landing_text.append(f"使用已有落点：{url}")
        self._apply_landing(url)

    def _apply_landing(self, url: str) -> None:
        """把落点写进 Worker。

        LANDING_URL 是 Worker 的 plain_text 绑定，只能随脚本一起上传 —— 不重传
        就永远不生效。而向导的顺序是「第 4 步部署 Worker → 第 5 步才有落点」，
        所以历史上落点这一步做完等于没做：Worker 里一个 LANDING_URL 都没有。
        """
        tok = (self.state.get("cf_token") or self.cf_var.get().strip())
        acc = self.state.get("account")
        script = self.state.get("script_name", "edgecat")
        tunnel_token = self.token_var.get().strip()
        if not (tok and acc and tunnel_token):
            self.landing_text.append(
                "缺少 Cloudflare 令牌或隧道令牌，暂不写入 Worker。"
                "请回到「Cloudflare」步骤点一次校验，再到「完成」页写入配置。")
            return

        # url 为空 = 无落点模式：这一次重传就是把 LANDING_URL 从 Worker 里摘掉。
        # 必须真的重传 —— LANDING_URL 是普通文本绑定，不在数据面上，摘掉它只能靠
        # 整份脚本覆盖上传（没有"只删一个绑定"的接口）。
        self.landing_text.append(
            "正在把 Worker 重传为「无落点」模式（约 10–40 秒）…" if not url else
            "正在把落点写进 Worker（重传脚本，约 10–40 秒）…")

        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    if d.get("worker_url"):
                        self.state["worker_url"] = d["worker_url"]
                    self.landing_text.append(
                        "Worker 已更新：LANDING_URL 已移除，托管在 Cloudflare 上的"
                        "站点改走公用反代。" if not url else
                        "Worker 已更新：LANDING_URL 生效，走落点的站点会从落点出口访问。")
                else:
                    self.landing_text.append(f"写入 Worker 失败：{d.get('error')}")
            else:
                self.landing_text.append(s)

        self.app.api("cf-deploy",
                     ["--token", tok, "--account", acc, "--script", script,
                      "--tunnel-token", tunnel_token, "--landing", url],
                     on_line=line)

    def _deploy_landing(self) -> None:
        rk = self.render_var.get().strip()
        gh = self.gh_var.get().strip()
        if not rk or not gh:
            messagebox.showinfo(APP_NAME, "请填写 Render API Key 与 GitHub Token。")
            return
        tunnel_token = self.token_var.get().strip()
        name = self.landing_name.get().strip() or "edgecat-landing"

        self.landing_text.clear()
        self.landing_text.append("开始部署，请耐心等待…")
        self._landing_402 = False

        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    # 统一成 wss://host/tunnel2：Worker、客户端配置与预热都认这一种格式
                    url = _norm_landing(d.get("landing_url", "")) if d.get("landing_url") else ""
                    self.state["landing_url"] = url
                    self.state["landing_mode"] = "render"
                    self.state["landing_kind"] = "render"
                    self.state.pop("proxy_ip", None)
                    if url:
                        self.landing_url_var.set(url)
                    self.landing_text.append(f"落点就绪：{url}")
                    if url:
                        self._apply_landing(url)
                else:
                    msg = str(d.get("error") or "")
                    self.landing_text.append(f"失败：{msg}")
                    if self._landing_402 or "402" in msg or "Payment" in msg:
                        # 这是 Render 账号侧的规则，不是本软件要求的
                        self.landing_text.append(
                            "402 = 这个 Render 账号被要求先验证付款方式（免费实例也一样）。"
                            "三条路：① 换一个能建免费服务的 Render 账号的 API Key；"
                            "② 到 Render → Billing 添加付款方式（$0 验证，不扣费）；"
                            "③ 点下方「使用已有落点」，填已有落点地址跳过 Render。")
            else:
                if "402" in s or "Payment information" in s:
                    self._landing_402 = True
                self.landing_text.append(s)

        self.app.api("render",
                     ["--render-key", rk, "--gh-token", gh,
                      "--tunnel-token", tunnel_token, "--name", name],
                     on_line=line)

    # ---------- Step 6：完成 ----------

    def _step_finish(self) -> tk.Frame:
        f = tk.Frame(self.body, bg=T.BG)
        card = Card(f, "写入配置并验证",
                    "最后一步：保存配置、启动客户端、预热落点并实测几个站点。"
                    "全部通过后即可关闭本窗口，软件会在后台运行。")
        card.pack(fill="x")
        body = card.body

        row = form_row(body, "本地端口")
        tail = tk.Frame(row, bg=T.CARD)
        tail.grid(row=0, column=1, sticky="w")
        self.port_var = tk.StringVar(value=str(self.state.get("port", 18888)))
        Field(tail, self.port_var, height=36, width=120, font_spec=mono(10),
              bg=T.CARD).pack(side="left")
        tk.Label(tail, text="浏览器与系统代理都指向 127.0.0.1:该端口", bg=T.CARD,
                 fg=T.TEXT_3, font=ui(9)).pack(side="left", padx=(12, 0))

        arow = tk.Frame(body, bg=T.CARD)
        arow.pack(fill="x", pady=(18, 0))
        self.auto_var = tk.BooleanVar(value=True)
        self.auto_sw = Switch(arow, value=True, bg=T.CARD,
                              command=lambda: self.auto_var.set(self.auto_sw.get()))
        self.auto_sw.pack(side="left")
        tk.Label(arow, text="开机自动启动（推荐）", bg=T.CARD, fg=T.TEXT,
                 font=ui(10)).pack(side="left", padx=(10, 0))

        r2 = tk.Frame(body, bg=T.CARD)
        r2.pack(fill="x", pady=(18, 0))
        self.btn_finish = Button(r2, "写入配置并完成", self._finish,
                                 kind="primary", height=36, width=150)
        self.btn_finish.pack(side="left")
        Button(r2, "打开安装目录", lambda: self._open_dir(P.root),
               kind="secondary", height=36,
               width=118).pack(side="left", padx=(10, 0))

        self.finish_text = LogView(body, rows=7, bg=T.CARD)
        self.finish_text.pack(fill="x", pady=(16, 0))
        return f

    def _open_dir(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError:
            pass

    def _finish(self) -> None:
        upstream = (self.upstream_var.get().strip()
                    or self.state.get("worker_url", "")).strip()
        token = self.token_var.get().strip()
        if not upstream:
            messagebox.showinfo(APP_NAME,
                                "还没有 Worker 地址。请回到「Worker」步骤完成部署，"
                                "或把已有地址填在那一页的「Worker 地址」框里。")
            self._finishing = False
            return
        try:
            port = int(self.port_var.get())
        except ValueError:
            messagebox.showerror(APP_NAME, "端口必须是数字。")
            return

        if self._finishing:
            messagebox.showinfo(
                APP_NAME, "安装收尾正在进行中，请等待下方日志出现「安装完成」提示。")
            self.finish_text.append("安装收尾仍在进行中，请稍候…")
            return
        self._finishing = True
        self._done = False
        self.state["port"] = port
        self.btn_finish.set_enabled(False)
        self.btn_next.set_enabled(False)   # 4 步链期间同时锁住右下「完成」，避免连点无反馈
        self.finish_text.clear()
        self.finish_text.append("1/4 写入配置…")

        args = ["--upstream", upstream, "--token", token, "--port", str(port)]
        landing = self.state.get("landing_url", "")
        if landing:
            args += ["--landing", landing]
        elif self.state.get("landing_mode") == "proxyip":
            # 只在"向导里明确点过不建落点"时生效：老配置里 landing 为空但没点过，
            # 不应该被莫名切进无落点模式（那会让还能用的站点突然打不开）。
            args += ["--no-landing"]
        if self.state.get("proxy_ip"):
            args += ["--proxy-ip"]
        # v8：向导里只有三种结果 —— 有落点（自建/已有）、或明确不建。
        # 不建落点时策略固定为 proxyip（全走公用反代），不再有第四种"off"：
        # 那等于装完就有一半网站打不开，用户还得自己回来改。
        if self.state.get("proxy_ip"):
            args += ["--landing-mode", "proxyip"]
        elif landing:
            # 自建或已有落点：默认「自动分配」——AI 站走这个落点，其余按实测择优
            args += ["--landing-mode", "auto"]

        def cfg_line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    self.finish_text.append(f"    配置已写入：{d.get('path')}")
                    # 收尾后向导的 state 不再需要这些密钥（令牌/账号/各类 API Key），
                    # 不再让它们留在内存字典里被将来任何快照/日志带出去。
                    for _k in ("cf_token", "account", "render_key", "gh_token"):
                        self.state.pop(_k, None)
                    self._start_and_verify(port, landing)
                else:
                    self.finish_text.append(f"    失败：{d.get('error')}")
                    self.btn_finish.set_enabled(True)
                    self.btn_next.set_enabled(True)
                    self._finishing = False
            else:
                self.finish_text.append(s)

        self.app.api("write-config", args, on_line=cfg_line)

    def _start_and_verify(self, port: int, landing: str) -> None:
        self.finish_text.append("2/4 启动客户端…")

        def started(rc: int) -> None:
            if rc != 0:
                # 非零只意味着一件事：90 秒内没等到端口监听（常见于网络差、
                # 优选边缘耗时超长）。这不等于"启动失败"，下一步会继续等端口，
                # 所以措辞不能写成失败，否则用户会去重装。
                self.finish_text.append("    启动未在 90 秒内就绪，"
                                        "下一步会继续等端口，再实测…")
            if landing:
                self.finish_text.append("3/4 预热落点（首次冷启动最长 50 秒）…")
                self.app.api("warmup", ["--url", landing], on_line=self._warm_line,
                             on_done=lambda _r: self._verify(port))
            else:
                self.finish_text.append("3/4 无落点，跳过预热。")
                self._verify(port)

        self.app.control(["start", "--bg"], on_done=started)

    def _warm_line(self, s: str) -> None:
        if s.startswith("@@RESULT@@"):
            try:
                d = json.loads(s[len("@@RESULT@@"):])
            except json.JSONDecodeError:
                return
            if d.get("ok"):
                self.finish_text.append(f"    落点已唤醒（{d.get('seconds')}s）")
            else:
                self.finish_text.append(
                    f"    预热未成功：{d.get('error')}（不致命，稍后首访会自行唤醒）")
        elif s.strip():
            self.finish_text.append("    " + s)

    def _verify(self, port: int) -> None:
        self.finish_text.append(
            "4/4 实测站点…（先等本地代理开始监听，再测 20 个代表站点，约 40–90 秒）")

        def line(s: str) -> None:
            if s.startswith("@@SITE@@") or s.startswith("@@SITES@@"):
                # 逐站结果由「诊断维护」页的测速网格展示；
                # 向导只留一句总数，20 行明细会把安装结论淹掉。
                return
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                passed, total = d.get("passed"), d.get("total")
                if d.get("ok"):
                    self.finish_text.append("")
                    self.finish_text.append(
                        f"关键站点全部通过（{passed}/{total}）。安装完成，可以开始使用。")
                else:
                    bad = d.get("critical_failed") or [
                        r["label"] for r in d.get("results", []) if not r.get("ok")]
                    self.finish_text.append("")
                    reason = d.get("reason") or ""
                    up = d.get("upstream") or {}
                    if reason == "proxy_not_listening":
                        # 端口根本没开：说"落点冷启动"是错的，用户会白等。
                        self.finish_text.append(
                            f"本地代理没有开始监听端口，"
                            f"所以 {total} 个站点全部失败（{passed}/{total} 通）。"
                            "这还没走到落点那一步。")
                        if up.get("host"):
                            self.finish_text.append(
                                f"    上游 {up.get('host')}：解析 {up.get('dns') or '失败'}，"
                                f"TLS {up.get('note')}")
                        self.finish_text.append(
                            "    请看「诊断维护 → 运行日志」里客户端自己的输出。")
                    elif reason == "upstream_unreachable":
                        self.finish_text.append(
                            f"关键站点失败：{'、'.join(bad)}（{passed}/{total} 通）。"
                            "本地代理已在监听，但上游 Worker 域名握手失败 —— "
                            "这不是落点冷启动，等再久也不会通。")
                        if up.get("host"):
                            self.finish_text.append(
                                f"    上游 {up.get('host')}：解析 {up.get('dns') or '失败'}，"
                                f"TLS {up.get('note')}")
                        self.finish_text.append(
                            "    workers.dev 域名在境内常被按 SNI 阻断。"
                            "解法：在该 Worker 上绑定自有域名（Cloudflare 免费），"
                            "再把新地址填进「设置 → 落点设置」。")
                    elif reason == "proxy_not_serving":
                        self.finish_text.append(
                            f"连百度都不通（{passed}/{total} 通）：本地代理在监听但没在服务，"
                            "问题不在落点。")
                        self.finish_text.append(
                            "    请看「诊断维护 → 运行日志」里客户端自己的输出。")
                    else:
                        self.finish_text.append(
                            f"关键站点失败：{'、'.join(bad)}（{passed}/{total} 通）。"
                            "逐站结果见「诊断维护」页。")
                self._after_finish()
            elif s.strip() and not s.strip().startswith(("✓", "✗")):
                self.finish_text.append("    " + s)

        self.app.api("verify", ["--port", str(port)], on_line=line)

    def _after_finish(self) -> None:
        # 关键：必须把 _finishing 归位。此前只恢复了按钮，_finishing 仍为 True，
        # 于是完成后再点右下「完成」会直接 return，界面毫无反馈。
        self._finishing = False
        self._done = True
        self.btn_finish.set_enabled(True)
        self.btn_next.set_enabled(True)
        self.btn_next.set_text("完成并进入总览")
        self.finish_text.append("✔ 安装完成：可关闭本窗口，或点右下角「完成并进入总览」查看总览。")
        self.app.nav.set_status("安装完成 · 可开始使用", T.TONE_OK)
        if self.auto_var.get():
            self.app.control(["autostart", "on"], on_done=lambda _r: None)
        self.app.pages["dash"].refresh()

# ============================ 设置 ============================

class SettingsPage(tk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app

        page_header(self, "设置",
                    "端口、自启、落点与访问令牌；改完自动重启生效。")

        sc = ScrollFrame(self)
        sc.pack(fill="both", expand=True)
        box = sc.body

        # ---- 本地端口 ----
        # v11：说明句归位到卡片标题下方（与其他卡片同一版式，9pt 正文灰），
        # 下面只留「输入框 + 保存并重启」一行；结果文字平时不占高度，点了
        # 保存才在下面展开一行。
        c1 = Card(box, "本地端口",
                  "浏览器与系统代理都指向 127.0.0.1 的该端口；改完需重启生效，"
                  "被占用时启动会失败。", pad=16)
        c1.pack(fill="x", pady=(0, 12))
        row = btn_row(c1.body)
        self.port_var = tk.StringVar(value="18888")
        Field(row, self.port_var, height=34, width=124, font_spec=mono(10),
              bg=T.CARD).pack(side="left")
        Button(row, "保存并重启", self._save_port, kind="primary",
               height=34, width=122).pack(side="left", padx=(8, 0))
        self.port_msg = tk.Label(c1.body, text="", bg=T.CARD, fg=T.TEXT_2,
                                 font=ui(9), anchor="w", justify="left")

        # ---- 令牌与访问控制 ----
        # v1.0.1：整张卡拆成「访问令牌」「进程白名单」两张卡，移到独立的
        # 「访问控制」页（AclPage），设置页不再保留副本。

        # ---- 自启与后台 ----
        c3 = Card(box, "自启与后台",
                  "开机自动运行，以及关掉窗口后是否继续在后台加速。两项都只写当前用户，不需要管理员权限。")
        c3.pack(fill="x", pady=(0, 12))
        # 顺序：本地端口 → 自启与后台 → 落点设置（令牌与白名单独占一页，见 AclPage）。
        arow = tk.Frame(c3.body, bg=T.CARD)
        arow.pack(fill="x")
        self.auto_var = tk.BooleanVar(value=False)
        self.auto_sw = Switch(arow, value=False, bg=T.CARD, command=self._toggle_auto)
        self.auto_sw.pack(side="left")
        tk.Label(arow, text="开机时自动启动 EdgeCat", bg=T.CARD, fg=T.TEXT,
                 font=ui(10)).pack(side="left", padx=(10, 0))
        self.auto_msg = tk.Label(c3.body, text="", bg=T.CARD, fg=T.TEXT_2,
                                 font=ui(9), anchor="w")
        self.auto_msg.pack(fill="x", pady=(10, 0))

        # 关闭行为：默认「关窗口 = 退出软件 + 还原系统代理」。
        # 这一条不做成弹窗询问：一次点击就该有一个确定的、可预期的结果。
        krow = tk.Frame(c3.body, bg=T.CARD)
        krow.pack(fill="x", pady=(16, 0))
        self.keep_var = tk.BooleanVar(value=bool(read_cfg_safe().get("close_keeps_running")))
        self.keep_sw = Switch(krow, value=self.keep_var.get(), bg=T.CARD,
                              command=self._toggle_keep)
        self.keep_sw.pack(side="left")
        tk.Label(krow, text="关闭窗口后继续在后台加速", bg=T.CARD, fg=T.TEXT,
                 font=ui(10)).pack(side="left", padx=(10, 0))
        self.keep_msg = tk.Label(
            c3.body,
            text="默认关闭：点 × 就停止服务、把系统代理还原成接管前的样子，"
                 "浏览器立刻回到直连，不需要重启浏览器。",
            bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w", justify="left",
            wraplength=U.sp(700))
        self.keep_msg.pack(fill="x", pady=(10, 0))

        # ---- 路由表 ----
        # v6：整张卡搬去「诊断维护」。设置页里编辑白名单、诊断页里又编辑一次，
        # 是同一件事摆两处；维护既然归到诊断，路由表也跟着过去。
        # ---- 落点设置（v5）----
        # 原来这里是一个「公用中转」开关。v5 换成三选一：一个开关表达不了
        # 「AI 走落点、其余按实测择优」这种策略，而且开关与落点共存时语义打架
        # （2026-12-13 那次 chatgpt 403 就是这么来的）。
        c4b = Card(box, "落点设置",
                   "决定「托管在 Cloudflare 上的站点」（ChatGPT、Claude、Discord 这类）"
                   "走哪条腿。本机能直连的站点一律直连，不受这里影响。")
        c4b.pack(fill="x", pady=(0, 12))

        self.leg_seg = Segmented(c4b.body, LEG_MODES, value="auto", width=540,
                                 height=34, bg=T.CARD, command=self._on_leg_mode)
        self.leg_seg.pack(anchor="w")

        self.leg_msg = tk.Label(
            c4b.body, text="", bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w",
            justify="left")
        self.leg_msg.pack(fill="x", pady=(10, 0))
        # 跟随卡片实际宽度：默认窗口下每段策略说明都保持一行，窄窗口才折行。
        autowrap(self.leg_msg, c4b.body, pad=2, min_w=240)

        # ---- 落点池 ----
        tk.Frame(c4b.body, bg=T.LINE_SOFT, height=1).pack(fill="x", pady=(14, 12))
        tk.Label(c4b.body, text="自建落点", bg=T.CARD, fg=T.TEXT,
                 font=ui(10, "bold"), anchor="w").pack(fill="x")
        tk.Label(c4b.body,
                 text="可以添加多个。顺序要与 Worker 里 LANDING_URLS 的顺序一致"
                      "（客户端只传序号，不传地址）；「首选」是自动分配下 AI 站点优先用的那个。",
                 bg=T.CARD, fg=T.TEXT_3, font=ui(8), anchor="w", justify="left",
                 wraplength=U.sp(720)).pack(fill="x", pady=(4, 8))
        self.leg_list = tk.Listbox(
            c4b.body, height=3, font=mono(9), bd=0, relief="flat",
            bg=T.FILL, fg=T.TEXT, selectbackground="#d6e4fb",
            selectforeground=T.TEXT, highlightthickness=0,
            activestyle="none")
        self.leg_list.pack(fill="x")
        lrow = btn_row(c4b.body)
        Button(lrow, "添加落点", self._leg_add, kind="secondary",
               height=30).pack(side="left")
        Button(lrow, "设为首选", self._leg_primary, kind="secondary",
               height=30).pack(side="left", padx=(8, 0))
        Button(lrow, "删除", self._leg_remove, kind="ghost",
               height=30).pack(side="left", padx=(8, 0))
        self.leg_list_msg = tk.Label(
            c4b.body, text="", bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w",
            justify="left", wraplength=U.sp(720))
        self.leg_list_msg.pack(fill="x", pady=(10, 0))

        # 「维护」整张卡 v6 搬去「诊断维护」：白名单/学习表的打开、清空、编辑，
        # 以及打开安装目录与修复网络都在那一页；设置页不再留第二份。

        # ---- 访问令牌（v1.0.2：从访问控制页移到设置末尾）----
        c5 = Card(box, "访问令牌",
                  "令牌需同时存在于本机配置、Worker 与落点三处，且只保存在本机。")
        c5.pack(fill="x")
        body5 = c5.body

        prow = form_row(body5, "配置文件")
        self.cfg_entry = tk.Entry(prow, bd=0, relief="flat",
                                  readonlybackground=T.CARD, fg=T.TEXT,
                                  font=mono(8), highlightthickness=0,
                                  selectbackground="#cfe2ff",
                                  selectforeground=T.TEXT)
        self.cfg_entry.insert(0, str(P.cfg))
        self.cfg_entry.configure(state="readonly")
        self.cfg_entry.grid(row=0, column=1, sticky="ew")
        Button(prow, "打开文件夹", self._open_cfg_dir, kind="secondary",
               height=32, width=100).grid(row=0, column=2, padx=(10, 0))
        Button(prow, "记事本打开", self._open_cfg_file, kind="ghost",
               height=32, width=96).grid(row=0, column=3, padx=(6, 0))

        trow = form_row(body5, "隧道令牌")
        trow.pack_configure(pady=(14, 0))
        self.tok_var = tk.StringVar()
        self.tok_field = Field(trow, self.tok_var, show="•", height=36,
                               width=380, font_spec=mono(9), bg=T.CARD)
        self.tok_field.grid(row=0, column=1, sticky="ew")

        sb = tk.Frame(trow, bg=T.CARD)
        sb.grid(row=0, column=2, padx=(14, 0))
        self.tok_show = tk.BooleanVar(value=False)
        self.tok_sw = Switch(sb, value=False, bg=T.CARD, command=self._toggle_tok)
        self.tok_sw.pack(side="left")
        tk.Label(sb, text="显示", bg=T.CARD, fg=T.TEXT_2,
                 font=ui(9)).pack(side="left", padx=(6, 0))
        Button(trow, "保存", self._save_token, kind="primary",
               height=36, width=78).grid(row=0, column=3, padx=(14, 0))

        self.tok_msg = tk.Label(
            body5, text="修改后需同步更新 Worker 与落点的 TUNNEL_TOKEN。",
            bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w", justify="left",
            wraplength=U.sp(760))
        self.tok_msg.pack(fill="x", pady=(10, 0))

    # ---------- 载入 ----------

    def on_show(self) -> None:
        self._load()

    def _load(self) -> None:
        cfg: dict = {}
        try:
            cfg = json.loads(P.cfg.read_text(encoding="utf-8"))
            self.port_var.set(str(cfg.get("listen", "127.0.0.1:18888")).split(":")[-1])
        except (OSError, json.JSONDecodeError):
            self.port_var.set("18888")
        # 落点设置：三段策略 + 落点池，都按配置文件里的真实值回填
        self._load_legs(cfg)
        self._auto_state()
        # 关窗行为可能在总览「快捷开关」里改过：每次进设置页按内存里的
        # 当前值回填，避免两个页面的开关各说各话。
        keep_on = bool(getattr(self.app, "keep_on_close", False))
        self.keep_var.set(keep_on)
        self.keep_sw.set(keep_on, animate=False)
        self.keep_msg.configure(
            text=("已保存：关窗口只是收起窗口，隧道继续在后台加速，"
                  "系统代理保持指向本软件。") if keep_on else
                 ("默认关闭：点 × 就停止服务、把系统代理还原成接管前的样子，"
                  "浏览器立刻回到直连，不需要重启浏览器。"),
            fg=T.GREEN if keep_on else T.TEXT_2)
        self.cfg_entry.configure(state="normal")
        self.cfg_entry.delete(0, "end")
        self.cfg_entry.insert(0, str(P.cfg))
        self.cfg_entry.configure(state="readonly")
        self.tok_var.set(str(cfg.get("token", "")))
        self.tok_field.set_show("•" if not self.tok_show.get() else "")

    def _auto_state(self) -> None:
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Run")
            try:
                winreg.QueryValueEx(key, "EdgeCat-tunnel")
                self.auto_var.set(True)
                self.auto_sw.set(True, animate=False)
                self.auto_msg.configure(text="当前：已注册开机自启", fg=T.GREEN)
            except FileNotFoundError:
                self.auto_var.set(False)
                self.auto_sw.set(False, animate=False)
                self.auto_msg.configure(text="当前：未注册", fg=T.TEXT_2)
            finally:
                winreg.CloseKey(key)
        except OSError:
            self.auto_msg.configure(text="当前：无法读取注册表", fg=T.ORANGE)

    # ---------- 访问令牌 ----------

    def _toggle_tok(self) -> None:
        on = self.tok_sw.get()
        self.tok_show.set(on)
        self.tok_field.set_show("" if on else "•")

    def _open_cfg_dir(self) -> None:
        try:
            P.cfg.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"无法创建目录：{exc}")
            return
        self._open(P.cfg.parent)

    def _open_cfg_file(self) -> None:
        if not P.cfg.is_file():
            messagebox.showinfo(APP_NAME, "还没有配置文件，请先完成安装向导。")
            return
        self._open(P.cfg)

    def _save_token(self) -> None:
        tok = self.tok_var.get().strip()
        if len(tok) < 16:
            messagebox.showerror(APP_NAME, "令牌至少 16 个字符，太短的多半是粘错了。")
            return
        try:
            cfg = json.loads(P.cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            messagebox.showerror(APP_NAME, "还没有配置文件，请先完成安装向导。")
            return
        cfg["token"] = tok
        if not write_cfg_dict(cfg):
            messagebox.showerror(APP_NAME, "写入失败，请查看日志或磁盘权限。")
            return
        self.tok_msg.configure(text="已保存，正在重启服务…", fg=T.TEXT_2)

        def done(rc: int) -> None:
            self.tok_msg.configure(
                text="令牌已保存，服务已重启。" if rc == 0
                else "令牌已保存，但重启未成功，请到「诊断维护」查看。",
                fg=T.GREEN if rc == 0 else T.ORANGE)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    def _open(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))

    # ---------- 动作 ----------

    def _set_port_msg(self, text: str, fg: str = T.TEXT_2) -> None:
        """端口卡的结果行：平时不占高度，有话说时才出现。"""
        self.port_msg.configure(text=text, fg=fg)
        if not self.port_msg.winfo_manager():
            self.port_msg.pack(fill="x", pady=(8, 0))

    def _save_port(self) -> None:
        try:
            port = int(self.port_var.get())
            if not (1024 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "端口需为 1024–65535 之间的整数。")
            return
        try:
            cfg = json.loads(P.cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            messagebox.showerror(APP_NAME, "还没有配置文件，请先完成安装向导。")
            return
        cfg["listen"] = f"127.0.0.1:{port}"
        self._set_port_msg("正在保存并重启…", T.TEXT_2)
        if not write_cfg_dict(cfg):
            messagebox.showerror(APP_NAME, "写入失败，请查看日志或磁盘权限。")
            return

        def done(rc: int) -> None:
            self._set_port_msg(
                "已保存并重启。" if rc == 0 else "重启未成功，请查看日志。",
                T.GREEN if rc == 0 else T.RED)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    def _toggle_auto(self) -> None:
        on = self.auto_sw.get()
        self.auto_var.set(on)
        mode = "on" if on else "off"

        def done(rc: int) -> None:
            ok = rc == 0
            if not ok:
                # 失败时把开关拨回真实状态，别让界面说谎
                self.auto_sw.set(not on)
                self.auto_var.set(not on)
            self.auto_msg.configure(
                text=("已注册开机自启" if mode == "on" else "已取消开机自启")
                if ok else "操作失败（可能需要权限）",
                fg=T.GREEN if ok else T.RED)

        self.app.control(["autostart", mode], on_done=done)

    def _toggle_keep(self) -> None:
        on = self.keep_sw.get()
        self.keep_var.set(on)
        if not write_cfg_key("close_keeps_running", bool(on)):
            self.keep_sw.set(not on, animate=False)
            self.keep_var.set(not on)
            self.keep_msg.configure(text="保存失败：配置文件不可写。", fg=T.RED)
            return
        self.app.keep_on_close = bool(on)
        self.keep_msg.configure(
            text=("已保存：关窗口只是收起窗口，隧道继续在后台加速，"
                  "系统代理保持指向本软件。")
            if on else
            ("默认关闭：点 × 就停止服务、把系统代理还原成接管前的样子，"
             "浏览器立刻回到直连，不需要重启浏览器。"),
            fg=T.GREEN if on else T.TEXT_2)

    # ---------- 落点设置（v5） ----------

    @staticmethod
    def _leg_entries(cfg: dict) -> list[dict]:
        """从配置里取出落点条目（规范化 dict），去重保序（v1.0.3）。

        每项形如 {"health": url, "kind": 平台, "label": 名称, "keepalive": 秒}。
        解析统一走 landing_providers.normalize_entry，与 tunnel_client 读配置时的
        规范化一致 —— 界面显示的平台与保活间隔就是引擎实际会用的那一套。
        """
        out: list[dict] = []
        seen: set[str] = set()
        raw = cfg.get("landings") if cfg else None
        if isinstance(raw, list):
            for item in raw:
                ent = landing_providers.normalize_entry(item)
                if not ent or ent["health"] in seen:
                    continue
                seen.add(ent["health"])
                out.append(ent)
        h = str((cfg or {}).get("landing_health") or "").strip()
        if h and h not in seen:
            seen.add(h)
            out.append({"health": h})
        return out

    @classmethod
    def _leg_landings(cls, cfg: dict) -> list[str]:
        """从配置里取出落点列表（健康地址），去重保序。"""
        return [e["health"] for e in cls._leg_entries(cfg)]

    def _load_legs(self, cfg: dict) -> None:
        """按配置回填三段策略与落点列表。界面必须反映**真实行为**：
        引擎在无落点时会把 landing/auto 退化成反代，界面不能还给用户看"走落点"。"""
        entries = self._leg_entries(cfg) if cfg else []
        landings = [e["health"] for e in entries]
        mode = str(cfg.get("landing_mode") or "").strip().lower()
        if mode not in ("landing", "proxyip", "auto"):
            if not landings:
                mode = "proxyip"
            elif cfg.get("proxy_ip"):
                mode = "auto"
            else:
                mode = "landing"
        if not landings and mode in ("landing", "auto"):
            mode = "proxyip"
        # 必须 fire=False：Segmented.set 会调 _command，回填时触发一次就等于
        # 用户点了那个选项，会立刻写配置并重启 —— 打开页面就把方案改了。
        self.leg_seg.set(mode, fire=False)

        try:
            pri = int(cfg.get("landing_primary") or 0)
        except (TypeError, ValueError):
            pri = 0
        txt = LEG_DESC[mode]
        if not landings:
            txt += "（暂无落点，请在下方添加）"
        elif len(landings) > 1:
            pri = max(0, min(pri, len(landings) - 1))
            txt += f"（共 {len(landings)} 个，首选第 {pri + 1} 个）"
        self.leg_msg.configure(text=txt, fg=T.TEXT_2)

        self.leg_list.delete(0, "end")
        self.leg_list.configure(height=max(3, min(6, len(entries) or 3)))
        if not entries:
            self.leg_list.insert("end", "（尚未添加落点）")
        else:
            pri = max(0, min(pri, len(entries) - 1))
            for i, ent in enumerate(entries):
                mark = "★ 首选 " if (i == pri and len(entries) > 1) else "       "
                pf = landing_providers.profile(
                    ent.get("kind", ""), ent["health"], ent.get("keepalive"))
                lab = ent.get("label") or ""
                name = f"{lab}（{pf['short']}）" if lab else pf["short"]
                self.leg_list.insert(
                    "end",
                    f"{i + 1}. {mark} {name} · 保活 "
                    f"{landing_providers.keepalive_text(pf['keepalive'])} · {ent['health']}")
        self.leg_list_msg.configure(
            text="" if entries else "没有落点也能用：把策略选成「全走公用 PROXYIP」。",
            fg=T.TEXT_2)

    def _leg_write(self, cfg: dict) -> bool:
        """把落点池规范化后落盘：landings / landing_health（兼容旧字段）/ landing_off。"""
        entries = self._leg_entries(cfg)
        landings = [e["health"] for e in entries]
        cfg["landings"] = entries      # v1.0.3：保留 kind/label/keepalive 元数据
        if landings:
            cfg["landing_health"] = landings[0]
            cfg["landing_off"] = False
        else:
            cfg["landing_health"] = ""
            cfg["landing_off"] = True
        try:
            pri = int(cfg.get("landing_primary") or 0)
        except (TypeError, ValueError):
            pri = 0
        cfg["landing_primary"] = max(0, min(pri, max(0, len(landings) - 1)))
        cfg.pop("landing_health_saved", None)      # v4 的过渡键，v5 不再使用
        if not write_cfg_dict(cfg):
            self.leg_msg.configure(text="保存失败：请查看日志或磁盘权限。", fg=T.RED)
            return False
        return True

    def _leg_restart(self, done_text: str) -> None:
        self.leg_msg.configure(text="正在重启让设置生效…", fg=T.TEXT_2)

        def done(rc: int) -> None:
            self.leg_msg.configure(
                text=done_text if rc == 0 else "重启未成功，请到「诊断维护 → 实时日志」查看。",
                fg=T.GREEN if rc == 0 else T.RED)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    def _on_leg_mode(self) -> None:
        mode = self.leg_seg.get()
        cfg = read_cfg_safe()
        if not cfg:
            self.leg_msg.configure(text="还没有配置文件，请先完成安装向导。", fg=T.RED)
            return
        landings = self._leg_landings(cfg)
        if mode in ("landing", "auto") and not landings:
            self.leg_msg.configure(
                text="这个策略需要至少一个自建落点：请先在下面「自建落点」里添加一个。",
                fg=T.ORANGE)
            self._load_legs(cfg)
            return
        if mode == "proxyip" and landings and not messagebox.askyesno(
                "全走公用 PROXYIP",
                "切换后：\n"
                "· 不再使用你的自建落点（配置会保留，随时切回来）；\n"
                "· AI 站点会挑美国节点，但反代出口仍是共享 IP，可能被判成 VPN；\n"
                "· 目标域名对反代运营方可见（内容仍加密）。\n\n确定切换？", parent=self):
            self._load_legs(cfg)
            return
        cfg["landing_mode"] = mode
        if mode == "proxyip":
            cfg["proxy_ip"] = True
            cfg.pop("mux", None)        # v1.0.1 起 Worker 已移除 mux，固定单流
            cfg["l2"] = "auto"          # 这条腿全指 /direct，l2 关掉就什么都不通
        else:
            cfg.pop("proxy_ip", None)
        if self._leg_write(cfg):
            self._load_legs(cfg)
            self._leg_restart(f"已切换为「{dict(LEG_MODES).get(mode, mode)}」。")

    def _leg_add(self) -> None:
        cfg = read_cfg_safe()
        if not cfg:
            self.leg_msg.configure(text="还没有配置文件，请先完成安装向导。", fg=T.RED)
            return
        if len(self._leg_entries(cfg)) >= 4:
            self.leg_list_msg.configure(text="最多 4 个落点，先删掉一个再添加。", fg=T.ORANGE)
            return
        got = self._ask_landing_entry()
        if not got:
            return
        entries = self._leg_entries(cfg)
        if got["health"] in [e["health"] for e in entries]:
            self.leg_list_msg.configure(text="这个落点已经在列表里了。", fg=T.ORANGE)
            return
        entries.append(got)
        cfg["landings"] = entries
        if self._leg_write(cfg):
            self._load_legs(cfg)
            self._leg_restart("落点已添加并生效。")

    def _ask_landing_entry(self) -> dict | None:
        """「添加落点」弹窗（v1.0.3）：选平台、填地址，带出该平台的保活策略。

        平台决定默认保活间隔与失败后的唤醒方式（见 landing_providers.py），
        说明文字全部取自 profile()，界面不另写一份数字。
        """
        kinds = list(landing_providers.KINDS)
        names = [landing_providers.PROVIDERS[k]["name"] for k in kinds]
        dlg = tk.Toplevel(self)
        dlg.title("添加落点")
        dlg.configure(bg=T.CARD, padx=20, pady=18)
        dlg.transient(self.winfo_toplevel())
        dlg.resizable(False, False)

        def row_label(text: str, row: int) -> None:
            tk.Label(dlg, text=text, bg=T.CARD, fg=T.TEXT, font=ui(10),
                     anchor="w").grid(row=row, column=0, sticky="w", pady=(0, 10))

        row_label("平台", 0)
        kind_var = tk.StringVar(value=names[0])
        cb = ttk.Combobox(dlg, textvariable=kind_var, values=names,
                          state="readonly", width=36, font=ui(10))
        cb.grid(row=0, column=1, sticky="w", pady=(0, 10))

        row_label("落点地址", 1)
        url_var = tk.StringVar(value="")
        url_ent = tk.Entry(dlg, textvariable=url_var, width=38, bd=1,
                           relief="solid", font=ui(10))
        url_ent.grid(row=1, column=1, sticky="w", pady=(0, 10))

        row_label("名称（可选）", 2)
        lab_var = tk.StringVar(value="")
        tk.Entry(dlg, textvariable=lab_var, width=38, bd=1, relief="solid",
                 font=ui(10)).grid(row=2, column=1, sticky="w", pady=(0, 10))

        row_label("保活间隔", 3)
        ka_row = tk.Frame(dlg, bg=T.CARD)
        ka_row.grid(row=3, column=1, sticky="w", pady=(0, 12))
        ka_var = tk.StringVar(value="")
        tk.Entry(ka_row, textvariable=ka_var, width=10, bd=1, relief="solid",
                 font=ui(10)).pack(side="left")
        default_lb = tk.Label(ka_row, text="", bg=T.CARD, fg=T.TEXT_3, font=ui(9))
        default_lb.pack(side="left", padx=(10, 0))

        # 分隔线下面两行说明：第一行平台规则，第二行操作提醒；文字随平台切换。
        tk.Frame(dlg, bg=T.LINE_SOFT, height=1).grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        wrap = U.sp(450)
        policy_lb = tk.Label(dlg, text="", bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                             anchor="w", justify="left", wraplength=wrap)
        policy_lb.grid(row=5, column=0, columnspan=2, sticky="w")
        tip_lb = tk.Label(dlg, text="", bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                          anchor="w", justify="left", wraplength=wrap)
        tip_lb.grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 0))

        err_lb = tk.Label(dlg, text="", bg=T.CARD, fg=T.RED, font=ui(9),
                          anchor="w", justify="left", wraplength=wrap)
        err_lb.grid(row=7, column=0, columnspan=2, sticky="w", pady=(6, 0))

        res: dict = {}

        def cur_kind() -> str:
            name = kind_var.get()
            return kinds[names.index(name)] if name in names else "render"

        def refresh(*_ev) -> None:
            pf = landing_providers.profile(cur_kind())
            policy_lb.configure(text=pf["policy"])
            tip_lb.configure(text=pf["tip"])
            default_lb.configure(
                text="秒；留空用默认 " + landing_providers.keepalive_text(pf["keepalive"]))
            err_lb.configure(text="")

        def on_ok() -> None:
            url = url_var.get().strip()
            if not url:
                err_lb.configure(text="请填写落点地址，例如 https://xxx.onrender.com")
                return
            if " " in url or any(ord(c) < 32 for c in url):
                err_lb.configure(text="落点地址里不能有空格或换行。")
                return
            if "://" in url and not re.match(r"^https?://", url, re.I):
                err_lb.configure(text="地址需以 http:// 或 https:// 开头。")
                return
            if not re.match(r"^https?://", url, re.I):
                url = "https://" + url
            url = url.rstrip("/")
            if not url.endswith("/health"):
                url += "/health"
            try:
                _host = urlsplit(url).hostname or ""
            except ValueError:
                _host = ""
            if not _host:
                err_lb.configure(text="落点地址格式不对，例如 https://xxx.onrender.com")
                return
            ka_txt = ka_var.get().strip()
            ka = None
            if ka_txt:
                try:
                    _kf = float(ka_txt)
                    if _kf != _kf or _kf in (float("inf"), float("-inf")):
                        raise ValueError
                    ka = int(_kf)
                except (ValueError, OverflowError):
                    err_lb.configure(text="保活间隔填秒数（如 240），留空用默认值。")
                    return
                if not (landing_providers.MIN_KEEPALIVE <= ka
                        <= landing_providers.MAX_KEEPALIVE):
                    err_lb.configure(
                        text=f"保活间隔需在 {landing_providers.MIN_KEEPALIVE}–"
                             f"{landing_providers.MAX_KEEPALIVE} 秒之间。")
                    return
            ent = landing_providers.normalize_entry({
                "health": url, "kind": cur_kind(),
                "label": lab_var.get().strip(), "keepalive": ka})
            if not ent:
                err_lb.configure(text="落点地址无法识别，请检查后重试。")
                return
            res["ent"] = ent
            dlg.destroy()

        def on_cancel() -> None:
            dlg.destroy()

        btns = tk.Frame(dlg, bg=T.CARD)
        btns.grid(row=8, column=0, columnspan=2, sticky="e", pady=(14, 0))
        Button(btns, "取消", on_cancel, kind="ghost", height=30).pack(side="left")
        Button(btns, "确定", on_ok, kind="primary", height=30).pack(side="left", padx=(8, 0))

        cb.bind("<<ComboboxSelected>>", refresh)
        dlg.bind("<Return>", lambda _e: on_ok())
        dlg.bind("<Escape>", lambda _e: on_cancel())
        dlg.protocol("WM_DELETE_WINDOW", on_cancel)
        refresh()
        try:
            self.update_idletasks()
            dlg.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_width()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_height()) // 2
            dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        except tk.TclError:
            pass
        try:
            dlg.grab_set()
        except tk.TclError:
            pass
        url_ent.focus_set()
        dlg.wait_window()
        return res.get("ent")

    def _leg_sel(self):
        sel = self.leg_list.curselection()
        return int(sel[0]) if sel else None

    def _leg_primary(self) -> None:
        idx = self._leg_sel()
        cfg = read_cfg_safe()
        landings = self._leg_landings(cfg) if cfg else []
        if idx is None or idx >= len(landings):
            self.leg_list_msg.configure(text="先在列表里选中一个落点。", fg=T.ORANGE)
            return
        cfg["landing_primary"] = idx
        if self._leg_write(cfg):
            self._load_legs(cfg)
            self._leg_restart(f"已把第 {idx + 1} 个落点设为首选。")

    def _leg_remove(self) -> None:
        idx = self._leg_sel()
        cfg = read_cfg_safe()
        entries = self._leg_entries(cfg) if cfg else []
        if idx is None or idx >= len(entries):
            self.leg_list_msg.configure(text="先在列表里选中要删的落点。", fg=T.ORANGE)
            return
        if not messagebox.askyesno(
                "删除落点", f"确定删除这个落点？\n{entries[idx]['health']}",
                parent=self):
            return
        entries.pop(idx)
        cfg["landings"] = entries
        if not entries:
            # 一个落点都不剩就只能走反代，否则 CF 站点直接打不开
            cfg["landing_mode"] = "proxyip"
            cfg["proxy_ip"] = True
            cfg.pop("mux", None)
        try:
            pri = int(cfg.get("landing_primary") or 0)
        except (TypeError, ValueError):
            pri = 0
        cfg["landing_primary"] = max(0, min(pri - 1 if pri > idx else pri,
                                           max(0, len(entries) - 1)))
        if self._leg_write(cfg):
            self._load_legs(cfg)
            self._leg_restart("落点已删除并生效。")

    # 「维护 / 修复网络 / 路由表编辑」v6 全部搬到 DiagPage（诊断维护），
    # 这里不再保留同名方法 —— 两份实现迟早会走形。


# ============================ 访问控制 ============================


class AclPage(tk.Frame):
    """访问控制：严格出口、桌面应用接入与进程白名单。

    三件事都决定本机流量怎么走：严格出口禁止回退直连，桌面应用接入把只认
    环境变量的程序纳入代理，进程白名单限定谁能使用本地代理。访问令牌已移到
    设置页末尾。
    """

    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app

        page_header(self, "访问控制",
                    "控制直连策略、桌面应用接入与进程白名单；改完自动重启生效。")

        sc = ScrollFrame(self)
        sc.pack(fill="both", expand=True)
        box = sc.body

        # ---- 严格出口 ----
        c1 = Card(box, "严格出口",
                  "开启后 PAC 不带 DIRECT 回退，隧道失败也不回退本机直连。",
                  pad=16)
        c1.pack(fill="x", pady=(0, 10))
        body1 = c1.body

        srow = tk.Frame(body1, bg=T.CARD)
        srow.pack(fill="x")
        self.strict_sw = Switch(srow, value=False, bg=T.CARD,
                                command=self._toggle_strict)
        self.strict_sw.pack(side="left")
        tk.Label(srow, text="禁止回退本机直连", bg=T.CARD, fg=T.TEXT,
                 font=ui(10)).pack(side="left", padx=(10, 0))

        self.strict_msg = tk.Label(body1, text="", bg=T.CARD, fg=T.TEXT_2,
                                   font=ui(9), anchor="w", justify="left")
        self.strict_msg.pack(fill="x", pady=(8, 0))
        autowrap(self.strict_msg, body1, pad=8, min_w=240)
        self._strict_on = False

        # ---- 桌面应用接入（两种方式二选一，分段控件直接摆出来）----
        c2 = Card(box, "桌面应用接入",
                  "两种方式任选：改全局环境变量，或只为单个程序生成启动脚本。",
                  pad=16)
        c2.pack(fill="x", pady=(0, 10))
        body2 = c2.body

        self.env_seg = Segmented(
            body2, [("global", "全局环境变量"), ("launcher", "单应用启动脚本")],
            value="global", command=self._on_env_mode, width=280, height=32,
            bg=T.CARD)
        self.env_seg.pack(anchor="w", pady=(0, 12))
        self.env_mode = "global"

        # 方式一：全局开关（写用户环境变量，所有新进程生效）
        self.env_pane_global = tk.Frame(body2, bg=T.CARD)
        erow = tk.Frame(self.env_pane_global, bg=T.CARD)
        erow.pack(fill="x")
        self.env_sw = Switch(erow, value=False, bg=T.CARD,
                             command=self._toggle_env)
        self.env_sw.pack(side="left")
        tk.Label(erow, text="让桌面应用与命令行走 EdgeCat", bg=T.CARD,
                 fg=T.TEXT, font=ui(10)).pack(side="left", padx=(10, 0))
        self.env_msg = tk.Label(self.env_pane_global, text="", bg=T.CARD,
                                fg=T.TEXT_2, font=ui(9), anchor="w", justify="left")
        self.env_msg.pack(fill="x", pady=(8, 0))
        autowrap(self.env_msg, self.env_pane_global, pad=8, min_w=240)

        # 方式二：单应用启动脚本（只为选中的 exe 注入变量）
        self.env_pane_launcher = tk.Frame(body2, bg=T.CARD)
        lrow = tk.Frame(self.env_pane_launcher, bg=T.CARD)
        lrow.pack(fill="x")
        tk.Label(lrow, text="选一个程序生成 .cmd，双击后只对该程序生效。",
                 bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w",
                 justify="left").pack(side="left")
        lbtns = tk.Frame(lrow, bg=T.CARD)
        lbtns.pack(side="right")
        Button(lbtns, "选择 EXE 生成…", self._make_launcher, kind="secondary",
               height=30, width=118).pack(side="left")
        Button(lbtns, "打开脚本文件夹", self._open_launcher_dir, kind="ghost",
               height=30, width=118).pack(side="left", padx=(8, 0))
        self.launch_msg = tk.Label(self.env_pane_launcher, text="", bg=T.CARD,
                                   fg=T.TEXT_2, font=ui(9), anchor="w", justify="left")
        autowrap(self.launch_msg, self.env_pane_launcher, pad=8, min_w=240)

        self.env_pane_global.pack(fill="x")
        self._env_on = False

        # ---- 进程白名单 ----
        c3 = Card(box, "进程白名单",
                  "开启后只有名单内程序能使用本地代理，名单外程序访问任何网站（含国内）都会被拒。",
                  pad=16)
        c3.pack(fill="x")
        body3 = c3.body

        wrow0 = tk.Frame(body3, bg=T.CARD)
        wrow0.pack(fill="x")
        self.allow_sw = Switch(wrow0, value=False, bg=T.CARD,
                               command=self._toggle_allow)
        self.allow_sw.pack(side="left")
        tk.Label(wrow0, text="启用进程白名单", bg=T.CARD, fg=T.TEXT,
                 font=ui(10)).pack(side="left", padx=(10, 0))

        wdesc = tk.Label(
            body3,
            text="填程序名（如 msedge.exe）或完整路径，逗号、分号或换行分隔。",
            bg=T.CARD, fg=T.TEXT_3, font=ui(9), anchor="w", justify="left")
        wdesc.pack(fill="x", pady=(8, 8))
        autowrap(wdesc, body3, pad=2, min_w=240)

        wrow = tk.Frame(body3, bg=T.CARD)
        wrow.pack(fill="x")
        wrow.columnconfigure(0, weight=1)
        self.allow_var = tk.StringVar()
        self.allow_field = Field(wrow, self.allow_var, height=36,
                                 font_spec=mono(9), bg=T.CARD)
        self.allow_field.grid(row=0, column=0, sticky="ew")
        Button(wrow, "保存名单", self._save_allow, kind="primary",
               height=36, width=98).grid(row=0, column=1, padx=(10, 0))

        self.allow_msg = tk.Label(body3, text="", bg=T.CARD, fg=T.TEXT_2,
                                  font=ui(9), anchor="w", justify="left")
        self.allow_msg.pack(fill="x", pady=(8, 0))
        autowrap(self.allow_msg, body3, pad=8, min_w=240)

        # 已保存的访问控制状态（唯一真源）；用户改输入框只标「未保存」。
        self._allow_entries: list[str] = []
        self._allow_on = False
        self._allow_loading = False
        self._allow_busy = False
        self.allow_var.trace_add("write", self._on_allow_edit)

        # 总览快捷入口跳转用：滚动容器、分区卡片、待滚目标
        self._scroll = sc
        self._sections = {"strict": c1, "env": c2, "launcher": c2, "allow": c3}
        self._pending_focus: str | None = None
        # 定位高亮：卡片标题变蓝后保持 2 秒，再次点击或切走页面时立刻恢复
        self._FOCUS_HL_MS = 2000
        self._focus_lbl: tk.Label | None = None
        self._focus_job = None

    # ---------- 载入 ----------

    def on_show(self) -> None:
        self._load()

    def on_hide(self) -> None:
        """切走本页：立刻撤掉定位高亮（不必等 2 秒计时器到期）。"""
        self._clear_focus_hl()

    def _clear_focus_hl(self) -> None:
        jid, self._focus_job = self._focus_job, None
        if jid is not None:
            try:
                self.after_cancel(jid)
            except (tk.TclError, ValueError):
                pass
        lbl, self._focus_lbl = self._focus_lbl, None
        if lbl is not None:
            try:
                lbl.configure(fg=T.TEXT)
            except tk.TclError:
                pass

    # ---------- 从总览快捷入口定位 ----------

    def focus_section(self, key: str) -> None:
        """滚到对应卡片（严格出口 / 桌面应用接入 / 进程白名单），launcher 切页签。"""
        if key not in self._sections:
            return
        if key == "launcher":
            self._set_env_mode("launcher")
        elif key == "env":
            self._set_env_mode("global")
        self._pending_focus = key
        try:
            self.after(90, self._run_focus)
        except tk.TclError:
            pass

    def _set_env_mode(self, mode: str) -> None:
        try:
            self.env_seg.set(mode, fire=False)
            self.env_mode = mode
            self.env_pane_global.pack_forget()
            self.env_pane_launcher.pack_forget()
            if mode == "launcher":
                self.env_pane_launcher.pack(fill="x")
            else:
                self.env_pane_global.pack(fill="x")
        except tk.TclError:
            pass

    def _run_focus(self) -> None:
        key, self._pending_focus = self._pending_focus, None
        if not key:
            return
        card = self._sections.get(key)
        if card is None:
            return
        try:
            if not card.winfo_exists() or not self._scroll.winfo_exists():
                return
        except tk.TclError:
            return
        sc = self._scroll
        try:
            body_h = max(1, sc.body.winfo_reqheight())
            vp = max(1, sc.canvas.winfo_height())
            max_y = max(0, body_h - vp)
            y = max(0, min(max_y, card.winfo_y() - U.sp(10)))
            target = (y / max_y) if max_y else 0.0
            cur = float(sc.canvas.yview()[0])
            if max_y > 0 and abs(cur - target) > 0.002:
                def step(e, cur=cur, target=target):
                    sc.canvas.yview_moveto(cur + (target - cur) * e)
                U.tween(self, 200, step, key="acl_scroll")
            else:
                sc.canvas.yview_moveto(target)
        except tk.TclError:
            return
        lbl = getattr(card, "title_lbl", None)
        if lbl is not None:
            # 先撤掉上一张卡片的高亮与计时器，再让当前卡片标题变蓝并保持 2 秒
            self._clear_focus_hl()
            try:
                lbl.configure(fg=T.ACCENT)
                self._focus_lbl = lbl
                self._focus_job = self.after(self._FOCUS_HL_MS,
                                             self._clear_focus_hl)
            except tk.TclError:
                pass

    def _load(self) -> None:
        cfg: dict = {}
        try:
            cfg = json.loads(P.cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        self._strict_on = bool(cfg.get("strict_egress", False))
        self.strict_sw.set(self._strict_on, animate=False)
        self._paint_strict_status()

        self._env_on = bool(cfg.get("env_proxy_on", False))
        self.env_sw.set(self._env_on, animate=False)
        self._paint_env_status()
        self._set_launch_msg("")

        allow_raw = cfg.get("proxy_allow")
        if isinstance(allow_raw, (list, tuple)):
            allow_text = ", ".join(str(x) for x in allow_raw if str(x).strip())
        elif isinstance(allow_raw, str):
            allow_text = allow_raw
        else:
            allow_text = ""
        self._allow_loading = True
        try:
            self._allow_entries = _split_allow_text(allow_text)
            self._allow_on = bool(cfg.get("proxy_allow_on", False))
            self.allow_var.set(", ".join(self._allow_entries))
            self.allow_sw.set(self._allow_on, animate=False)
        finally:
            self._allow_loading = False
        self._paint_allow_status()

    # ---------- 严格出口 ----------

    def _set_strict_msg(self, text: str, fg: str) -> None:
        self.strict_msg.configure(text=text, fg=fg)

    def _paint_strict_status(self) -> None:
        if self._strict_on:
            self._set_strict_msg(
                "已启用：隧道失败与 PAC 均不回退直连；代理失联时由看门狗撤销系统代理恢复上网。", T.GREEN)
        else:
            self._set_strict_msg(
                "未启用：未知域名会先试直连，隧道失败可能回退直连。", T.TEXT_2)

    def _toggle_strict(self) -> None:
        """开关「严格出口」：写入 strict_egress 并重启服务使其生效。"""
        want = bool(self.strict_sw.get())
        if not read_cfg_safe():
            self.strict_sw.set(self._strict_on, animate=False)
            messagebox.showinfo(APP_NAME, "还没有配置文件，请先完成安装向导。")
            return
        if not write_cfg_keys({"strict_egress": want}):
            self.strict_sw.set(self._strict_on, animate=False)
            messagebox.showerror(APP_NAME, "保存失败：配置文件不可写。")
            return
        self._strict_on = want
        self.strict_sw.set(want, animate=False)
        self._set_strict_msg("正在保存并重启服务…", T.TEXT_2)

        def done(rc: int) -> None:
            if rc == 0:
                self._paint_strict_status()
            else:
                self._set_strict_msg("已保存，但服务重启未成功，请到「诊断维护」查看。",
                                     T.ORANGE)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    # ---------- 桌面应用接入 ----------

    def _set_env_msg(self, text: str, fg: str) -> None:
        self.env_msg.configure(text=text, fg=fg)

    def _paint_env_status(self) -> None:
        """按「配置 + 注册表实际值」一起画：配置开了但变量没写进去要如实提示。

        环境变量改为监听就绪后才写入，服务没起来（或重启失败）时仅看配置会
        误报"已启用"；反过来手动清掉变量后配置仍是 true。两种情况都在这里兜住。
        """
        try:
            real = env_proxy.inspect(self._current_port())
        except Exception:
            real = {"active": False, "backup": False}
        if self._env_on and real.get("active"):
            self._set_env_msg(
                "已启用：新启动的程序会走 EdgeCat，已运行的需完全退出重开。", T.GREEN)
        elif self._env_on:
            self._set_env_msg(
                "配置已开启，环境变量尚未写入（服务未运行或正在重启）。", T.ORANGE)
        elif real.get("active") or real.get("backup"):
            self._set_env_msg(
                "已关闭，但系统里仍有指向本端口的残留变量（停止服务会清理）。", T.ORANGE)
        else:
            self._set_env_msg(
                "未启用：只认环境变量的程序会直接出网。", T.TEXT_2)

    def _on_env_mode(self) -> None:
        """分段控件切换：同一时刻只显示一种方式的内容。"""
        mode = self.env_seg.get()
        if mode == self.env_mode:
            return
        self.env_mode = mode
        self.env_pane_global.pack_forget()
        self.env_pane_launcher.pack_forget()
        if mode == "launcher":
            self.env_pane_launcher.pack(fill="x")
        else:
            self.env_pane_global.pack(fill="x")

    def _set_launch_msg(self, text: str, fg: str = T.TEXT_2) -> None:
        self.launch_msg.configure(text=text, fg=fg)
        if text:
            if not self.launch_msg.winfo_manager():
                self.launch_msg.pack(fill="x", pady=(8, 0))
        else:
            self.launch_msg.pack_forget()

    def _toggle_env(self) -> None:
        """开关「桌面应用接入」：写入 env_proxy_on 并重启服务使其生效。"""
        want = bool(self.env_sw.get())
        if not read_cfg_safe():
            self.env_sw.set(self._env_on, animate=False)
            messagebox.showinfo(APP_NAME, "还没有配置文件，请先完成安装向导。")
            return
        if not write_cfg_keys({"env_proxy_on": want}):
            self.env_sw.set(self._env_on, animate=False)
            messagebox.showerror(APP_NAME, "保存失败：配置文件不可写。")
            return
        self._env_on = want
        self.env_sw.set(want, animate=False)
        self._set_env_msg("正在保存并重启服务…", T.TEXT_2)

        def done(rc: int) -> None:
            if rc == 0:
                self._paint_env_status()
            else:
                self._set_env_msg("已保存，但服务重启未成功，请到「诊断维护」查看。",
                                  T.ORANGE)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    # ---------- 进程白名单 ----------

    def _set_allow_msg(self, text: str, fg: str) -> None:
        self.allow_msg.configure(text=text, fg=fg)

    def _paint_allow_status(self) -> None:
        """按已保存的配置画状态行（真源：_allow_entries / _allow_on）。"""
        entries, on = self._allow_entries, self._allow_on
        if on and entries:
            self._set_allow_msg(
                f"已生效：仅名单内的 {len(entries)} 项程序可使用本地代理，其余程序访问网站会被拒。", T.GREEN)
        elif on:
            self._set_allow_msg(
                "开关已打开但名单为空；请填写允许的程序并保存。", T.ORANGE)
        else:
            self._set_allow_msg(
                "未启用：本机任何程序都能使用本地代理。", T.TEXT_2)

    def _on_allow_edit(self, *_a) -> None:
        if self._allow_loading or self._allow_busy:
            return
        entries = _split_allow_text(self.allow_var.get())
        saved = [e.lower() for e in self._allow_entries]
        if [e.lower() for e in entries] != saved:
            self._set_allow_msg(
                "名单有修改尚未保存，点「保存名单」后生效。", T.ORANGE)
        else:
            self._paint_allow_status()

    def _toggle_allow(self) -> None:
        want = self.allow_sw.get()
        if want:
            entries = _split_allow_text(self.allow_var.get())
            if not entries:
                self.allow_sw.set(False, animate=False)
                self._set_allow_msg(
                    "名单为空，无法开启：请先填写允许的程序。", T.ORANGE)
                return
            self._apply_allow(entries, True)
        else:
            self._apply_allow(None, False)

    def _save_allow(self) -> None:
        entries = _split_allow_text(self.allow_var.get())
        on = self.allow_sw.get()
        if on and not entries:
            self._set_allow_msg(
                "开关已打开但名单为空：请填写至少一个允许的程序。", T.ORANGE)
            return
        self._apply_allow(entries, on)

    def _apply_allow(self, entries: list[str] | None, on: bool) -> None:
        updates: dict = {"proxy_allow_on": bool(on)}
        if entries is not None:
            updates["proxy_allow"] = list(entries)
        if not write_cfg_keys(updates):
            self.allow_sw.set(self._allow_on, animate=False)
            self._paint_allow_status()
            messagebox.showerror(APP_NAME, "保存失败：配置文件不可写。")
            return
        self._allow_busy = True
        if entries is not None:
            self._allow_loading = True
            try:
                self.allow_var.set(", ".join(entries))
            finally:
                self._allow_loading = False
            self._allow_entries = list(entries)
        self._allow_on = bool(on)
        self._set_allow_msg("正在保存并重启服务…", T.TEXT_2)

        def done(rc: int) -> None:
            self._allow_busy = False
            self.allow_sw.set(self._allow_on, animate=False)
            if rc == 0:
                self._paint_allow_status()
            else:
                self._set_allow_msg(
                    "已保存，但服务重启未成功，请到「诊断维护」查看。", T.ORANGE)
            self.app.pages["dash"].refresh()

        self.app.control(["restart", "--bg"], on_done=done)

    # ---------- 单应用启动脚本 ----------

    def _current_port(self) -> int:
        addr = str(read_cfg_safe().get("listen") or "127.0.0.1:18888")
        try:
            return int(addr.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            return 18888

    def _make_launcher(self) -> None:
        exe = filedialog.askopenfilename(
            title="选择要经 EdgeCat 出网的程序",
            filetypes=[("Windows 程序", "*.exe"), ("所有文件", "*.*")],
            parent=self)
        if not exe:
            return
        try:
            out = app_launcher.write_launcher(exe, self._current_port())
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"生成失败：{exc}")
            return
        self._set_launch_msg(
            f"已生成：{out}（先启动 EdgeCat，再双击脚本启动程序）", T.GREEN)
        dash = self.app.pages.get("dash")
        if dash is not None and hasattr(dash, "_rebuild_quick"):
            try:
                dash._rebuild_quick(False)
            except Exception:  # noqa: BLE001
                pass

    def _open_launcher_dir(self) -> None:
        d = app_launcher.launcher_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"无法创建目录：{exc}")
            return
        self._open(d)

    def _open(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))


class EditorWindow(tk.Toplevel):
    """路由表编辑器：保存前自动备份，并用程序自身的解析器校验。

    ``on_saved`` 在每次保存成功后回调 —— 诊断维护页拿它刷新行尾的
    「N 条 · 修改于 …」，否则用户改完关掉编辑器，看到的还是旧数字。
    """

    def __init__(self, parent: tk.Misc, path: Path, on_saved=None) -> None:
        super().__init__(parent)
        self.path = path
        self._on_saved = on_saved
        self.title(f"编辑 {path.name} — {APP_NAME}")
        self.geometry("820x660")
        self.configure(bg=T.BG)
        self.transient(parent)

        head = tk.Frame(self, bg=T.BG)
        head.pack(fill="x", padx=24, pady=(20, 12))
        tk.Label(head, text=path.name, bg=T.BG, fg=T.TEXT,
                 font=ui(15, "bold")).pack(side="left")
        tk.Label(head, text="格式：每行「域名 动作 优先级」，# 开头为注释",
                 bg=T.BG, fg=T.TEXT_3, font=ui(9)).pack(side="left", padx=(12, 0))

        wrap = tk.Frame(self, bg=T.BG)
        wrap.pack(fill="both", expand=True, padx=24)
        self.txt = tk.Text(wrap, wrap="none", bd=0, relief="flat", bg=T.CARD,
                           fg=T.TEXT, insertbackground=T.ACCENT,
                           font=mono(10), padx=14, pady=12,
                           spacing1=1, spacing3=2,
                           selectbackground="#d6e4fb",
                           highlightbackground=T.LINE, highlightthickness=1)
        ybar = ttk.Scrollbar(wrap, orient="vertical", command=self.txt.yview)
        xbar = ttk.Scrollbar(wrap, orient="horizontal", command=self.txt.xview)
        self.txt.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.txt.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        foot = tk.Frame(self, bg=T.BG)
        foot.pack(fill="x", padx=24, pady=16)
        Button(foot, "保存", self._save, kind="primary",
               height=34, width=88).pack(side="left")
        Button(foot, "另存为…", self._save_as, kind="secondary",
               height=34, width=96).pack(side="left", padx=(8, 0))
        self.msg = tk.Label(foot, text="", bg=T.BG, fg=T.TEXT_2, font=ui(9))
        self.msg.pack(side="left", padx=(14, 0))

        try:
            self.txt.insert("1.0", self.path.read_text(encoding="utf-8"))
        except OSError as exc:
            self.msg.configure(text=f"读取失败：{exc}", fg=T.RED)

    def _content(self) -> str:
        return self.txt.get("1.0", "end-1c").replace("\r\n", "\n")

    def _save(self) -> None:
        if not messagebox.askyesno(APP_NAME, "保存后 3 秒内自动生效。继续？"):
            return
        backup = self.path.with_name(
            f"{self.path.stem}.bak-{time.strftime('%Y%m%d-%H%M%S')}{self.path.suffix}")
        try:
            if self.path.is_file():
                backup.write_bytes(self.path.read_bytes())
            self.path.write_text(self._content() + "\n", encoding="utf-8", newline="")
        except OSError as exc:
            self.msg.configure(text=f"保存失败：{exc}", fg=T.RED)
            return
        self.msg.configure(text=f"已保存，备份 {backup.name}", fg=T.GREEN)
        if self._on_saved is not None:
            try:
                self._on_saved()
            except Exception:  # noqa: BLE001  回调出错不该吃掉"已保存"
                pass

    def _save_as(self) -> None:
        target = filedialog.asksaveasfilename(
            parent=self, defaultextension=".txt",
            initialfile=self.path.name, initialdir=str(self.path.parent))
        if not target:
            return
        try:
            Path(target).write_text(self._content() + "\n", encoding="utf-8", newline="")
            self.msg.configure(text=f"已另存 {Path(target).name}", fg=T.GREEN)
        except OSError as exc:
            self.msg.configure(text=f"另存失败：{exc}", fg=T.RED)


# ============================ 诊断维护 · 小组件 ============================

# 测速网格的初始站名，必须与 ecat_setup_api.VERIFY_TARGETS 同序。
# 服务端每次实测会先发一行 @@SITES@@ 带上真实清单，对不上时网格会自己重建，
# 所以这里只是"首屏就有一张完整的表"，不是第二份真相。
SITE_PROBE = ["百度", "哔哩哔哩", "知乎", "淘宝", "微博",
              "Google", "YouTube", "ChatGPT", "Claude", "Gemini",
              "OpenAI API", "GitHub", "Hugging Face", "X", "Reddit",
              "Wikipedia", "Netflix", "Spotify", "Telegram", "Cloudflare"]


class SitePanel(tk.Frame):
    """20 个代表站点的连通与耗时：5 列 × 4 行网格。

    为什么不用日志文本：20 行文字要 20 行高度，"哪几个红了"还得逐行扫；
    摊成 4 行网格后一眼扫完，颜色把"慢"和"不通"直接挑出来 ——
    测速表的价值在扫视，不在逐条阅读。
    每格三个元素：状态点、站名、耗时（未测时是「—」）。

    v8：整格收小一号（站名 9→8pt、耗时 8→7pt、行距 6→3px）。10 个汉字以上的
    站名本来就是"看一眼认出来"的用途，1pt 的差别不影响识别；省下来的高度
    直接变成下面实时日志的行数。

    v9：再收一档到编辑极限（站名 8→7pt、圆点 6→5、行距 3→1px）。四行网格的
    高度几乎全被"字高 + 行距"吃掉，7pt 是这套字体下仍能认出汉字的最小值；
    耗时是第二信息、只在扫到红点时才会去看，单独再降一档。
    """

    COLS = 5
    SLOW = 3.0          # 走隧道 3 秒以上，用户能明显感觉到卡

    def __init__(self, parent: tk.Misc, sites: list[str],
                 bg: str = T.CARD) -> None:
        super().__init__(parent, bg=bg)
        self._bg = bg
        self._names: list[str] = []
        self._cells: dict[str, tuple[tk.Label, tk.Label, tk.Label]] = {}
        for c in range(self.COLS):
            self.columnconfigure(c, weight=1, uniform="site")
        self.set_sites(sites)

    def set_sites(self, sites: list[str]) -> None:
        """重建格子（服务端清单变了才走这里，正常实测一次都不重建）。"""
        sites = [str(s) for s in sites]
        if sites == self._names:
            return
        for w in self.winfo_children():
            w.destroy()
        self._cells.clear()
        self._names = sites
        for i, name in enumerate(sites):
            r, c = divmod(i, self.COLS)
            cell = tk.Frame(self, bg=self._bg)
            # v8：整格收小一号 —— 站名 9→8、耗时 8→7、行距 6→3。
            # v9：行距 3→1，四行再省 8px，全部让给上面的自检输出。
            cell.grid(row=r, column=c, sticky="ew",
                      padx=(0, U.sp(10)), pady=(0, U.sp(1)))
            dot = tk.Label(cell, text="●", bg=self._bg, fg=T.TEXT_3, font=ui(5))
            dot.pack(side="left")
            lbl = tk.Label(cell, text=name, bg=self._bg, fg=T.TEXT_2,
                           font=ui(7), anchor="w")
            lbl.pack(side="left", padx=(U.sp(4), 0), fill="x", expand=True)
            val = tk.Label(cell, text="—", bg=self._bg, fg=T.TEXT_3,
                           font=mono(6), anchor="e")
            val.pack(side="right")
            self._cells[name] = (dot, lbl, val)

    def reset(self) -> None:
        for dot, lbl, val in self._cells.values():
            dot.configure(fg=T.TEXT_3)
            lbl.configure(fg=T.TEXT_2)
            val.configure(text="—", fg=T.TEXT_3)

    def set_result(self, item: dict) -> None:
        cell = self._cells.get(str(item.get("label", "")))
        if cell is None:
            return
        dot, lbl, val = cell
        sec = item.get("seconds")
        sec = float(sec) if isinstance(sec, (int, float)) else 0.0
        if item.get("ok"):
            color = T.ORANGE if sec >= self.SLOW else T.GREEN
            dot.configure(fg=color)
            lbl.configure(fg=T.TEXT)
            val.configure(text=f"{sec:.1f}s", fg=color)
            return
        err = str(item.get("error", "")).lower()
        # 失败要分"超时"和"被拒"：前者多半是落点没醒，后者多半是站点风控
        val.configure(text="超时" if "tim" in err else "失败", fg=T.RED)
        dot.configure(fg=T.RED)
        lbl.configure(fg=T.TEXT_2)


class _EditRow(tk.Frame):
    """可点击的一行：左边名称 + 状态摘要，右边「编辑 ›」。

    v7 把原来「打开 / 编辑 / 清空」三个小按钮换成整行可点：
    三个按钮挤在同一行里既看不清、也点不准，而这一行本来只有一件事 —— 编辑。
    整行点击是列表类界面的标准做法，行高够大，鼠标不用瞄准。
    """

    def __init__(self, parent: tk.Misc, title: str, on_open,
                 bg: str = T.CARD) -> None:
        super().__init__(parent, bg=bg, cursor="hand2")
        self._bg = bg
        self._on_open = on_open

        left = tk.Frame(self, bg=bg)
        left.pack(side="left", fill="x", expand=True, pady=U.sp(5))
        self.title = tk.Label(left, text=title, bg=bg, fg=T.TEXT,
                              font=ui(10), anchor="w")
        self.title.pack(side="left")
        self.meta = tk.Label(left, text="", bg=bg, fg=T.TEXT_3,
                             font=ui(8), anchor="w")
        self.meta.pack(side="left", padx=(U.sp(10), 0))

        self.act = tk.Label(self, text="编辑 ›", bg=bg, fg=T.ACCENT, font=ui(9))
        self.act.pack(side="right", pady=U.sp(5))

        self._kids = [left, self.title, self.meta, self.act]
        for w in [self] + self._kids:
            w.bind("<Button-1>", lambda _e: self._on_open())
            w.bind("<Enter>", lambda _e: self._paint(T.FILL))
            w.bind("<Leave>", lambda _e: self._paint(self._bg))

    def set_meta(self, text: str, color: str = T.TEXT_3) -> None:
        self.meta.configure(text=text, fg=color)

    def _paint(self, color: str) -> None:
        try:
            self.configure(bg=color)
            for w in self._kids:
                w.configure(bg=color)
        except tk.TclError:
            pass


# ============================ 诊断维护 ============================

class DiagPage(tk.Frame):
    """诊断 + 维护。

    v6 把「设置 → 维护」合到这一页，改名「诊断维护」。
    v7 再收一次：维护卡从「两个文件 × 三个按钮」压成「两行可点条目」，
    白名单/学习表点一下就能改，按钮只剩打开文件夹、安装目录、修复网络；
    自检与实测改成「自检输出 + 20 站测速网格」。
    v9 把高度重新分配回"看图的地方"：自检输出 3→6 行、实时日志 5→8 行，
    代价是测速网格的字号与行距再降一档（见 SitePanel）—— 网格只用来看颜色，
    输出和日志却要一行一行读，同样的高度给后者才有用。
    """

    # 维护对象：显示名 → 文件名。顺序即界面顺序。
    TABLES = [("白名单", "白名单.txt"), ("学习表", "学习表.txt")]

    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app
        self.auto = tk.BooleanVar(value=False)
        self._tick: str | None = None

        page_header(self, "诊断维护",
                    "上半页维护路由表与网络，下半页自检、测速与日志 —— "
                    "页面上从哪一行开始不对，就从那一行开始修。")

        # 三张卡（维护 + 自检 + 日志）在小窗口里一定超过一屏，整页用滚动容器兜住，
        # 窗口再矮三块也都能滚到，鼠标停在任意位置都能上下翻。
        sc = ScrollFrame(self)
        sc.pack(fill="both", expand=True)
        box = sc.body

        # ---- 维护：先动作、后对象 ----
        # v8 按用户要求把顺序倒过来：动作按钮在上，白名单/学习表两块条目在下。
        # 原来的顺序是「先看两个文件、再跨过去找按钮」，主次反了 —— 打开这一页
        # 十次有九次是为了直接动手（打开文件夹、修网络），文件清单只是备查。
        c0 = Card(box, "维护", pad=16,
                  sub="白名单决定「哪些站强制走哪条腿」，学习表记下客户端的实测结论；"
                      "点整行直接编辑，保存前自动备份。")
        c0.pack(fill="x", pady=(0, 8))

        r2 = btn_row(c0.body)
        Button(r2, "打开路由表文件夹", lambda: self._open(P.routing), kind="ghost",
               height=30, width=132).pack(side="left")
        Button(r2, "打开安装目录", lambda: self._open(P.root), kind="ghost",
               height=30, width=112).pack(side="left", padx=(8, 0))
        # 「修复网络」是这一卡里唯一会改变系统状态的动作用，单独靠右：
        # 和两个"只是看看"的浏览按钮并排，容易误点。
        Button(r2, "修复网络", self._netfix, kind="primary",
               height=30, width=92).pack(side="right")

        # 表格区：上面一条细线与动作区隔开，两行之间再用更浅的一条分开
        tk.Frame(c0.body, bg=T.LINE_SOFT, height=1).pack(fill="x", pady=(12, 2))
        self.rows: dict[str, _EditRow] = {}
        for i, (label, name) in enumerate(self.TABLES):
            if i:
                tk.Frame(c0.body, bg=T.LINE_SOFT, height=1).pack(fill="x")
            row = _EditRow(c0.body, label, lambda k=name: self._edit(k))
            row.pack(fill="x")
            self.rows[name] = row

        # 反馈行：默认**不挂出来**。它只在"修复网络"跑完、或编辑失败时才有内容，
        # 常年占着 30px 只为了让用户预先读到一句说明，不划算 —— 省下的高度
        # 留给下面的实时日志，那才是滚到这里要看的东西。
        self.maint_msg = tk.Label(
            c0.body, text="", bg=T.CARD, fg=T.TEXT_3, font=ui(9), anchor="w",
            justify="left", wraplength=U.sp(760))
        self._refresh_tables()

        # ---- 自检与实测 ----
        c1 = Card(box, "自检与实测", pad=16,
                  sub="自检看环境、端口、代理归属与证书；实测让 20 个代表站点各走一遍"
                      "本地代理，顺带量出每个站的连接耗时。")
        c1.pack(fill="x", pady=(0, 8))
        row = btn_row(c1.body)
        Button(row, "运行自检", self._diag, kind="primary",
               height=34, width=110).pack(side="left")
        Button(row, "站点实测", self._verify, kind="secondary",
               height=34, width=110).pack(side="left", padx=(8, 0))
        Button(row, "清空输出", self.out_clear, kind="ghost",
               height=34, width=96).pack(side="left", padx=(8, 0))

        # rows=6：v9 用户反馈"信息太少"。自检一轮 12 条、"实测"开头还有三行
        # 汇总，3 行可视区只够看最后两条结论，前后因果全在滚动条外面 ——
        # 这块本来就该是这一页的主人，占多两行不算奢侈。
        # 高度来源：测速网格缩了一档（见 SitePanel），多的部分由页内滚动兜住。
        self.out = LogView(c1.body, rows=6, bg=T.CARD, scrollbar=True)
        self.out.pack(fill="x", pady=(12, 0))
        self.out.append("（尚未运行：点「运行自检」检查环境与端口，点「站点实测」验证链路。）")

        tk.Frame(c1.body, bg=T.LINE_SOFT, height=1).pack(fill="x", pady=(10, 6))
        head = tk.Frame(c1.body, bg=T.CARD)
        head.pack(fill="x", pady=(0, 4))
        tk.Label(head, text="站点测速", bg=T.CARD, fg=T.TEXT, font=ui(9, "bold")
                 ).pack(side="left")
        self.site_pill = Pill(head, "尚未测速", T.TEXT_3, T.FILL, bg=T.CARD)
        self.site_pill.pack(side="left", padx=(10, 0))

        self.sites = SitePanel(c1.body, SITE_PROBE, bg=T.CARD)
        self.sites.pack(fill="x")

        # ---- 实时日志 ----
        c2 = Card(box, title="实时日志", pad=16)
        c2.pack(fill="x")
        row2 = tk.Frame(c2.body, bg=T.CARD)
        row2.pack(fill="x")
        self.log_sw = Switch(row2, value=False, bg=T.CARD, command=self._schedule)
        self.log_sw.pack(side="left")
        tk.Label(row2, text="每 2 秒自动刷新", bg=T.CARD, fg=T.TEXT,
                 font=ui(9)).pack(side="left", padx=(10, 0))
        Button(row2, "打开日志文件", self._open_log, kind="ghost",
               height=34, width=110).pack(side="left", padx=(16, 0))

        # v8：测速网格收小一号省下约两行，把这部分还给日志（4 → 5 行）。
        # v9：再抬到 8 行。日志是"出问题才看"，但真到要看的时候，五行只够
        # 看到最后几行 —— 一次重连风暴就把关键的三行握手记录顶出去了。
        self.logtext = LogView(c2.body, rows=8, bg=T.CARD, scrollbar=True)
        self.logtext.pack(fill="x", pady=(12, 0))

    def on_show(self) -> None:
        self._refresh_tables()
        self._load_log()

    def out_clear(self) -> None:
        self.out.clear()
        self.sites.reset()
        self.site_pill.set("尚未测速", T.TEXT_3)

    # ---------- 维护：白名单 / 学习表 ----------

    def _refresh_tables(self) -> None:
        """把两份表的规模与修改时间写到行尾 —— 一眼能看出"改没改对"。"""
        for label, name in self.TABLES:
            row = self.rows.get(name)
            if row is None:
                continue
            row.set_meta(self._table_meta(name))

    def _table_meta(self, name: str) -> str:
        path = P.routing / name
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            mtime = path.stat().st_mtime
        except OSError:
            return "文件缺失"
        # 注释行与空行不算规则：白名单头部本来就是说明文字
        rules = [ln for ln in raw.splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        when = time.strftime("%m-%d %H:%M", time.localtime(mtime))
        return f"{len(rules)} 条 · 修改于 {when}"

    def _say(self, text: str, color: str = T.TEXT_2) -> None:
        """在维护卡底部临时显示一行反馈。

        这行平时不挂出来（见构造处的说明），需要时才 pack —— 挂出来后维护卡
        会长高 30px，但整页可滚，代价只是"这一次多滚一点"。
        """
        self.maint_msg.configure(text=text, fg=color)
        if self.maint_msg.winfo_manager() != "pack":
            self.maint_msg.pack(fill="x", pady=(8, 0))

    def _edit(self, name: str) -> None:
        path = P.routing / name
        if not path.is_file():
            self._say(f"找不到 {path}", T.RED)
            return
        EditorWindow(self.app, path, on_saved=self._refresh_tables)

    def _open(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def _netfix(self) -> None:
        """一键把网络还原成干净状态，并把结果直接摆到用户面前。"""
        self._say("正在检查并还原网络配置…", T.TEXT_2)
        lines: list[str] = []

        def done(rc: int) -> None:
            ok = rc == 0
            self._say(
                "网络已恢复：系统代理已还原，直连自证通过。" if ok
                else "直连探测未通过 —— 问题可能不在本软件，见弹窗提示。",
                T.GREEN if ok else T.ORANGE)
            detail = "\n".join([ln for ln in lines if ln.strip()][-7:]) or "（无输出）"
            if ok:
                messagebox.showinfo(APP_NAME, f"网络已恢复。\n\n{detail}")
            else:
                messagebox.showwarning(APP_NAME, f"直连未通过。\n\n{detail}")

        self.app.task([P.python, "-u", str(P.control), "netfix"],
                      on_line=lines.append, on_done=done)

    # ---------- 日志与自检 ----------

    def _open_log(self) -> None:
        if P.log.is_file():
            try:
                os.startfile(str(P.log))  # noqa: S606
            except OSError as exc:
                messagebox.showerror(APP_NAME, str(exc))
        else:
            messagebox.showinfo(APP_NAME, "还没有日志文件。")

    def _schedule(self) -> None:
        self.auto.set(self.log_sw.get())
        if self._tick:
            self.after_cancel(self._tick)
            self._tick = None
        if self.auto.get():
            self._tick = self.after(2000, self._tick_log)

    def _tick_log(self) -> None:
        self._load_log()
        if self.auto.get():
            self._tick = self.after(2000, self._tick_log)

    def _load_log(self) -> None:
        # 同样只读尾部：诊断页要看的永远是"刚刚发生了什么"，
        # 而从几十 MB 的文件头读到尾会让这一页在长跑机器上卡住。
        raw = read_log_tail()
        if not raw:
            return
        self.logtext.set(raw.splitlines()[-200:])

    def _diag(self) -> None:
        self.out.clear()
        self.out.append("正在运行自检…（包含端口、路由、证书等检查）\n")
        self.app.control(["diag"], on_line=self.out.append,
                         on_done=lambda _r: self.out.append("\n自检结束。"))

    def _verify(self) -> None:
        """20 个代表站点各走一遍本地代理，逐站填进测速网格。

        结果有两个来源：服务端每探完一个站就发一行 ``@@SITE@@``（到了就填一格，
        边测边看），最后一行 ``@@RESULT@@`` 带全量结果（收尾对账用）。
        """
        self.out.clear()
        self.sites.reset()
        self.site_pill.set("测速中…", T.ACCENT)
        port = 18888
        try:
            cfg = json.loads(P.cfg.read_text(encoding="utf-8"))
            port = int(str(cfg.get("listen", "127.0.0.1:18888")).split(":")[-1])
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        self.out.append(f"正在通过本地代理（127.0.0.1:{port}）测 20 个代表站点…")

        def line(s: str) -> None:
            if s.startswith("@@SITES@@"):
                # 服务端清单与界面内置清单不一致时，按服务端的重建网格
                try:
                    self.sites.set_sites(json.loads(s[len("@@SITES@@"):]))
                except json.JSONDecodeError:
                    pass
                return
            if s.startswith("@@SITE@@"):
                try:
                    self.sites.set_result(json.loads(s[len("@@SITE@@"):]))
                except json.JSONDecodeError:
                    pass
                return
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                # 用全量结果再对一次账：漏了哪条 @@SITE@@ 也补得回来
                for item in d.get("results", []):
                    self.sites.set_result(item)
                passed, total = d.get("passed"), d.get("total")
                avg = d.get("average")
                bad = d.get("critical_failed") or []
                if d.get("ok"):
                    self.site_pill.set(f"{passed}/{total} 通过 · 平均 {avg}s", T.GREEN)
                    self.out.append("")
                    self.out.append(f"{passed}/{total} 站点连通，关键站点全部正常。")
                else:
                    self.site_pill.set(f"{passed}/{total} 通过 · 关键站不通", T.RED)
                    self.out.append("")
                    self.out.append(
                        f"关键站点不通：{'、'.join(bad)}。先看落点是否在冷启动、"
                        "上游 Worker 是否可用；其余红格子多半是站点自身的风控，不影响日常。")
                return
            # 「  ✓ 百度 1.2s」这类逐站行已经进网格了，再抄一遍只是噪音
            if s.strip().startswith(("✓", "✗")):
                return
            self.out.append(s)

        self.app.api("verify", ["--port", str(port)], on_line=line)


# ============================ 文档 ============================

class _DocRow(tk.Frame):
    """文档列表的一行：悬停变色、双击打开。自绘比 Treeview 更像原生列表。"""

    def __init__(self, parent: tk.Misc, name: str, size: str, on_open) -> None:
        super().__init__(parent, bg=T.CARD, cursor="hand2")
        self._on_open = on_open
        self._children: list[tk.Misc] = []

        left = tk.Frame(self, bg=T.CARD)
        left.pack(side="left", fill="x", expand=True, padx=(14, 0), pady=9)
        self.title = tk.Label(left, text=name, bg=T.CARD, fg=T.TEXT,
                              font=ui(10), anchor="w")
        self.title.pack(fill="x")
        self._children += [left, self.title]

        self.size = tk.Label(self, text=size, bg=T.CARD, fg=T.TEXT_3,
                             font=mono(8))
        self.size.pack(side="right", padx=(10, 14))
        self._children.append(self.size)

        self._bind_all(self)
        for w in self._children:
            self._bind_all(w)

    def _bind_all(self, w: tk.Misc) -> None:
        w.bind("<Enter>", lambda _e: self._paint(T.FILL))
        w.bind("<Leave>", lambda _e: self._paint(T.CARD))
        w.bind("<Double-1>", lambda _e: self._on_open())

    def _paint(self, color: str) -> None:
        try:
            self.configure(bg=color)
            for w in self._children:
                w.configure(bg=color)
        except tk.TclError:
            pass


class DocsPage(tk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app

        page_header(self, "文档",
                    "灯下的一本说明书：双击条目用系统程序打开，急用时先翻「快速开始」。")

        card = Card(self, stretch=True)
        card.pack(fill="both", expand=True)

        # 先占住底部工具条，再让列表吃掉剩余空间（顺序反了会被列表挤没）
        foot = tk.Frame(card.body, bg=T.CARD)
        foot.pack(side="bottom", fill="x", pady=(12, 0))
        Button(foot, "打开文档文件夹", lambda: self._open_dir(P.docs),
               kind="secondary", height=32, width=132).pack(side="left")
        self.count_lbl = tk.Label(foot, text="", bg=T.CARD, fg=T.TEXT_3,
                                  font=ui(9))
        self.count_lbl.pack(side="left", padx=(12, 0))

        sc = ScrollFrame(card.body, bg=T.CARD)
        sc.pack(fill="both", expand=True)
        self.listbox = sc.body
        self.listbox.configure(bg=T.CARD)

        self.files: list[Path] = []
        self._scan()

    def _scan(self) -> None:
        candidates: list[Path] = []
        if P.docs.is_dir():
            candidates += sorted(P.docs.glob("*"))
        home_doc = P.root / "README.txt"
        if home_doc.is_file():
            candidates.append(home_doc)
        route_doc = P.routing / "说明-怎么维护.md"
        if route_doc.is_file():
            candidates.append(route_doc)

        for f in candidates:
            if not f.is_file():
                continue
            try:
                size = f.stat().st_size
            except OSError:
                continue
            self.files.append(f)
            _DocRow(self.listbox, f.name, f"{size / 1024:.1f} KB",
                    lambda p=f: self._open_path(p)).pack(fill="x", pady=(0, 1))
        self.count_lbl.configure(text=f"共 {len(self.files)} 个文件")

    def _open_path(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def _open_dir(self, path: Path) -> None:
        if not path.is_dir():
            return
        try:
            os.startfile(str(path))  # noqa: S606
        except OSError as exc:
            messagebox.showerror(APP_NAME, str(exc))


# ============================ 关于 ============================

class AboutPage(tk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, bg=T.BG)
        self.app = app

        page_header(self, "关于")

        sc = ScrollFrame(self)
        sc.pack(fill="both", expand=True)
        box = sc.body

        # 品牌卡
        brand = Card(box, pad=24)
        brand.pack(fill="x", pady=(0, 12))
        row = tk.Frame(brand.body, bg=T.CARD)
        row.pack(fill="x")

        self._big = None
        if P.icon_big.is_file():
            try:
                img = tk.PhotoImage(file=str(P.icon_big))
                self._big = img.subsample(max(1, img.width() // 64))
                tk.Label(row, image=self._big, bg=T.CARD, bd=0
                         ).pack(side="left", padx=(0, 18))
            except tk.TclError:
                self._big = None

        info = tk.Frame(row, bg=T.CARD)
        info.pack(side="left", fill="x", expand=True)
        tk.Label(info, text=APP_NAME, bg=T.CARD, fg=T.TEXT,
                 font=ui(22, "bold"), anchor="w").pack(fill="x")
        tk.Label(info, text=f"版本 {P.version} · {VERSION_CODENAME}"
                          + (f"（构建 {BUILD}）" if BUILD else "")
                          + " · 本地代理隧道客户端",
                 bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w"
                 ).pack(fill="x", pady=(4, 0))
        # 这段是"这是什么软件"的唯一正解，必须一行读完。写死 wraplength 会
        # 出现"窗口明明够宽却断成两行"，所以宽度交给容器实时给。
        intro = tk.Label(info, text="在本机开一个 HTTP 代理，把流量加密后送到你自己的 "
                                    "Cloudflare Worker，出口是 Worker 或落点的地址。",
                         bg=T.CARD, fg=T.TEXT_2, font=ui(9), anchor="w",
                         justify="left")
        intro.pack(fill="x", pady=(8, 0))
        autowrap(intro, info)

        # 运行信息：做成左侧标签、右侧值的清单，像「关于本机」——
        # 安装目录太长，两列卡片里必然折行，独占一行才对得齐。
        c2 = Card(box, "运行信息")
        c2.pack(fill="x", pady=(0, 12))
        grid = tk.Frame(c2.body, bg=T.CARD)
        grid.pack(fill="x")

        self.v_ver = tk.StringVar(value=P.version)
        self.v_portable = tk.StringVar(
            value="是（内置 Python 运行时）" if P.portable else "否")
        self.v_runtime = tk.StringVar(value="—")
        self.v_root = tk.StringVar(value=str(P.root))

        rows = [("版本", self.v_ver), ("便携模式", self.v_portable),
                ("运行时", self.v_runtime), ("安装目录", self.v_root)]
        for i, (key, var) in enumerate(rows):
            tk.Label(grid, text=key, bg=T.CARD, fg=T.TEXT_3, font=ui(9),
                     width=9, anchor="w").grid(row=i, column=0, sticky="w", pady=7)
            # 统一 9pt 正文字体：此前「安装目录」用 mono(9)、其余用 ui(10)，
            # 同一清单里字号与字形不一致，观感凌乱
            tk.Label(grid, textvariable=var, bg=T.CARD, fg=T.TEXT,
                     font=ui(9), anchor="w", justify="left",
                     wraplength=U.sp(680)).grid(
                row=i, column=1, sticky="w", padx=(18, 0), pady=7)

        # 工作原理
        c3 = Card(box, "它是怎么工作的",
                  "请求经本地代理加密送到你自己的 Worker，再由出口节点访问目标。")
        c3.pack(fill="x", pady=(0, 12))

        # 目录说明
        c4 = Card(box, "目录说明")
        c4.pack(fill="x", pady=(0, 12))
        dirs = [
            ("runtime\\", "内置 Python 运行时"),
            ("dist\\client\\", "隧道客户端与图形界面"),
            ("dist\\自建落点\\", "Worker 与落点部署源码"),
            ("路由表\\", "白名单与学习表，可直接编辑"),
            ("docs\\", "使用文档"),
            (".run\\", "运行日志与状态"),
            # 令牌不在程序目录里 —— 早期漏了这条，用户会以为"令牌跟着软件走"。
            ("%LOCALAPPDATA%\\EdgeCat\\", "运行配置 config.json（含隧道令牌）"),
        ]
        grid2 = tk.Frame(c4.body, bg=T.CARD)
        grid2.pack(fill="x")
        for i, (name, desc) in enumerate(dirs):
            tk.Label(grid2, text=name, bg=T.CARD, fg=T.TEXT, font=mono(9),
                     anchor="w").grid(row=i, column=0, sticky="w", pady=3)
            tk.Label(grid2, text=desc, bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                     anchor="w").grid(row=i, column=1, sticky="w",
                                      padx=(20, 0), pady=3)
        hint(c4.body, "令牌放在程序目录之外，复制或重装都不会带走它。",
             color=T.TEXT_3)

        # ---- 升级说明（相对上一正式发布版 v1.0.2；本版仍为 v1.0.3）----
        up = Card(box, "升级说明", "相对 v1.0.2 版本的主要改动。")
        up.pack(fill="x", pady=(0, 12))
        upgrades = [
            ("界面", [
                "总览改为仪表盘：状态猫动画（行走 / 端坐 / 蜷睡）、实时流量四块指标卡、"
                "快捷访问图标与实时信息七列；窗口缩放与最大化还原改为平滑过渡。",
                "总览状态胶囊收小到 8pt；快捷访问悬停标签加粗；切页只让当前页参与布局，"
                "缩放 / 最大化 / 还原与再次切页明显更快。",
            ]),
            ("桌面应用接入", [
                "环境变量的写入与清理不再重启资源管理器。",
                "单应用启动脚本会出现在总览「快捷访问」，自动使用原程序图标，可右键更换。",
            ]),
            ("其它", [
                "安装向导第 5 步支持 Render / Cloady / ClawCloud / Oracle ARM / VPS"
                "五种自建落点的部署指引，并写明 Render 与 GitHub 令牌的权限建议。",
                "文档重新编排为 01～11 号；软件版本为 v1.0.3，按 GitHub 发布节点升版。",
            ]),
        ]
        for gi, (head, items) in enumerate(upgrades):
            tk.Label(up.body, text=head, bg=T.CARD, fg=T.TEXT,
                     font=ui(10, "bold"), anchor="w", justify="left").pack(
                fill="x", pady=((0 if gi == 0 else 8), 3))
            for text in items:
                lb = tk.Label(up.body, text="· " + text, bg=T.CARD, fg=T.TEXT_2,
                              font=ui(9), anchor="w", justify="left")
                lb.pack(fill="x", pady=(0, 3))
                autowrap(lb, up.body, pad=10, min_w=240)

        # ---- 鸣谢 ----
        c5 = Card(box, "鸣谢",
                  "这条链路跑在下面这些服务和项目上，它们都不收费。")
        c5.pack(fill="x", pady=(0, 12))
        thanks = [
            ("公用反代节点的提供者与维护者",
             "自费提供机器和带宽，让公用中转能通。"),
            ("Cloudflare Workers 与 Render",
             "本软件的入口和落点都跑在它们的免费额度上。"),
            ("edgetunnel 等开源项目的作者",
             "Worker 反代和并发拨号的思路来自这些公开实现。"),
            ("把踩过的坑写进 issue、文档和论坛的人",
             "每条经验都替后来的人省了一次排查。"),
        ]
        for head, body in thanks:
            tk.Label(c5.body, text="· " + head, bg=T.CARD, fg=T.TEXT,
                     font=ui(10, "bold"), anchor="w", justify="left").pack(
                fill="x", pady=(4, 2))
            lb = tk.Label(c5.body, text=body, bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                          anchor="w", justify="left")
            lb.pack(fill="x", pady=(0, 6))
            autowrap(lb, c5.body, pad=10, min_w=240)

    def on_show(self) -> None:
        # 展示解释器版本而不是完整路径：路径太长会折行，用户也不靠它判断什么
        if P.portable:
            self.v_runtime.set(f"内置 Python {sys.version_info[0]}.{sys.version_info[1]}")
        else:
            self.v_runtime.set(f"系统 Python {sys.version_info[0]}.{sys.version_info[1]}")


# ============================ 入口 ============================

# 单实例句柄：拿到后一直持有到进程退出，进程一死句柄自动关、锁自动放。
# 全局变量不是为了用它，是为了让句柄别被 GC 回收 —— 回收了锁就没了。
_INSTANCE_GUARD: object | None = None


def _take_instance_lock() -> bool:
    """抢「只允许一个 EdgeCat」的锁；True=抢到，False=已经有一个在跑。

    为什么非要做：两个界面各自会去拉一个后台守护进程，两套隧道争同一个
    本地端口、两套系统代理互相覆盖，最后谁都连不上，用户看到的却是
    "两个窗口都显示正常"。便携版本来就会被复制成好几份，靠进程名判断
    不可靠（副本改名就漏），所以用 OS 级命名锁。

    Windows 用命名 Mutex（Local\\ = 当前登录会话，不跨用户，也不需要
    管理员权限）；其它平台退回 flock 锁文件。任何一步失败都**放行** ——
    锁坏了不该让软件打不开。
    """
    global _INSTANCE_GUARD
    name = "Local\\EdgeCat.Client.SingleInstance"
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.CreateMutexW.restype = ctypes.c_void_p
            h = k32.CreateMutexW(None, False, name)
            if not h:
                return True
            # ERROR_ALREADY_EXISTS = 183：锁已存在，说明前一个实例还活着
            if k32.GetLastError() == 183:
                k32.CloseHandle(ctypes.c_void_p(h))
                return False
            _INSTANCE_GUARD = h
            return True
        except Exception:  # noqa: BLE001
            return True
    try:
        import fcntl
        fp = open(user_dir() / "instance.lock", "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fp.close()
            return False
        _INSTANCE_GUARD = fp
        return True
    except Exception:  # noqa: BLE001
        return True


def _focus_running() -> bool:
    """把已经开着的窗口还原并置前。找不到窗口就返回 False。

    用户第二次双击的意图几乎总是"我要看到那个窗口"，不是"我要第二个"。
    直接弹错误框等于把该做的事推给用户；能拉起来就拉起来，一声不响。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        hit: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lp):  # noqa: ANN001
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            # 主窗口标题形如「EdgeCat 1.0.0（便携版）」；编辑器窗口是
            # 「编辑 x — EdgeCat」，不会命中前缀，必须排除，否则会拉起一个
            # 正在编辑的副窗而不是主窗。
            if buf.value.startswith(APP_NAME):
                hit.append(int(hwnd))
                return False
            return True

        user32.EnumWindows(_cb, 0)
        if not hit:
            return False
        # 显式声明原型：HWND 是 64 位指针，不声明时 ctypes 按 32 位 int 截断，
        # 句柄高位一旦非零就会把还原/置前打到一个不存在的窗口上（静默失败）。
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        hwnd = ctypes.c_void_p(hit[0])
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)          # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    # 打包成窗口程序后 sys.stdout 可能是 None，任何 print 都会抛异常
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

    # 尽早挂上：Tk 的 C 层崩溃没有任何 Python 异常可以捕获，只能靠它留现场
    _install_crash_handler()

    # 单实例：两个界面会各自拉一个守护进程，两套隧道争同一个本地端口、
    # 两套系统代理互相覆盖 —— 界面都显示"运行中"，网络却谁都不通。
    # --netfix 是用户的自救入口，不能因为界面开着就用不了；--selftest 是
    # 构建后跑一遍就退的自检，也不该被锁拒绝。
    if "--netfix" not in sys.argv and "--selftest" not in sys.argv:
        if not _take_instance_lock():
            if not _focus_running():
                root = tk.Tk()
                root.withdraw()
                messagebox.showinfo(
                    APP_NAME,
                    "EdgeCat 已经在运行了。\n\n"
                    "一次只能开一个窗口：多开会让两套隧道抢同一个本地端口、"
                    "互相覆盖系统代理，最后谁都连不上。\n\n"
                    "请到任务栏点开已经在运行的那个窗口。")
                root.destroy()
            return 0

    problems: list[str] = []
    if not P.client.is_dir():
        problems.append(f"缺少目录：{P.client}")
    if getattr(sys, "frozen", False) and not P.portable:
        problems.append("缺少 runtime 文件夹（必须与 EdgeCat.exe 放在同一目录）")
    if not Path(P.python).is_file():
        problems.append(f"Python 运行时不存在：{P.python}")
    if problems:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            APP_NAME, "安装包不完整：\n\n" + "\n".join(problems)
            + "\n\n请重新解压完整的 ZIP（不要只复制 exe）。")
        root.destroy()
        return 1

    # 命令行自救入口：不打开界面也能把系统网络还原干净。
    # 用户遇到"关掉之后浏览器打不开"时，最短路径是 `EdgeCat.exe --netfix`。
    if "--netfix" in sys.argv:
        try:
            r = subprocess.run(
                [P.python, "-u", str(P.control), "netfix"], cwd=str(P.root),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90, creationflags=_NO_WINDOW)
            out = (r.stdout or "").strip() or "（无输出）"
            rc = r.returncode
        except Exception as exc:  # noqa: BLE001
            out, rc = f"执行失败：{exc}", 1
        root = tk.Tk()
        root.withdraw()
        box = messagebox.showinfo if rc == 0 else messagebox.showwarning
        box(APP_NAME, out[-1500:])
        root.destroy()
        return rc

    app = App()

    if "--selftest" in sys.argv:
        def _selftest() -> None:
            try:
                app._ensure_all_pages()   # 懒构建下自检也要一次拿到全部页面
                P.run.mkdir(parents=True, exist_ok=True)
                (P.run / "gui_selftest.txt").write_text(
                    f"OK pages={','.join(sorted(app.pages))}\n"
                    f"root={P.root}\npython={P.python}\n"
                    f"portable={P.portable}\nversion={P.version}\n"
                    # 这三行是给"界面尺寸不对"这种问题留的现场：DPI 感知没生效时
                    # fpixels 会是 96，S 会退回 1.0，窗口也就跟着缩回 1180×780。
                    f"fpixels={app.winfo_fpixels('1i'):.1f} S={U.S:.3f}\n"
                    f"window={app.winfo_width()}x{app.winfo_height()}\n"
                    f"screen={app.winfo_screenwidth()}x{app.winfo_screenheight()}\n",
                    encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                try:
                    (P.root / "gui_selftest_err.txt").write_text(str(exc), encoding="utf-8")
                except OSError:
                    pass
            finally:
                app.destroy()

        app.after(1800, _selftest)
        app.mainloop()
        return 0

    if "--page" in sys.argv:
        i = sys.argv.index("--page")
        if i + 1 < len(sys.argv):
            app.after(300, lambda: app.show(sys.argv[i + 1]))

    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
