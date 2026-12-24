# -*- coding: utf-8 -*-
"""系统代理与端口监听的生命周期绑定。

问题背景
--------
Windows 的系统代理是写在注册表里的**持久状态**，进程是**瞬态**的。两者之间
没有内核级绑定：进程被 TerminateProcess 强杀（任务管理器结束任务、进程树被
上层回收、关机策略）时，注册表里的 ProxyEnable=1 会原样留在原地，于是浏览器
把每个请求都发向一个无人监听的端口，表现为"整台机器没网"——连百度都打不开。
本项目已多次因此被误判为断网/软件坏了。

三条不变式（本文件负责第 1、2 条，第 3 条由 supervisor 与 watchdog 负责）
--------------------------------------------------------------------
1. **只有确认端口在监听，才允许把系统代理指向它。** 顺序永远是
   起监听 → 探活成功 → acquire()。反过来就是"开了代理但没服务"。
2. **进程退出必须撤销自己设的代理。** atexit 覆盖正常返回、未捕获异常、
   Ctrl+C；被强杀时 atexit 不执行，交给外部看门狗。
3. **撤销前必须确认"当前代理指向的正是自己"。** 多实例并存（临时测试实例
   跑在 1889x）时，测试实例退出绝不能把生产实例的代理关掉。

与 apply_proxy.py 的分工
------------------------
apply_proxy.py 是给 bat / 守护进程用的命令行工具（含 --mode off / --show）。
本模块是给**运行中的进程**用的库：只做端口级精确控制，复用 apply_proxy 的
注册表原语，保证全项目只有一套写入实现，不会出现两处格式分叉。
"""

from __future__ import annotations

import atexit
import json
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
import apply_proxy  # noqa: E402 —— 复用 _set_value/_get_value/notify_changed

_LOCK = threading.Lock()


def port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    """端口是否正在监听（供 proxy_cleanup.py 判定「端口不通才撤代理」）。"""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def log_cleanup(port: int) -> None:
    """落一条「已撤销残留代理」的日志，供事后诊断「为什么代理没了」。"""
    try:
        log_dir = HERE.parent.parent / ".run"
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "cleanup.log", "a", encoding="utf-8") as f:
            import time
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ")
                    + f"port {port} not listening -> proxy released (cleanup)\n")
    except Exception:
        pass


def _cfg_file() -> Path:
    """配置文件位置（本机数据目录优先，旧安装退回程序目录）。"""
    try:
        from ecat_cfg import cfg_path
        return Path(cfg_path())
    except ImportError:
        return HERE / "config.json"


def configured_listen() -> tuple[str, int]:
    """从 config.json 读监听地址；解析失败回落到 18888（与 apply_proxy 同源）。"""
    addr = ""
    try:
        cfg = json.loads(_cfg_file().read_text(encoding="utf-8"))
        addr = str(cfg.get("listen") or "")
    except Exception:
        addr = ""
    if ":" in addr:
        host, _, port = addr.rpartition(":")
        try:
            return host or "127.0.0.1", int(port)
        except ValueError:
            pass
    return "127.0.0.1", 18888


def current_server() -> str:
    return str(apply_proxy._get_value("ProxyServer") or "")


def current_pac() -> str:
    return str(apply_proxy._get_value("AutoConfigURL") or "")


def is_enabled() -> bool:
    return apply_proxy._get_value("ProxyEnable") == 1


def points_to(port: int) -> bool:
    """系统代理当前是否指向本软件（v1.0.1 起是本地 PAC；兼容旧版 ProxyServer）。"""
    return apply_proxy._ours(port)


def acquire(port: int) -> bool:
    """把系统代理指向本机 PAC：http://127.0.0.1:<port>/edgecat.pac。

    调用前提：端口必须已经在监听。本函数不做探活——探活属于调用方的时序
    责任（supervisor 用 port_open，客户端用自身 bind 成功），在这里再探一次
    只会制造"检查与写入之间"的新竞态窗口。

    写入之前先 capture_snapshot：把用户原本的 ProxyEnable/ProxyServer/
    ProxyOverride/AutoConfigURL/AutoDetect 抄一份。本软件只是"借用"系统代理，
    退出时必须能原样还回去，否则用户原有的 PAC 或别的代理软件会被永久顶掉。
    """
    with _LOCK:
        apply_proxy.enable(quiet=True, port=port)
    return True


def release(port: int | None = None) -> bool:
    """撤销系统代理：按接管前的快照还原，而不是一律写成 ProxyEnable=0。

    port 不为空时只在"当前指向该端口"时才撤销，避免误关别人的代理。
    返回是否真的写了注册表。
    """
    with _LOCK:
        if port is not None and not points_to(port):
            return False
        # 已经确认"这片地是我们耕的"，可以直接还原（force），
        # 不走 restore 里的二次归属判断——判断依据就是上面这行。
        return apply_proxy.restore_snapshot(port or 0, force=True)


def register_release(port: int) -> None:
    """进程退出时自动撤销（atexit 覆盖正常退出、未捕获异常、KeyboardInterrupt）。

    幂等：多次注册同一个 port 只会写一次注册表（release 内部判断）。
    被 TerminateProcess 强杀时不会执行——这是操作系统层面的限制，只能由
    外部 supervisor / 计划任务看门狗兜底。
    """
    atexit.register(release, port)
