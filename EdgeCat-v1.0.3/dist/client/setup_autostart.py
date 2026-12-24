#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""注册开机自启（当前用户级，无需管理员权限）。

注册项：HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
值名：  EdgeCat-tunnel
值内容："<pythonw.exe>" "<本包绝对路径>\\dist\\client\\launch_silent.py"

为什么用 pythonw 而不是 vbs：
  1. 不经过 wscript，避免部分机器上脚本宿主被策略禁用；
  2. 无控制台窗口，登录时不会闪黑框。

为什么指向 launch_silent.py 而不是 tunnel_client.py：
  launch_silent.py 是守护进程，负责拉起客户端、崩溃重启、等网卡就绪，
  并在端口真正监听后自动打开系统代理（本版新增）。直接启 tunnel_client.py
  就绕过了守护逻辑，代理不会自动开。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "EdgeCat-tunnel"
WATCHDOG_VALUE_NAME = "EdgeCat-watchdog"


def find_pythonw(explicit: str | None = None) -> tuple[str | None, str]:
    """按可靠性排序挑选 pythonw.exe，返回 (路径, 选择理由)。

    顺序刻意如此：
      1. 用户显式指定（最可信）；
      2. 系统级 Python 安装目录（换机后仍存在的稳定路径）；
      3. 当前解释器同目录（可能是 IDE、便携版或托管环境的临时解释器，
         把它写进注册表后，那个目录一旦被清理，自启就静默失效）。
    """
    if explicit:
        p = os.path.abspath(explicit)
        return (p, "命令行指定") if os.path.isfile(p) else (None, "命令行指定的路径不存在")

    for ver in ("313", "312", "311", "310"):
        cand = rf"C:\Program Files\Python{ver}\pythonw.exe"
        if os.path.isfile(cand):
            return cand, f"系统安装目录 Python{ver}"

    cand = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.isfile(cand):
        return cand, "当前解释器同目录（建议确认不是临时/托管环境）"

    w = shutil.which("pythonw")
    return (w, "PATH 中找到") if w else (None, "未找到 pythonw.exe")


def main() -> int:
    ap = argparse.ArgumentParser(description="注册 EdgeCat 开机自启")
    ap.add_argument("--dry-run", action="store_true", help="只打印将要写入的命令，不改注册表")
    ap.add_argument("--python", default=None,
                    help=r'显式指定 pythonw.exe，例如 "C:\Program Files\Python312\pythonw.exe"')
    args = ap.parse_args()

    if os.name != "nt":
        print("仅支持 Windows。")
        return 1

    root = os.path.dirname(os.path.abspath(__file__))
    launcher = os.path.join(root, "dist", "client", "launch_silent.py")
    if not os.path.isfile(launcher):
        print(f"找不到守护脚本：{launcher}")
        print("请确认本脚本位于安装包根目录（与 dist 同级）。")
        return 1

    pythonw, why = find_pythonw(args.python)
    if not pythonw:
        print(f"{why}。请安装 Python 3.12+ 并勾选 Add to PATH，或用 --python 指定。")
        return 1

    command = f'"{pythonw}" "{launcher}"'
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    watchdog = os.path.join(root, "dist", "client", "proxy_watchdog.py")
    wd_command = f'"{pythonw}" "{watchdog}" --loop'
    print(f"解释器：{pythonw}  [{why}]")
    print(f"守护脚本：{launcher}")
    print(f"将写入：{command}")
    print(f"看门狗  ：{wd_command}")

    if any(k in pythonw.lower() for k in ("workbuddy", "\\temp\\", "\\tmp\\", "appdata\\local\\temp")):
        print("\n警告：该解释器看似临时/托管环境，换机或清理后自启会失效。")
        print("      建议改用 --python 指定系统 Python，例如：")
        print(r'      python setup_autostart.py --python "C:\Program Files\Python312\pythonw.exe"')

    if args.dry_run:
        print("\n[dry-run] 未修改注册表。")
        return 0

    import winreg  # 仅 Windows 可用，放在此处避免非 Windows 导入失败

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
        if os.path.isfile(watchdog):
            winreg.SetValueEx(key, WATCHDOG_VALUE_NAME, 0, winreg.REG_SZ, wd_command)

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
        stored, _ = winreg.QueryValueEx(key, VALUE_NAME)
    print(f"\n已注册：{VALUE_NAME} = {stored}")
    if os.path.isfile(watchdog):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            wstored, _ = winreg.QueryValueEx(key, WATCHDOG_VALUE_NAME)
        print(f"已注册：{WATCHDOG_VALUE_NAME} = {wstored}")
    print("\n下次登录 Windows 时会自动：拉起客户端 → 端口监听 → 打开系统代理。")
    print("立即生效可双击 dist\\EdgeCat-启动.bat，或运行 python dist\\client\\launch_silent.py。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
