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
import sys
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
    """只读查看实际状态：注册表里是否真的指向本端口、备份是否还在。"""
    p = int(port or configured_port())
    vals = {name: _get(name) for name in ("HTTP_PROXY", "HTTPS_PROXY")}
    return {
        "port": p,
        "active": all(points_to_port(vals[name], p) for name in vals),
        "values": vals,
        "backup": backup_path().is_file(),
    }


def needs_cleanup(port: int | None = None) -> bool:
    """端口失联时是否还有需要还原的东西（备份存在，或变量精确指向本端口）。

    清理侧（看门狗 / 守夜 / 计划任务）先用它判一次：没有本软件写入的痕迹就
    什么都不做，既不写注册表也不广播，避免每分钟空转。
    """
    p = int(port or configured_port())
    if backup_path().is_file():
        return True
    return any(points_to_port(_get(name), p) for name in PROXY_VARS)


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
