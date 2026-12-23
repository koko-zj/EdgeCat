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

import app_launcher
import ecat_traffic
import env_proxy
import ecat_ui as U
from ecat_cfg import apply_seed, cfg_path, ensure_local, harden, user_dir
from ecat_ui import (T, Button, Card, Field, LogView, NavRail, Pill, ScrollFrame,
                     Segmented, Switch, autowrap, mono, page_header, ui)

APP_NAME = "EdgeCat"
# 构建序号：软件版本号恒 1.0.2（对外口径不变），只有内部迭代用它区分。
# 起因：v4 与 v5 的窗口标题一模一样，两版同时在跑时根本分不出哪个是哪个，
# 用户报"打开 -5 没变化"其实是点到了旧窗口。发布正式版时置空即可。
# v6：用户明确要求界面上一律只展示 v1.0.0，构建号不再出现在标题/侧栏/关于页，
# 所以这里置空 —— 保留变量是为了需要区分内部迭代时还能一行改回来。
BUILD = ""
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
        return json.loads(P.cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_cfg_dict(cfg: dict) -> bool:
    """把整份配置原子写回（先写临时文件再 replace，写完收紧文件权限）。"""
    try:
        P.cfg.parent.mkdir(parents=True, exist_ok=True)
        tmp = P.cfg.with_name(P.cfg.name + ".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, P.cfg)
        harden(P.cfg)
        return True
    except OSError:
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
      3. 还原瞬间覆盖窗随主窗一起被系统显示出来，屏幕上立刻就是快照；0.26s 后
         主窗早已画完，再把覆盖窗翻回全透明。
    抓不到图（非前台、异形最小化方式没触发 0x46）时什么都不盖，行为与以前一致。
    """

    _CLASS = "EdgeCatRestoreCover"
    _HOLD = 0.26                                   # 快照停留时长（秒）
    _WS_EX = 0x08000000 | 0x00000020 | 0x00080000 | 0x00000080
    _WS_POPUP = 0x80000000
    _LWA_ALPHA = 0x00000002
    _SRCCOPY_BLT = 0x00CC0020 | 0x40000000         # SRCCOPY | CAPTUREBLT
    _SWP = 0x0010 | 0x0014                         # NOACTIVATE | NOZORDER

    def __init__(self) -> None:
        self._main = 0
        self._sdc = 0
        self._cur_bmp = 0
        self._cur_size = (0, 0)
        self._orig_proc = 0
        self._hooked = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._keep: list[object] = []               # 回调对象防 GC
        # 主线程 → 贴图线程 的交接：HBITMAP 句柄 + 屏幕矩形；_seq 是代数
        self._handoff: tuple[int, int, int, int, int] | None = None
        self._seq = 0
        self._shown_seq = 0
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
        self._u32, self._g32, self._k32 = u32, g32, k32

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
        # 只在前台抓：后台/被别的窗口挡住时抓下来的是别的程序
        if w < 400 or h < 300 or int(u32.GetForegroundWindow() or 0) != self._main:
            return
        sdc = u32.GetDC(None)
        if not sdc:
            return
        mdc = g32.CreateCompatibleDC(sdc)
        hbmp = g32.CreateCompatibleBitmap(sdc, w, h)
        ok = False
        if mdc and hbmp:
            old = g32.SelectObject(mdc, hbmp)
            ok = bool(g32.BitBlt(mdc, 0, 0, w, h, sdc, x, y, self._SRCCOPY_BLT))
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
                    u32.SetWindowPos(ch, None, x, y, w, h, self._SWP)
                    u32.InvalidateRect(ch, None, True)
                    u32.UpdateWindow(ch)
                    u32.SetLayeredWindowAttributes(ch, 0, 255, self._LWA_ALPHA)
                    armed = True
                if showing and now >= until:
                    u32.SetLayeredWindowAttributes(ch, 0, 0, self._LWA_ALPHA)
                    showing = False
                    armed = False
                # 2) 还原瞬间：owned 窗随主窗一齐显现；若还没预装就当场翻不透明
                if (not iconic and prev_iconic and self._seq
                        and self._seq != self._shown_seq):
                    if not armed:
                        u32.SetLayeredWindowAttributes(ch, 0, 255, self._LWA_ALPHA)
                    showing = True
                    until = now + self._HOLD
                    self._shown_seq = self._seq
                    armed = False
                if iconic and showing:
                    u32.SetLayeredWindowAttributes(ch, 0, 0, self._LWA_ALPHA)
                    showing = False
                    armed = False
                prev_iconic = iconic
                time.sleep(0.001)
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
        self.title(f"{APP_NAME} {P.version}" + ("（便携版）" if P.portable else "") + tail)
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

        self._apply_icon()
        U.style_ttk(self)
        self._center()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.show("dash")               # 先把首屏的内容摆好，再显示窗口
        self.after_idle(self._reveal)   # 一帧成画，随后淡入，杜绝黑屏闪
        # 预构建必须让位于「首屏真正画完」：每搭一页会连带触发 Tk 的排版/重绘，
        # 实测六页合计要烧掉 ~1.5s CPU。之前 after(1) 紧贴着首屏起步，会在
        # 总览还没画出来时就抢占主线程——窗口虽已出现，卡片却是一片空白、
        # 状态停在「读取状态…」一两秒，用户看到的就是「打开后加载了一会儿」。
        # 现在等首屏连同状态回填、淡入全部落定（约 0.8s）再开工，之后每页
        # 之间留 130ms 空档给事件循环；首屏即开即完整，六页约 2.2s 内就绪。
        self.after(800, self._prebuild_next)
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
            try:
                self.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            self.deiconify()
            self.lift()
            # 透明状态下把首帧真正画完（控件多，首绘约 200ms）
            self.update()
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
        except Exception:  # noqa: BLE001
            self._cover = None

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
            self.set_status("正在退出并恢复网络…", T.TEXT_3)
            self.configure(cursor="watch")
            self.update_idletasks()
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
            sub=f"v{P.version} · {'便携版' if P.portable else '标准版'}"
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
        self._mount("dash", DashboardPage)

        # 所有页面常驻在同一个网格单元里，切换时只调前后层级（见 show）。
        # 以前是 pack 当前页 / pack_forget 其余页，每次换页都在 map/unmap 整个
        # 页面子树；Tk 8.6.15 在 Windows 上会因此把某个画布的「显示」idle 回调
        # 派发到一个已经没了的 drawable 上，进而崩在
        # tk86t!TkWinGetDrawableDC+0x1A（调用链经过 XCopyArea）。
        # 实测：快切 200–700 次必崩；改成常驻 + tkraise 后 1200 次 0 崩溃。
        self.main.grid_rowconfigure(0, weight=1)
        self.main.grid_columnconfigure(0, weight=1)

        self.nav.set_status("读取状态…", T.TEXT_3)

    def _mount(self, key: str, cls: type) -> tk.Frame:
        page = cls(self.main, self)
        self.pages[key] = page
        page.grid(row=0, column=0, sticky="nsew", padx=30, pady=(30, 24))
        return page

    def _prebuild_next(self) -> None:
        """逐页搭好其余六页，每页之后让出一段空档，不挡首屏、不让界面卡住。

        一页挂载会连带触发 Tk 的排版/重绘（实测每页约 200–300ms CPU），
        所以首屏彻底画完前不动手，两页之间也留 130ms 给事件循环处理点击、
        悬停、重绘。不再用 after(1) 紧贴着下一帧：那样六页会连着把主线程
        占满，总览连"正在读取…"都来不及换掉。全部就绪约 2.2s，首屏窗口
        本身在启动后 ~0.6s 就已完整可用。
        """
        if self._closing or not self._page_factories:
            return
        key = next(iter(self._page_factories))
        self._mount(key, self._page_factories.pop(key))
        # 新页 grid 进同一个 cell 会盖在当前页上面；每搭好一页就把活动页提回
        # 顶层，否则预构建跑完用户看到的是最后搭的「关于」页而不是总览。
        cur = self.pages.get(self.current)
        if cur is not None:
            cur.tkraise()
        self.after(130, self._prebuild_next)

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
        self.current = key
        page = self.pages.get(key)
        if page is None:
            factory = self._page_factories.pop(key, None)
            if factory is None:
                return
            page = self._mount(key, factory)
        # 只调层级，不 unmap/remap：换页因此从 150–290ms 的一次整页重排降到
        # 几毫秒，同时避开了 Tk 在 unmapped 窗口上绘制导致的崩溃（见 _build）。
        page.tkraise()
        # 切页时滑块瞬时到位：220ms 的滑动动画会和页面的 expose 重绘挤在同一
        # 帧里，两者叠加正是"顿一顿"的观感。导航位置照常更新，只是不补间。
        self.nav.select(key, animate_=False)
        if hasattr(page, "on_show"):
            page.on_show()
        # 关键：切换时在 show() 返回前把这一帧真正画完（含 expose 重绘），
        # 否则 Tk 先擦掉旧页、等下一轮事件循环才画新页 —— 中间那帧就是
        # 「黑/空一闪」。update() 会处理重绘事件，update_idletasks() 不会。
        # 首屏（窗口还没 map）跳过，省下约 200ms 的启动时间。
        if was_mapped:
            self.update()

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
    """总览「实时信息」表格：表头钉住 + 六列网格（v10 重做）。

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
    # 权重 46:26:22 是按「实际内容长度」定的：域名最长（要 30～40 字符）、
    # 节点是 IP 或主机名（20～30 字符）、备注是一句短原因（「首字节超时 5.2s」）。
    COLS = (("",     18,  0, "center", "mono"),
            ("站点",  0, 46, "w",      "mono"),
            ("出口", 76,  0, "w",      "ui"),
            ("节点",  0, 26, "w",      "mono"),
            ("耗时", 46,  0, "e",      "mono"),
            ("备注",  0, 22, "w",      "ui"))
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
        self._last: dict[int, tuple] = {}
        self._rows: list[list[tk.Label]] = []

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
        if abs(event.width - self._width) < 2:
            return
        self._width = event.width
        self._apply_layout()
        self._paint_all(force=True)

    def _apply_layout(self) -> None:
        if self._width <= 40:
            return
        # 表头宽度显式对齐到视口宽（不含滚动条），否则滚动条一出现就错列
        self.head.configure(width=self._width)
        widths = self._layout(self._width)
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
        """rows 每项：(状态色, 站点, 出口, 节点, 耗时, 备注, 正文色)。"""
        self._last_rows = rows
        need = len(rows)
        for i in range(len(self._rows)):
            for lb in self._rows[i]:
                if i >= need:
                    lb.place_forget()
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
        mark_c, host, leg, node, cost, note, fg = item
        widths = self._layout(self._width)
        y = U.sp(i * self.ROW_H)
        values = (("●", mark_c), (host, fg), (leg, fg),
                  (node, T.TEXT_3), (cost, fg), (note, T.TEXT_3))
        labels = self._row_labels(i)
        for c, (text, color) in enumerate(values):
            lb = labels[c]
            px = widths[c] - U.sp(6)      # 留 6px，避免贴到下一列
            fixed = self._fit(text, self.COLS[c][4], px)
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


# ============================ 总览 ============================

class DashboardPage(tk.Frame):
    METRICS = [("rate", "速率"), ("lat", "延迟"), ("conn", "连接")]
    WINDOWS = [("60", "1 分钟"), ("300", "5 分钟"), ("600", "10 分钟")]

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
                    "一只在边缘节点间游荡的喵 · 从你家门口出发，借最近的一处边缘"
                    "落脚，替你走完剩下的远路。")

        # 曲线 + 日志加起来比一屏高，用滚动容器兜住 1020×700 的小窗口；
        # 内容装得下时不显示滚动条（ScrollFrame 自己判断）。
        self.scroll = ScrollFrame(self)
        self.scroll.pack(fill="both", expand=True)
        page = self.scroll.body

        # ---- 状态卡 ----
        # v11 排版规范：整张卡只用三档字 —— 大标题 20、说明/标签/状态词 9、
        # 事实值 10（等宽）。三列事实结构完全同构：
        #   灰标签（9） + 彩色圆点（9）+ 加粗状态词（9）
        #   正文值（mono 10）
        # 圆点用 Apple 系统绿/橙/灰，字号与标签同大，扫一眼就能看见状态；
        # 三列值同字体同字号、左边缘各自对齐，窄窗口只让上游地址按分隔符折行。
        # 脚注同用 9pt：左动态状态（访问控制 / 进程），右静态版本。
        card = Card(page, pad=18)
        card.pack(fill="x", pady=(0, 12))
        body = card.body

        top = tk.Frame(body, bg=T.CARD)
        top.pack(fill="x")

        left = tk.Frame(top, bg=T.CARD)
        left.pack(side="left", anchor="n", fill="x", expand=True)
        hrow = tk.Frame(left, bg=T.CARD)
        hrow.pack(anchor="w")
        self.headline = tk.Label(hrow, text="正在读取…", bg=T.CARD, fg=T.TEXT,
                                 font=ui(20, "bold"), anchor="w")
        self.headline.pack(side="left")
        self.pill = Pill(hrow, "读取中", T.TEXT_3, T.FILL, bg=T.CARD)
        self.pill.pack(side="left", padx=(12, 0), pady=(5, 0))
        self.subline = tk.Label(left, text="", bg=T.CARD, fg=T.TEXT_2,
                                font=ui(9), anchor="w", justify="left")
        self.subline.pack(anchor="w", pady=(4, 0))
        autowrap(self.subline, left, pad=4, min_w=240)

        right = tk.Frame(top, bg=T.CARD)
        right.pack(side="right", anchor="n")
        self.btn_start = Button(right, "启动", self.do_start, kind="primary",
                                height=36, width=96)
        self.btn_start.pack(side="left")
        self.btn_stop = Button(right, "停止", self.do_stop, kind="secondary",
                               height=36, width=92)
        self.btn_stop.pack(side="left", padx=(8, 0))
        self.btn_restart = Button(right, "重启", self.do_restart,
                                  kind="secondary", height=36, width=92)
        self.btn_restart.pack(side="left", padx=(8, 0))

        tk.Frame(body, bg=T.LINE_SOFT, height=1).pack(fill="x", pady=14)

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
        self._up_raw = "—"

        # 三列按内容长度分：端口、代理是短值，上游地址最长拿剩下的一半。
        # 列宽在 _layout_stats 里按像素算死，文字变长变短时列不跳。
        grid = tk.Frame(body, bg=T.CARD)
        grid.pack(fill="x")
        self._stat_grid = grid
        grid.bind("<Configure>", self._layout_stats)

        self._state_dots: list[tk.Label] = []
        self._state_words: list[tk.Label] = []
        words = (self.s_port, self.s_proxy, self.s_up)
        for col, title in enumerate(("监听端口", "系统代理", "上游 Worker")):
            cell = tk.Frame(grid, bg=T.CARD)
            cell.grid(row=0, column=col, sticky="new",
                      padx=(0, 24) if col < 2 else 0)
            head = tk.Frame(cell, bg=T.CARD)
            head.pack(anchor="w")
            tk.Label(head, text=title, bg=T.CARD, fg=T.TEXT_3,
                     font=ui(9), anchor="w").pack(side="left")
            dot = tk.Label(head, text="●", bg=T.CARD, fg=T.CARD, font=ui(9))
            dot.pack(side="left", padx=(8, 4))
            word = tk.Label(head, textvariable=words[col], bg=T.CARD,
                            fg=T.TEXT_3, font=ui(9), anchor="w")
            word.pack(side="left")
            self._state_dots.append(dot)
            self._state_words.append(word)
            if col == 0:
                self.port_val = tk.Label(cell, textvariable=self.v_port,
                                         bg=T.CARD, fg=T.TEXT, font=mono(9),
                                         anchor="w", justify="left")
                self.port_val.pack(anchor="w", fill="x", pady=(6, 0))
            elif col == 1:
                self.proxy_val = tk.Label(cell, textvariable=self.v_proxy,
                                          bg=T.CARD, fg=T.TEXT, font=mono(9),
                                          anchor="w", justify="left")
                self.proxy_val.pack(anchor="w", fill="x", pady=(6, 0))
            else:
                # 地址用等宽字，单独按像素折行：只在路径分隔符处断，不劈开主机名。
                self.up_val = tk.Label(cell, text="—", bg=T.CARD, fg=T.TEXT,
                                       font=mono(9), anchor="w", justify="left")
                self.up_val.pack(anchor="w", fill="x", pady=(6, 0))
                self._up_cell = cell
                cell.bind("<Configure>", self._fit_upstream, add="+")

        # 分隔线 + 脚注直接排进同一个三列 grid：访问控制（跨前两列）与「进程」
        # （落第三列）分别与上方「监听端口」「上游 Worker」列左边缘竖向对齐——
        # 右端只到第三列内，不会像右对齐那样被卡片边缘裁掉。
        tk.Frame(grid, bg=T.LINE_SOFT, height=1).grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(14, 10))

        acl_row = tk.Frame(grid, bg=T.CARD)
        acl_row.grid(row=2, column=0, columnspan=2, sticky="w")
        tk.Label(acl_row, text="访问控制", bg=T.CARD, fg=T.TEXT_3,
                 font=ui(9), anchor="w").pack(side="left", padx=(0, 12))
        self._acl_flags: dict[str, tuple[tk.Label, tk.Label]] = {}
        for idx, name in enumerate(("严格出口", "进程白名单", "全局环境变量")):
            item = tk.Frame(acl_row, bg=T.CARD)
            item.pack(side="left", padx=(0 if idx == 0 else 12, 0))
            dot = tk.Label(item, text="●", bg=T.CARD, fg=T.TEXT_3,
                           font=ui(8))
            dot.pack(side="left", padx=(0, 3))
            lbl = tk.Label(item, text=name, bg=T.CARD, fg=T.TEXT_3,
                           font=ui(8), anchor="w")
            lbl.pack(side="left")
            self._acl_flags[name] = (dot, lbl)

        self._proc_cell = tk.Frame(grid, bg=T.CARD)
        self._proc_cell.grid(row=2, column=2, sticky="w")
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

        # ---- 实时流量卡（v6：回到第一屏，曲线是这一页最该占地方的东西）----
        tcard = Card(page, pad=12)
        tcard.pack(fill="x", pady=(0, 12))
        tb = tcard.body

        thead = tk.Frame(tb, bg=T.CARD)
        thead.pack(fill="x")
        tcol = tk.Frame(thead, bg=T.CARD)
        tcol.pack(side="left", anchor="w")
        tk.Label(tcol, text="实时流量", bg=T.CARD, fg=T.TEXT,
                 font=ui(11, "bold"), anchor="w").pack(anchor="w")
        self.t_hint = tk.Label(tcol, text="每秒采样，字节数取自本机代理的客户端一侧。",
                               bg=T.CARD, fg=T.TEXT_2, font=ui(8), anchor="w")
        self.t_hint.pack(anchor="w", pady=(4, 0))

        self.seg_window = Segmented(thead, self.WINDOWS, value="60",
                                    command=self._on_window, width=186,
                                    height=28, bg=T.CARD)
        self.seg_window.pack(side="right", anchor="n")
        self.seg_metric = Segmented(thead, self.METRICS, value="rate",
                                    command=self._on_metric, width=150,
                                    height=28, bg=T.CARD)
        self.seg_metric.pack(side="right", anchor="n", padx=(0, 8))

        self.chart = U.Chart(tb, height=120, bg=T.CARD)
        self.chart.pack(fill="x", pady=(12, 0))

        legend = tk.Frame(tb, bg=T.CARD)
        legend.pack(fill="x", pady=(6, 0))
        self._lg: list[tk.Label] = []
        for i, color in enumerate((T.ACCENT, UP_COLOR, T.TEXT_3)):
            lb = tk.Label(legend, text="", bg=T.CARD, fg=color, font=ui(9),
                          anchor="w")
            lb.pack(side="left", padx=(0, 16) if i else 0)
            self._lg.append(lb)

        # 曲线吃掉窗口的富余高度：小窗口保底 100px（其余靠滚动），
        # 大窗口/最大化时它会一直长到把页面填满 —— 仪表盘最该占地方的
        # 就是这张图，而不是把空间留在日志卡下面当白边。
        self._chart_h = 120
        self._chart_guard = False
        # 两个位置都要听：canvas 变（窗口缩放）要重排；body 变（状态卡里
        # 上游 Worker 的地址从一行折成两行、药丸文字变长）也要重排 ——
        # 只绑 canvas 的话，卡片自己长高了 23px，整页就正好溢出，
        # 而滚动条是被 ScrollFrame 自动藏起来的，用户只会看到底部被切掉。
        self.scroll.canvas.bind("<Configure>", self._fit_chart, add="+")
        self.scroll.body.bind("<Configure>", self._fit_chart, add="+")

        # ---- 实时信息（v6：挪到实时流量下面）----
        # 两处改动：① 不再用副标题解释「每条腿是什么」，那几句话只占版面；
        # ② 列表做成固定高度的滚动容器 —— 一页网站几十个域名，行数一多卡片
        # 就往上顶，把曲线挤走；固定高度 + 鼠标悬停可滚，信息还在，版面不动。
        self._INFO_MIN = U.sp(self._INFO_MIN_PX)
        self._INFO_MAX = U.sp(self._INFO_MAX_PX)
        self._CHART_MIN = U.sp(self._CHART_MIN_PX)

        log_card = Card(page, pad=12)
        log_card.pack(fill="x")
        # 标题与统计胶囊同一行：胶囊原来独占一行（26px + 间距），把这块高度
        # 还给表格之后，同样窗口下多出一行半的站点。
        head = tk.Frame(log_card.body, bg=T.CARD)
        head.pack(fill="x")
        tk.Label(head, text="实时信息", bg=T.CARD, fg=T.TEXT, font=ui(11, "bold"),
                 anchor="w").pack(side="left")
        self.leg_pill = Pill(head, "读取中", T.TEXT_3, T.FILL, bg=T.CARD)
        self.leg_pill.pack(side="right")
        tk.Frame(log_card.body, bg=T.CARD, height=U.sp(8)).pack(fill="x")

        # v10：表格（表头 + 六列）。列宽按视口现算，站点名不再被切成半截；
        # 没有数据时退成一句话提示，不摆一个空表头占版面。
        self.info_table = InfoTable(log_card.body, bg=T.CARD)
        self.info_note = tk.Label(log_card.body, text="", bg=T.CARD,
                                  fg=T.TEXT_3, font=ui(9), anchor="w",
                                  justify="left", wraplength=U.sp(760))
        self.info_scroll = self.info_table.scroll
        self._info_h = self._INFO_MAX
        self.info_scroll.canvas.configure(height=self._info_h)
        self._last_status = 0.0
        self._load_status()

    # 纵向空间分配的三条边界（**物理**像素，在 __init__ 里按当前 DPI 算）。
    #
    # 为什么必须放进 __init__：写成类属性时，`U.sp()` 在**导入那一刻**就执行了，
    # 而 init_scale() 要到建界面前才调用 —— 于是 150% 缩放下这三条边界仍是
    # 96dpi 的数值，视口被 DPI 放大、预算没有，实时信息只剩三行。这是 v10
    # 量出来的既有缺陷，顺手一起修了。
    _INFO_MIN_PX = 84
    _INFO_MAX_PX = 210      # 8 行（行高 20 × S）
    _CHART_MIN_PX = 84

    def _fit_chart(self, event) -> None:
        """把窗口富余的纵向空间分给「曲线」与「实时信息列表」。

        曲线不可滚，高度不够就是看不全，所以先保它的下限；信息列表可滚
        （指针停在区域内滚的是它），空间紧时先缩它，封顶 168。
        还有富余则全给曲线 —— 仪表盘上最该占地方的就是这张图，
        而不是把空白留在列表卡下面。

        为什么要在循环里"改一次、量一次"：卡片高度是"内容 + 2×pad"逐项
        round 出来的，ScrollFrame 自己还占几个像素，预算是估的；估出来的
        差额十几像素，正好够让整页冒出滚动条（实测差 11px，够格冒）。
        所以每量到一次新误差就再修一刀，最多三轮，必然收敛。

        另外两处历史坑，改这里前先读一遍：
        ① 余量要减 U.sp(12)（同上，round 与内边距的零头）；
        ② 高度一变，卡片那层 Canvas 的旧底会留在原地（Tk 只重画标记区域，
           而这里靠 pack 重新分配，标记要等下一轮 idle），所以要显式刷一次
           idle，否则首屏能看到"卡片左上角有一块灰"的半帧。
        """
        if self._chart_guard or not self.chart.winfo_exists():
            return
        # 视口高度一律以 scroll canvas 的实际高度为准：这个回调同时挂在
        # canvas 与 body 上，后者的 event.height 是"内层内容高度"，不是视口。
        viewport = self.scroll.canvas.winfo_height()
        if viewport <= 20:
            return
        self._chart_guard = True
        try:
            # 第一步：按预算给两个高度（可能把富余全给曲线，也可能把列表压到下限）
            for _ in range(3):
                chart_now = self.chart.winfo_reqheight()
                info_now = self.info_scroll.canvas.winfo_reqheight()
                # 除曲线与列表之外的所有固定开销（状态卡 + 卡头 + 图例 + 间距）
                fixed = self.scroll.body.winfo_reqheight() - chart_now - info_now
                avail = viewport - fixed - U.sp(12)
                info_want = int(max(self._INFO_MIN,
                                    min(self._INFO_MAX, avail - self._CHART_MIN)))
                chart_want = int(max(self._CHART_MIN, avail - info_want))
                if (abs(chart_want - chart_now) <= 1
                        and abs(info_want - info_now) <= 1):
                    break
                self._chart_h, self._info_h = chart_want, info_want
                self.chart.configure(height=chart_want)
                self.info_scroll.canvas.configure(height=info_want)
                self.scroll.body.update_idletasks()

            # 第二步：按实测收口。卡片高度是逐项 round + ScrollFrame 自己的
            # 内边距，预算永远差几个像素；差的那几个像素就够让整页冒出滚动条。
            # 只往下修（超了就缩列表、缩到底再缩曲线），不会来回振荡。
            for _ in range(2):
                over = self.scroll.body.winfo_reqheight() - viewport
                if over <= 0:
                    break
                info_now = self.info_scroll.canvas.winfo_reqheight()
                cut = min(over, max(0, info_now - self._INFO_MIN))
                if cut > 0:
                    self._info_h = info_now - cut
                    self.info_scroll.canvas.configure(height=self._info_h)
                else:
                    chart_now = self.chart.winfo_reqheight()
                    cut = min(over, max(0, chart_now - self._CHART_MIN))
                    if cut <= 0:
                        break
                    self._chart_h = chart_now - cut
                    self.chart.configure(height=self._chart_h)
                self.scroll.body.update_idletasks()

            if self.chart.winfo_ismapped():
                # 只有在真正显示出来时才强制刷一次 idle：页面被隐藏时刷，
                # 刷的是"未映射窗口上的几何"，属于白冒风险。
                self.scroll.body.update_idletasks()
        except tk.TclError:
            pass
        # 必须用 after(1) 而不是 after_idle：update_idletasks() 会把同一轮 idle 里
        # 已经排好的回调一并跑掉，护栏在**这一轮里**就被清掉，于是 _fit_chart 又
        # 从 configure(height=...) 派发的 <Configure> 里重入进来（实测深度 2）。
        # 定时器属于不同轮次，护栏能一直撑到真正画完。
        self.after(1, self._unfit)

    def _unfit(self) -> None:
        self._chart_guard = False

    def on_show(self) -> None:
        self.refresh()
        self._render_traffic()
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
        if time.time() - getattr(self, "_last_status", 0.0) >= 2.0:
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

        if not live:
            self.chart.draw([], self._window)
            self.chart.set_empty_text("服务未运行，暂无实时数据")
            self._set_legend([("服务未运行", T.TEXT_3)])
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
            return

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
        self.after_idle(self._layout_stats)
        acl = st.get("access_control", "off")
        self._paint_acl_flag("严格出口", bool(st.get("strict_egress")))
        self._paint_acl_flag("进程白名单", acl == "on")
        self._paint_acl_flag("全局环境变量",
                             bool(st.get("env_proxy_on")) and bool(st.get("env_proxy_active")))

        ready = state != "unconfigured"
        self.btn_start.set_enabled(ready and state != "running")
        self.btn_stop.set_enabled(state == "running")
        self.btn_restart.set_enabled(ready)

        label, dot = {"running": ("运行中", T.GREEN),
                      "stopped": ("已停止", T.ORANGE),
                      "unconfigured": ("未安装", T.RED)}.get(state, ("未知", T.TEXT_3))
        self.app.set_status(label, dot, live=(state == "running"))

    # ---------- 状态卡排版辅助 ----------

    def _layout_stats(self, event=None) -> None:
        """三列事实区的列宽：端口 24% / 系统代理按 PAC 地址所需（至少 28%）/ 其余。"""
        try:
            w = int(event.width) if event is not None else self._stat_grid.winfo_width()
        except (tk.TclError, AttributeError):
            return
        if w <= 120:
            return
        gap = U.sp(24)
        usable = max(120, w - 2 * gap)
        c0 = max(int(usable * 0.24), self.port_val.winfo_reqwidth() + 28)
        c1 = max(int(usable * 0.28), self.proxy_val.winfo_reqwidth() + 26)
        c2 = max(80, usable - c0 - c1)
        try:
            self._stat_grid.columnconfigure(0, minsize=c0)
            self._stat_grid.columnconfigure(1, minsize=c1)
            self._stat_grid.columnconfigure(2, minsize=c2)
            # 进程列按固定列宽折行（不读控件实宽，避免互相挤窄的循环）。
            self._proc_lbl.configure(
                wraplength=max(60, c2 - self._proc_title.winfo_reqwidth() - 12))
        except (tk.TclError, AttributeError):
            return
        self.after_idle(self._fit_upstream)

    def _paint_acl_flag(self, name: str, on: bool) -> None:
        """总览访问控制指示灯：开启绿点 + 深色名，关闭灰点 + 灰字。"""
        try:
            dot, lbl = self._acl_flags[name]
            dot.configure(fg=T.TONE_OK if on else T.TEXT_3)
            lbl.configure(fg=T.TEXT if on else T.TEXT_3)
        except (tk.TclError, KeyError):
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
        """把地址按 / . - 分隔符贪心折行；只有单个片段本身超宽时才按字符硬切。"""
        try:
            f = tkfont.Font(font=mono(10))
        except tk.TclError:
            return raw
        if f.measure(raw) <= width:
            return raw
        chunks: list[str] = []
        buf = ""
        for ch in raw:
            buf += ch
            if ch in "/.-":
                chunks.append(buf)
                buf = ""
        if buf:
            chunks.append(buf)
        lines: list[str] = []
        cur = ""
        for ch in chunks:
            if cur and f.measure(cur + ch) > width:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        if cur:
            lines.append(cur)
        out: list[str] = []
        for ln in lines:
            while len(ln) > 1 and f.measure(ln) > width:
                lo, hi = 1, len(ln)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if f.measure(ln[:mid]) <= width:
                        lo = mid
                    else:
                        hi = mid - 1
                out.append(ln[:lo])
                ln = ln[lo:]
            out.append(ln)
        return "\n".join(out)

    def _fit_upstream(self, _e=None) -> None:
        """上游地址按列宽排：一行放得下就完整显示；放不下时在分隔符处折行
        （主机名保持完整），而不是让 Tk 在 workers.dev 中间硬切开。"""
        try:
            w = self._up_cell.winfo_width()
        except (tk.TclError, AttributeError):
            return
        if w <= 8:
            return
        try:
            self.up_val.configure(text=self._wrap_url(self._up_raw, max(40, w)),
                                  wraplength=max(40, w))
        except tk.TclError:
            pass

    # 腿的中文名。用户只需要认这四种："没经过软件"和"经软件的四条出口"。
    LEG_CN = {"direct": "本机直连", "edge": "Worker 直连",
              "landing": "自建落点", "proxy": "公用反代"}

    def _set_info(self, rows: list[tuple]) -> None:
        """填表 / 或者退成一句提示。

        rows 有两种形态：空数据时是 `[(提示语, 颜色)]`（两元组），有数据时是
        表格行（七元组，见 InfoTable.set_rows）。用元组长度区分，比传一个
        "是不是占位"的布尔参数更不容易在调用点写错。
        """
        if rows and len(rows[0]) == 7:
            if self.info_note.winfo_manager() == "pack":
                self.info_note.pack_forget()
            if self.info_table.winfo_manager() != "pack":
                self.info_table.pack(fill="x", pady=(2, 0))
            self.info_table.set_rows(rows)
            return
        # 占位模式：表格整个撤掉 —— 只留一个空表头会让人以为"表还没加载"。
        if self.info_table.winfo_manager() == "pack":
            self.info_table.pack_forget()
        text, color = (rows[0] if rows else ("（暂无连接信息）", T.TEXT_3))
        self.info_note.configure(text=text, fg=color)
        if self.info_note.winfo_manager() != "pack":
            self.info_note.pack(fill="x", pady=(2, 0))

    def _read_log_tail(self, limit: int = 260_000) -> str:
        """（薄封装）尾部读取，见模块级 read_log_tail。"""
        return read_log_tail(limit)

    def _load_status(self) -> None:
        """把客户端打的 `[status] host|kind|ok|ms|note|node` 翻译成人话。

        为什么不直接显示日志：日志里 90% 是路由判据与重试细节，用户看不懂也不需要看。
        他真正想知道的是"我刚才打开的那个站，到底从哪儿出去的、成没成"。
        """
        self._last_status = time.time()
        raw = self._read_log_tail()
        if not raw:
            self._set_info([("（隧道未运行，暂无连接信息）", T.TEXT_3)])
            self.leg_pill.set("未运行", T.TEXT_3)
            return

        # 每行六段：host|kind|ok|ms|note|node。node 是 v8 追加的第六段（实际
        # 落在哪个节点/落点/反代 IP），老客户端只打五段 —— 缺了就当空字符串，
        # 界面上退回原来那种只显示腿名的样子，不会报错也不会错位。
        rows: list[tuple[str, str, bool, int, str, str]] = []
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
            try:
                rows.append((host, kind, ok == "1", int(float(ms)), note, node))
            except ValueError:
                continue

        if not rows:
            self._set_info([("还没有站点连接记录。打开一个网站，这里会实时显示它走的哪条腿。",
                            T.TEXT_3)])
            self.leg_pill.set("等待首个连接", T.TEXT_3)
            return

        # 同一站点只留最近一条：一个页面会对同一个域开几十条连接，
        # 逐条列出来只会把真正想看的其它站点顶掉。
        #
        # v9 关键修正：顺序改成「最近一次连接在最上面」。原来按**首次出现**
        # 排序，于是刚打开的站点永远排在列表最后 —— 视口只有四到九行，
        # 用户看到的是几分钟前的老站点，结论就是"实时信息不反应我刚打开的
        # 软件"。实测一屏网页动辄二三十个域，这个问题几乎每次都会命中。
        latest: dict[str, tuple] = {}
        pos: dict[str, int] = {}
        for idx, r in enumerate(rows):
            latest[r[0]] = r
            pos[r[0]] = idx          # 越大的行号越新
        newest = sorted(pos, key=pos.__getitem__, reverse=True)[:24]

        lines: list[tuple] = []
        for h in newest:
            host, kind, ok, ms, note, node = latest[h]
            leg = self.LEG_CN.get(kind, kind)
            # v10：站点名不再在这里截断 —— 表格按像素预算做带省略号的截断，
            # 窗口宽就能看全。半截域名正是"这软件认错网站了"的一半来源。
            cost = f"{ms / 1000:.1f}s" if ms else "—"
            if not ok:
                # 失败行耗时没意义（多半是一个超时值），把原因放进备注列。
                cost = "—"
            lines.append((T.TONE_OK if ok else T.RED,
                          host,
                          leg,
                          node or "—",
                          cost,
                          note or ("连接失败" if not ok else "—"),
                          T.TEXT_2 if ok else T.RED))
        self._set_info(lines)

        # 一句话概览：最近这些连接里，各条腿各占多少、有没有失败
        cnt: dict[str, int] = {}
        fails = 0
        for _h in newest:
            kind, ok = latest[_h][1], latest[_h][2]
            cnt[kind] = cnt.get(kind, 0) + 1
            if not ok:
                fails += 1
        parts = [f"{self.LEG_CN.get(k, k)} {v}" for k, v in
                 sorted(cnt.items(), key=lambda kv: -kv[1])]
        # v10：失败数常驻（不再"有失败才出现"）。一行标题里固定位置的数字，
        # 扫视时才知道往哪儿看；忽隐忽现反而要重读整句。
        text = ("最近 " + str(len(newest)) + " 个站点 · "
                + " · ".join(parts) + f" · 失败 {fails}")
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
        self.btn_next.set_text("完成" if self.step == len(STEPS) - 1 else "下一步")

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
                "！加密后端不是 native，传输会明显变慢。便携版正常应显示 native；"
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

        self.cf_text = LogView(body, rows=6, bg=T.CARD)
        self.cf_text.pack(fill="x", pady=(14, 0))
        return f

    def _toggle_cf_show(self) -> None:
        on = self.cf_sw.get()
        self.cf_show.set(on)
        self.cf_field.set_show("" if on else "•")

    def _check_cf(self) -> None:
        token = self.cf_var.get().strip()
        if not token:
            messagebox.showinfo(APP_NAME, "请先粘贴 Cloudflare API 令牌。")
            return
        self.cf_text.clear()
        self.cf_text.append("正在校验…（约 1–3 秒）")

        def line(s: str) -> None:
            if s.startswith("@@RESULT@@"):
                try:
                    d = json.loads(s[len("@@RESULT@@"):])
                except json.JSONDecodeError:
                    return
                if d.get("ok"):
                    self.state["cf_token"] = token
                    self.state["account"] = d.get("account", "")
                    self.state["cf_subdomain"] = d.get("subdomain", "")
                    self.cf_text.append(f"校验通过。账号 ID：{d.get('account')}")
                    if d.get("subdomain"):
                        self.cf_text.append(f"已有子域：{d['subdomain']}")
                else:
                    self.state.pop("account", None)
                    self.cf_text.append(f"失败：{d.get('error')}")
            else:
                self.cf_text.append(s)

        self.app.api("cf-check", ["--token", token], on_line=line)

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
        card = Card(f, "Render 落点（可选）",
                    "Worker 自连时出口是 Cloudflare 机房 IP，Google 账号、ChatGPT 登录"
                    "这类按出口 IP 判定的站点会反复验证。默认动作是自建一个落点，"
                    "也可以「用已有落点」；不建就点「跳过」，之后托管在 Cloudflare 上的"
                    "站点改由公用反代出网。两个令牌只在部署时用一次，不写进配置。")
        card.pack(fill="x")
        body = card.body

        # 建议说明：这两串凭证在官网上"藏在第二层菜单里"，不写清楚会卡住一半的人；
        # 但它本质是补充信息，所以用三级灰、不加标题装饰 —— 一眼能跳过，需要时不至于找不到。
        tips = tk.Frame(body, bg=T.CARD)
        tips.pack(fill="x", pady=(12, 0))
        for text in (
                "建议 · Render：Account Settings → API Keys → Create API Key，复制 rnd_ "
                "开头的一串。多数账号直接可用；只有提示 402 时才需要先绑付款方式"
                "（$0 验证，不扣费）。",
                "建议 · GitHub：Settings → Developer settings → Tokens (classic)，勾选 repo "
                "整个大类即可。它只用来建一个仓库存放落点代码，部署完随时可吊销。",
        ):
            lb = tk.Label(tips, text=text, bg=T.CARD, fg=T.TEXT_3, font=ui(9),
                          anchor="w", justify="left")
            lb.pack(fill="x", pady=(0, 4))
            autowrap(lb, tips)

        # 落点不做成"可跳过"：Google 账号族、ChatGPT 登录这些站要按出口 IP 判定，
        # 只用 Worker 自连会被当成机房流量（表现为反复验证、登录失败）。所以这一步
        # 直接给要填的东西，不给一个"跳过"让人误以为可有可无。
        self.state["landing_mode"] = "render"
        self.landing_url_var = tk.StringVar(value=self.state.get("landing_url", ""))
        self.landing_box = tk.Frame(body, bg=T.CARD)
        self.landing_box.pack(fill="x", pady=(6, 0))

        tk.Label(self.landing_box, text="Render API Key", bg=T.CARD, fg=T.TEXT_3,
                 font=ui(9), anchor="w").pack(fill="x", pady=(16, 5))
        r1 = tk.Frame(self.landing_box, bg=T.CARD)
        r1.pack(fill="x")
        self.render_var = tk.StringVar()
        Field(r1, self.render_var, show="•", height=36, width=420,
              font_spec=mono(10), bg=T.CARD).pack(side="left", fill="x", expand=True)
        Button(r1, "获取", lambda: webbrowser.open(RENDER_LINK), kind="secondary",
               height=36, width=72).pack(side="left", padx=(10, 0))

        tk.Label(self.landing_box, text="GitHub Token（用于创建代码仓库）",
                 bg=T.CARD, fg=T.TEXT_3, font=ui(9), anchor="w"
                 ).pack(fill="x", pady=(14, 5))
        r2 = tk.Frame(self.landing_box, bg=T.CARD)
        r2.pack(fill="x")
        self.gh_var = tk.StringVar()
        Field(r2, self.gh_var, show="•", height=36, width=420,
              font_spec=mono(10), bg=T.CARD).pack(side="left", fill="x", expand=True)
        Button(r2, "获取", lambda: webbrowser.open(GITHUB_LINK), kind="secondary",
               height=36, width=72).pack(side="left", padx=(10, 0))

        r3 = form_row(self.landing_box, "服务名")
        r3.pack_configure(pady=(14, 0))
        self.landing_name = tk.StringVar(
            value=self.state.get("landing_name", "edgecat-landing"))
        cell3 = tk.Frame(r3, bg=T.CARD)
        cell3.grid(row=0, column=1, sticky="w")
        Field(cell3, self.landing_name, height=36, width=220, font_spec=mono(10),
              bg=T.CARD).pack(side="left")
        Button(cell3, "开始部署", self._deploy_landing, kind="primary",
               height=36, width=110).pack(side="left", padx=(12, 0))
        # 已有落点走"按钮 + 输入框弹窗"，不占页面纵向空间 —— 第 5 步本来就顶到
        # 窗口下沿了，再塞一行输入框就会把内容挤到看不见的地方。
        Button(cell3, "用已有落点", self._ask_existing_landing, kind="ghost",
               height=36, width=118).pack(side="left", padx=(10, 0))
        # v8：不再并列「公用中转」。「不建落点」这条路上，公用反代就是唯一的
        # 兜底腿 —— 摆两个按钮只会让人先读两段说明才分得清（实测最容易点错的就是
        # 这里）。按钮文字直接把结果写在脸上：跳过 = 用公用反代。
        Button(cell3, "跳过（用公用反代）", self._skip_landing, kind="ghost",
               height=36, width=150).pack(side="left", padx=(10, 0))

        self.landing_text = LogView(self.landing_box, rows=4, bg=T.CARD)
        self.landing_text.pack(fill="x", pady=(14, 0))
        hint(self.landing_box, "部署需要 3–10 分钟（Render 要装依赖并构建），"
                               "中途可以切到别的页面，任务不会中断。"
                               "「跳过」不用注册、不用填任何东西，但 AI 站点只能"
                               "走第三方公用反代，能否打开没有保证；"
                               "要稳定访问 ChatGPT / Claude，请选「自动部署」。"
                               "出口策略（全走落点 / 全走反代 / 自动分配）装完可在"
                               "「设置 → 落点设置」里改，不必重跑向导。")
        return f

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
                "跳过 = 不建 Render 落点。\n\n"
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
        cur = self.state.get("landing_url", "") or "wss://"
        raw = simpledialog.askstring(
            "使用已有落点",
            "粘贴落点地址（形如 wss://xxx.onrender.com/tunnel2）：",
            initialvalue=cur, parent=self)
        if not raw:
            return
        self.landing_url_var.set(_norm_landing(raw))
        self._use_existing_landing()

    def _use_existing_landing(self) -> None:
        raw = self.landing_url_var.get().strip()
        if not raw:
            messagebox.showinfo(APP_NAME,
                                "请填写落点地址，例如 wss://xxx.onrender.com/tunnel2")
            return
        url = _norm_landing(raw)
        self.landing_url_var.set(url)
        self.state["landing_url"] = url
        self.state["landing_mode"] = "existing"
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
                    url = d.get("landing_url", "")
                    self.state["landing_url"] = url
                    self.state["landing_mode"] = "render"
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
                            "③ 下面填已有落点地址，跳过 Render。")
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

        if getattr(self, "_finishing", False):
            return
        self._finishing = True
        self.state["port"] = port
        self.btn_finish.set_enabled(False)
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
        self.btn_finish.set_enabled(True)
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
    def _leg_landings(cfg: dict) -> list[str]:
        """从配置里取出落点列表（健康地址），去重保序。"""
        out: list[str] = []
        raw = cfg.get("landings")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    u = str(item.get("health") or item.get("url") or "")
                else:
                    u = str(item or "")
                u = u.strip()
                if u and u not in out:
                    out.append(u)
        h = str(cfg.get("landing_health") or "").strip()
        if h and h not in out:
            out.append(h)
        return out

    def _load_legs(self, cfg: dict) -> None:
        """按配置回填三段策略与落点列表。界面必须反映**真实行为**：
        引擎在无落点时会把 landing/auto 退化成反代，界面不能还给用户看"走落点"。"""
        landings = self._leg_landings(cfg) if cfg else []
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
        if not landings:
            self.leg_list.insert("end", "（尚未添加落点）")
        else:
            pri = max(0, min(pri, len(landings) - 1))
            for i, u in enumerate(landings):
                mark = "★ 首选 " if (i == pri and len(landings) > 1) else "       "
                self.leg_list.insert("end", f"{i + 1}. {mark} {u}")
        self.leg_list_msg.configure(
            text="" if landings else "没有落点也能用：把策略选成「全走公用 PROXYIP」。",
            fg=T.TEXT_2)

    def _leg_write(self, cfg: dict) -> bool:
        """把落点池规范化后落盘：landings / landing_health（兼容旧字段）/ landing_off。"""
        landings = self._leg_landings(cfg)
        cfg["landings"] = landings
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
        raw = simpledialog.askstring(
            "添加落点",
            "填落点的服务地址（Render 那种 https://xxx.onrender.com）。\n"
            "会自动补上 /health 作为健康检查地址。",
            parent=self)
        if not raw:
            return
        url = raw.strip().rstrip("/")
        if not re.match(r"^https?://", url):
            url = "https://" + url
        if not url.endswith("/health"):
            url += "/health"
        landings = self._leg_landings(cfg)
        if url in landings:
            self.leg_list_msg.configure(text="这个落点已经在列表里了。", fg=T.ORANGE)
            return
        if len(landings) >= 4:
            self.leg_list_msg.configure(text="最多 4 个落点，先删掉一个再添加。", fg=T.ORANGE)
            return
        landings.append(url)
        cfg["landings"] = landings
        if self._leg_write(cfg):
            self._load_legs(cfg)
            self._leg_restart("落点已添加并生效。")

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
        landings = self._leg_landings(cfg) if cfg else []
        if idx is None or idx >= len(landings):
            self.leg_list_msg.configure(text="先在列表里选中要删的落点。", fg=T.ORANGE)
            return
        if not messagebox.askyesno("删除落点", f"确定删除这个落点？\n{landings[idx]}",
                                   parent=self):
            return
        landings.pop(idx)
        cfg["landings"] = landings
        if not landings:
            # 一个落点都不剩就只能走反代，否则 CF 站点直接打不开
            cfg["landing_mode"] = "proxyip"
            cfg["proxy_ip"] = True
            cfg.pop("mux", None)
        try:
            pri = int(cfg.get("landing_primary") or 0)
        except (TypeError, ValueError):
            pri = 0
        cfg["landing_primary"] = max(0, min(pri - 1 if pri > idx else pri,
                                           max(0, len(landings) - 1)))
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

    # ---------- 载入 ----------

    def on_show(self) -> None:
        self._load()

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
        tk.Label(info, text=f"版本 {P.version}"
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
            tk.Label(grid, textvariable=var, bg=T.CARD, fg=T.TEXT,
                     font=mono(9) if key == "安装目录" else ui(10),
                     anchor="w", justify="left", wraplength=U.sp(680)).grid(
                row=i, column=1, sticky="w", padx=(18, 0), pady=7)

        # 工作原理
        c3 = Card(box, "它是怎么工作的",
                  "请求经本地代理加密送到你自己的 Worker，再由出口节点访问目标。")
        c3.pack(fill="x", pady=(0, 12))

        # 目录说明
        c4 = Card(box, "目录说明")
        c4.pack(fill="x", pady=(0, 12))
        dirs = [
            ("runtime\\", "内置 Python 运行时（便携版）"),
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

        # ---- 升级说明（v1.0.2）：只保留当前版本，历史版本见 docs ----
        up = Card(box, "升级说明", "v1.0.2 两项新增：严格出口、桌面应用接入。")
        up.pack(fill="x", pady=(0, 12))
        upgrades = [
            ("严格出口",
             "开启后隧道失败不再回退本机直连，PAC 也不带 DIRECT 回退，避免暴露真实 IP。"),
            ("桌面应用接入",
             "两种方式任选：全局环境变量，或只为单个程序生成启动脚本。"),
        ]
        for head, body in upgrades:
            tk.Label(up.body, text="· " + head, bg=T.CARD, fg=T.TEXT,
                     font=ui(10, "bold"), anchor="w", justify="left").pack(
                fill="x", pady=(4, 2))
            lb = tk.Label(up.body, text=body, bg=T.CARD, fg=T.TEXT_2, font=ui(9),
                          anchor="w", justify="left")
            lb.pack(fill="x", pady=(0, 6))
            autowrap(lb, up.body, pad=10, min_w=240)

        # ---- 鸣谢 ----
        c5 = Card(box, "鸣谢",
                  "这条链路靠下面这些人和服务撑着，他们从中不收费。")
        c5.pack(fill="x", pady=(0, 12))
        thanks = [
            ("公用反代节点的提供者与维护者",
             "自掏机器与带宽，让「公用中转」这条路能通。"),
            ("Cloudflare Workers 与 Render",
             "本软件的入口与落点都跑在它们的免费额度上。"),
            ("edgetunnel 等开源项目的作者",
             "Worker 侧的反代与并发拨号思路来自这些公开实现。"),
            ("把踩过的坑写进 issue、文档和论坛的人",
             "每一条经验都替后面的人省掉一次排查。"),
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
