# -*- coding: utf-8 -*-
"""极简代理清理：只撤代理，绝不拉起任何进程。

为什么单独做这个脚本（而非复用 proxy_watchdog.py）
--------------------------------------------------
proxy_watchdog.py 的 main() 在「端口不通」时会 release 代理、然后
launch_supervisor() 拉起 supervisor。这个「拉起」动作在计划任务（Task
Scheduler）上下文里会拿到 High 完整性令牌（RID 500 账户不受 UAC 过滤），
于是 supervisor -> client 整条链都是 High 权限，Medium 权限的 EdgeCat-停止.bat
taskkill 不掉 → 复现「关不上软件」。

本脚本只做一件事：确认 config.json 的正式端口不在监听时，无条件撤销系统
代理（ProxyEnable=0 + 删 AutoConfigURL）。它：
  1. 不拉起任何进程 —— 从根上避开 RID 500 提权悖论（没有 High 权限进程
     需要被 taskkill）。
  2. 只对正式端口生效 —— 临时实例（1889x）绝不碰全局代理。
  3. 幂等 —— 端口在监听 / 代理已关 时什么都不写，不会干扰正常状态。

它是「进程树被整棵回收（atexit/supervisor/watchdog 全没机会执行）时，唯一
还能存活并撤代理」的最后防线：Task Scheduler 启动的进程不属于任何登录会话
进程树，用户结束进程树 / 会话切换都杀不到它。

配合关系（与 proxy_lifecycle 的三条不变式一致）：
  - 端口在监听 + 代理未指过去 → 什么都不做（由 client/supervisor 负责 acquire，
    本脚本不反向指代理，避免与「只有确认端口在监听才开代理」的时序打架）。
  - 端口不在监听 + 代理仍指过去 → 撤销（本脚本的唯一职责）。
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import apply_proxy  # noqa: E402
import proxy_health  # noqa: E402
import proxy_lifecycle  # noqa: E402


def main() -> int:
    host, port = proxy_lifecycle.configured_listen()
    # 只处理「端口不可用 + 代理仍指向本软件」这一个坏态。
    # P0：用数据面探活识别“端口还在监听但事件循环卡死”，并用 release_stale
    # 兼容改过 listen 端口后的旧 PAC 残留；本脚本仍然只撤代理、绝不拉起进程。
    status = proxy_health.probe(host, port, timeout=2.0)
    if status == "ok":
        return 0
    try:
        if apply_proxy.release_stale(port, unhealthy=(port,) if status == "hung" else ()):
            # 只在真的写了注册表时才落一条日志，避免每分钟刷噪音。
            proxy_lifecycle.log_cleanup(port)
    except Exception:
        pass
    # v1.0.2：端口不可用时，顺手还原「桌面应用接入」写入的环境变量代理。
    # 必须带端口且先用 needs_cleanup 判一次：只清理本软件写入的残留，
    # 没写过就不碰注册表也不广播；用户自己的 Clash 等本地代理变量不会被动。
    try:
        import env_proxy
        if env_proxy.needs_cleanup(port):
            env_proxy.disable(quiet=True, port=port)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
