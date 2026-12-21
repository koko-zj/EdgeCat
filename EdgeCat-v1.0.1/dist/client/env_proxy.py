# -*- coding: utf-8 -*-
"""进程级代理变量 —— 让桌面版应用（ChatGPT / Claude / 各类 SDK）也走本地代理

为什么单靠系统代理不够：
  系统代理写的是 WinINET（HKCU\\...\\Internet Settings），浏览器与部分 .NET 程序读它；
  但 Electron / Node / Python-SDK 这类运行时优先读环境变量 HTTP(S)_PROXY，
  读不到才回退系统代理，个别版本干脆两者都不读。桌面版大模型客户端恰好属于
  这一类——它们的 API 请求会绕过系统代理直接出网，于是系统代理对它们等于没开。

代价与边界（必须知道）：
  · 环境变量是「用户级 + 对之后启动的进程生效」，已经在跑的进程不会变；
  · 写的是 HKCU\\Environment，属于持久化改动，必须在停止时清理——
    否则代理关掉后，所有命令行工具会指向一个没人监听的端口而集体超时。
    因此：启动时写入、退出时（含 Ctrl+C / 关闭窗口）清理，停止脚本再兜一次。
  · 走直连的目标靠 NO_PROXY 放行。NO_PROXY 是后缀匹配，无法表达"所有国内域名"，
    所以这里显式列出国内常用域与全部国内大模型域；未列出的国内小众域名会绕一次
    本地代理（客户端内部仍判直连，只是多一次环回，不影响正确性）。

用法：
  python env_proxy.py on        写入（指向 127.0.0.1:18888）
  python env_proxy.py on --port 18888
  python env_proxy.py off       删除
  python env_proxy.py status    只读查看
"""

from __future__ import annotations

import argparse
import ctypes
import sys

# v1.13.3：原先顶层 `import winreg` 让整个模块在 Linux/macOS 上无法导入，
# 连带八组离线回归在 CI / 第三方审核环境里被判成"环境阻塞"。这里降级为可选导入：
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

# 必须直连的域：本地服务 + 国内常用站 + 国内大模型端点。
# 后两项与 route_rules.CN_LLM 保持一致；此处重复列出是刻意的——
# env_proxy 会被独立调用（停止脚本、排障），不该为了一个常量去 import 客户端模块。
_NO_PROXY = ",".join([
    "localhost", "127.0.0.1", "::1", ".local", ".cn",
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
])

_SMTO_ABORTIFHUNG = 0x0002
_HWND_BROADCAST = 0xFFFF
_WM_SETTINGCHANGE = 0x001A


def _broadcast() -> None:
    """通知已运行的程序"环境变量变了"。不做这一步，只有新开的进程能看到。"""
    if not _WINDOWS:
        return
    try:
        ctypes.windll.user32.SendMessageTimeoutW(
            _HWND_BROADCAST, _WM_SETTINGCHANGE, 0, "Environment",
            _SMTO_ABORTIFHUNG, 2000, None)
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


def enable(port: int = 18888, quiet: bool = False) -> int:
    if not _WINDOWS:
        if not quiet:
            print("[env] 非 Windows 平台：代理变量为 no-op（模块可导入，仅供离线测试）")
        return 0
    url = f"http://127.0.0.1:{port}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        _set(name, url)
    for name in ("NO_PROXY", "no_proxy"):
        _set(name, _NO_PROXY)
    _broadcast()
    if not quiet:
        print(f"[env] 已为桌面应用与命令行工具设置代理变量 -> {url}")
        print(f"[env] 直连放行 {len(_NO_PROXY.split(','))} 项（本地服务 + 国内常用 + 国内大模型）")
        print("[env] 只对之后启动的进程生效；已在运行的桌面应用需退出重开")
    return 0


def disable(quiet: bool = False) -> int:
    if not _WINDOWS:
        if not quiet:
            print("[env] 非 Windows 平台：代理变量为 no-op（模块可导入，仅供离线测试）")
        return 0
    removed = 0
    for name in VARS:
        if _get(name):
            _del(name)
            removed += 1
    _broadcast()
    if not quiet:
        print(f"[env] 已清除 {removed} 项代理变量" if removed else "[env] 代理变量本就不存在")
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
    ap = argparse.ArgumentParser(description="为桌面应用写入/清理进程级代理变量")
    ap.add_argument("action", choices=["on", "off", "status"])
    ap.add_argument("--port", type=int, default=18888)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.action == "on":
        return enable(args.port, args.quiet)
    if args.action == "off":
        return disable(args.quiet)
    return status()


if __name__ == "__main__":
    raise SystemExit(main())
