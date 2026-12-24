#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""移除开机自启项（仅删注册表值，不动任何程序文件）。

注意：移除自启不会停止正在运行的隧道，也不会关闭系统代理。
需要同时停服务请先运行 dist\\EdgeCat-停止.bat，或按其三步手工执行：
  1) 写 .run\\stop.flag    阻止守护进程重启
  2) apply_proxy.py --mode off   关闭系统代理
  3) 结束 tunnel_client.py 与 launch_silent.py 进程
"""
from __future__ import annotations

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "EdgeCat-tunnel"
WATCHDOG_VALUE_NAME = "EdgeCat-watchdog"
TASK_NAME = "EdgeCat-Cleanup"


def main() -> int:
    if os.name != "nt":
        print("仅支持 Windows。")
        return 1

    import subprocess
    import winreg

    for value_name in (VALUE_NAME, WATCHDOG_VALUE_NAME):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                current, _ = winreg.QueryValueEx(key, value_name)
                print(f"当前自启项（{value_name}）：{current}")
                winreg.DeleteValue(key, value_name)
            print(f"已移除自启项：{value_name}")
        except FileNotFoundError:
            print(f"未找到自启项 {value_name}，无需移除。")
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                       capture_output=True, timeout=20)
        print(f"已移除计划任务：{TASK_NAME}")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
