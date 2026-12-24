#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""开发工具：渲染图形界面并截图（不进入发布包）。

用法：
    python tools/gui_shot.py <页面> <输出png> [要触发的动作方法名]

页面：dash / wizard / settings / diag / docs / about
动作：例如 wizard 页的 _check_env，用于验证按钮点击后的真实交互。

之所以把截图逻辑放在 tools 而不是 ecat_gui.py：产品代码里不该出现
只服务于开发者的 ctypes 抓图与 PIL 依赖。
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLIENT = HERE.parent / "EdgeCat-v1.0.3" / "dist" / "client"
sys.path.insert(0, str(CLIENT))

import ecat_gui  # noqa: E402


def grab_window(tk_window_id: int, path: str) -> tuple[int, int]:
    """向窗口直接要一张位图。

    不用 ImageGrab：抓屏取的是屏幕区域，受遮挡与 DPI 缩放影响，
    在 150% 缩放的高分屏上会截偏。PrintWindow 与位置、遮挡都无关。
    """
    from PIL import Image

    _gdi_protos()
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    hwnd = user32.GetAncestor(tk_window_id, 2)  # GA_ROOT
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise ValueError(f"窗口尺寸无效：{w}x{h}")

    hdc = user32.GetWindowDC(hwnd)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mem, bmp)
    try:
        user32.PrintWindow(hwnd, mem, 2)  # PW_RENDERFULLCONTENT

        class BMIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        bi = BMIH()
        bi.biSize = ctypes.sizeof(BMIH)
        bi.biWidth = w
        bi.biHeight = -h          # 负值表示自上而下，否则图像会上下颠倒
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
        Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).save(path)
        return w, h
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)


def _gdi_protos() -> None:
    """显式声明 64 位句柄/指针参数类型。

    不声明时 ctypes 默认按 c_int 传参：64 位进程的 GDI 句柄值可能超过 2^31，
    CreateCompatibleDC / SelectObject 会抛 OverflowError("int too long to convert")，
    表现为截图偶发失败（句柄小的时候又能跑）。
    """
    u, g = ctypes.windll.user32, ctypes.windll.gdi32
    u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetAncestor.restype = wintypes.HWND
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.GetWindowRect.restype = wintypes.BOOL
    u.GetWindowDC.argtypes = [wintypes.HWND]
    u.GetWindowDC.restype = ctypes.c_void_p
    u.ReleaseDC.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u.ReleaseDC.restype = ctypes.c_int
    u.PrintWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.UINT]
    u.PrintWindow.restype = wintypes.BOOL
    g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    g.CreateCompatibleDC.restype = ctypes.c_void_p
    g.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    g.CreateCompatibleBitmap.restype = ctypes.c_void_p
    g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    g.SelectObject.restype = ctypes.c_void_p
    g.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
                            wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                            wintypes.UINT]
    g.GetDIBits.restype = ctypes.c_int
    g.DeleteObject.argtypes = [ctypes.c_void_p]
    g.DeleteObject.restype = wintypes.BOOL
    g.DeleteDC.argtypes = [ctypes.c_void_p]
    g.DeleteDC.restype = wintypes.BOOL


def main() -> int:
    page = sys.argv[1] if len(sys.argv) > 1 else "dash"
    out = sys.argv[2] if len(sys.argv) > 2 else str(HERE / "shot.png")
    action = sys.argv[3] if len(sys.argv) > 3 else ""

    app = ecat_gui.App()
    app.after(400, lambda: app.show(page))

    if action:
        def fire() -> None:
            # goto:N —— 跳到安装向导第 N 步（从 1 开始），用于核对每步文案排版
            if action.startswith("goto:"):
                idx = int(action.split(":", 1)[1]) - 1
                app.pages[page]._goto(idx)
                return
            # scroll:1.0 —— 把页面滚到底再截，用于验证长页面下半部分的排版
            if action.startswith("scroll:"):
                frac = float(action.split(":", 1)[1])
                for w in app.pages[page].winfo_children():
                    cv = getattr(w, "canvas", None)
                    if cv is not None and hasattr(cv, "yview_moveto"):
                        cv.yview_moveto(frac)
                        return
                print("该页面没有滚动容器:", page)
                return
            fn = getattr(app.pages[page], action, None)
            if fn is None:
                print("没有这个方法:", action)
                return
            fn()
        app.after(900, fire)

    def capture() -> None:
        try:
            app.lift()
            app.attributes("-topmost", True)
            app.focus_force()
            app.update()
            time.sleep(0.4)
            app.update()
            w, h = grab_window(app.winfo_id(), out)
            print("saved", out, w, "x", h)
        except Exception as exc:  # noqa: BLE001
            print("截图失败:", exc)
        app.destroy()

    app.after(4600 if action else 1900, capture)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
