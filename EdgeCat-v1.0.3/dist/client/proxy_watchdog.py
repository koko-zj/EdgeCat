# -*- coding: utf-8 -*-
"""独立看门狗：保证系统代理永远不会长期指向一个不可用的本地端口。

为什么需要第三层
----------------
第 1 层在客户端里（bind 成功才指向、退出即撤销），第 2 层在 supervisor 里
（客户端一死就撤销并重启）。但这两层属于**同一棵进程树**：任务管理器结束
进程树、上层会话回收、关机策略都会把它们一起 TerminateProcess 掉。被强杀
的进程不会执行 atexit，注册表里的 PAC 地址就留在原地。

本进程不依赖客户端/supervisor 存活：
  · 开机自启会注册独立的 ``EdgeCat-watchdog`` 项；
  · supervisor 也会在启动时幂等补拉（互保）；
  · 授权允许时另注册当前用户的每分钟计划任务（proxy_cleanup.py）作为终极兜底。

P0 稳定性（v1.0.2 加固）
------------------------
1. **5 秒轮询**（原 60 秒）：严格出口下缓存 PAC 没有 ``; DIRECT``，进程树被杀
   后必须尽快撤代理，否则国内站点也一起打不开。
2. **数据面探活**（原只看 TCP 端口）：事件循环卡死时内核仍会 accept，端口检查
   一直为真。现在发本地 PAC 请求，连续 2 次无响应（约 10 秒）即判定卡死。
3. **故障先恢复直连**：无论端口死还是卡死，第一步都按快照还原系统代理 + 还原
   桌面应用环境变量（严格出口也先恢复直连，可用性优先），第二步才处理进程：
   结束卡死的 supervisor/client（不带 /T，避免误杀看门狗自身）并拉起新 supervisor。
4. **残留泛化清理**：改过 listen 端口后，旧端口残留的 PAC/环境变量也能清掉。

两个动作，顺序不可颠倒
----------------------
1. 不可用 → **先无条件撤销系统代理**（先恢复直连，国内立刻可用）。
2. 然后且仅当用户没有显式停止（.run\\stop.flag 不存在）才拉起 supervisor，
   由它在监听成功之后再指回去。

只对 config.json 里的正式端口生效：临时实例（1889x）不归它管。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent          # dist/client
ROOT = HERE.parent.parent                        # EdgeCat
RUN = ROOT / ".run"
LOG = RUN / "watchdog.log"
STATE = RUN / "watchdog.state"
STOP_FLAG = RUN / "stop.flag"
PID_FILE = RUN / "watchdog.pid"
LAUNCHER = HERE / "launch_silent.py"

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

LOOP_INTERVAL = 5.0        # 轮询周期：从 60s 收紧到 5s
HANG_TRIES = 2             # 连续几次数据面无响应才认定卡死（≈10s）
PROBE_TIMEOUT = 2.0        # 单次探活等待回包的时限
SUPERVISOR_STALE = 45.0    # supervisor 心跳超过这么久视为卡死
LAUNCH_GRACE = 15.0        # 刚拉起 supervisor 后的保护期，避免重复拉起

sys.path.insert(0, str(HERE))
import apply_proxy  # noqa: E402
import proxy_health  # noqa: E402
import proxy_lifecycle  # noqa: E402


def note(msg: str) -> None:
    """只在状态变化/动作时落盘，避免每 5 秒一行把日志刷成噪音。"""
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def remember(state: str) -> None:
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        STATE.write_text(state, encoding="utf-8")
    except Exception:
        pass


def recall() -> str:
    try:
        return STATE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    return proxy_health.port_open(host, port, timeout=timeout)


def single_instance():
    """全局命名互斥体：只允许一个常驻看门狗。

    为什么需要：开机自启项、supervisor 补拉、EdgeCat-启动.bat 都会尝试拉起它。
    返回句柄（需保持引用）或 None（已有实例）。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(None, False, "Global\\EdgeCat-watchdog")
        if not handle:
            return None
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return object()


def pythonw() -> str:
    """优先无窗口解释器：计划任务若用 python.exe 调起，子进程会闪黑框。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        alt = exe.with_name("pythonw.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def launch_supervisor() -> bool:
    """脱离当前进程拉起 supervisor；watchdog 自身继续常驻。"""
    if not LAUNCHER.exists():
        note(f"missing launcher: {LAUNCHER}")
        return False
    env = os.environ.copy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)          # 代理指回自己是死循环
    env["PYTHONIOENCODING"] = "utf-8"
    base = [pythonw(), str(LAUNCHER)]
    kwargs = dict(cwd=str(ROOT), env=env, close_fds=True,
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL)
    for flags in (CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB,
                  CREATE_NO_WINDOW | DETACHED_PROCESS):
        try:
            subprocess.Popen(base, creationflags=flags, **kwargs)
            return True
        except OSError:
            continue            # 宿主 job 不允许 breakaway 时退回普通 detach
    return False


def _release_everything(port: int, hung: bool = False) -> bool:
    """先恢复直连：撤销系统代理（含任意旧端口残留）并还原环境变量代理。"""
    changed = False
    try:
        if apply_proxy.release_stale(port, unhealthy=(port,) if hung else ()):
            changed = True
    except Exception as exc:
        note(f"release failed: {type(exc).__name__}: {exc}")
    try:
        import env_proxy
        if env_proxy.needs_cleanup(port):
            env_proxy.disable(quiet=True, port=port)
            changed = True
    except Exception as exc:
        note(f"env cleanup failed: {type(exc).__name__}: {exc}")
    return changed


def _our_processes() -> list[tuple[int, str, str]]:
    try:
        import ecat_control
        return ecat_control.find_our_pids()
    except Exception:
        return []


def _kill_peer_processes(roles: tuple[str, ...] | None = None) -> list[str]:
    """结束卡死的 supervisor/client（只按 PID 杀，不带 /T，避免连带杀死看门狗）。"""
    killed: list[str] = []
    for pid, role, _cmd in _our_processes():
        if pid == os.getpid() or role == "watchdog":
            continue
        if roles is not None and role not in roles:
            continue
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=10)
            killed.append(f"{role}:{pid}")
        except Exception:
            continue
    return killed


def _heartbeat_fresh() -> bool:
    age = proxy_health.heartbeat_age(RUN)
    return age is not None and age <= SUPERVISOR_STALE


class _State:
    def __init__(self) -> None:
        self.hang_fails = 0
        self.last_launch = 0.0


def _ensure_running(host: str, port: int, state: _State, why: str) -> None:
    """端口不可用时保证 supervisor 在跑；只在它缺失或心跳过期时重启。"""
    now = time.time()
    if state.last_launch and now - state.last_launch < LAUNCH_GRACE:
        return
    fresh = _heartbeat_fresh()
    if fresh:
        if why != "hung":
            return                         # supervisor 活着，让它自己重启客户端
        # supervisor 活着，但客户端数据面已卡死：结束客户端让 supervisor 立即重启
        # （不等 supervisor 自己的 10s 探活周期），网络已在上一步恢复直连。
        killed = _kill_peer_processes(roles=("client",))
        if killed:
            note(f"hung: killed client {', '.join(killed)}, supervisor will restart it")
        return
    killed = _kill_peer_processes()
    if killed:
        note(f"{why}: killed stale processes {', '.join(killed)}")
        # 等端口释放（任务管理器结束是同步的，通常 <0.5s）
        for _ in range(10):
            if not proxy_health.port_open(host, port, timeout=0.2):
                break
            time.sleep(0.2)
    started = launch_supervisor()
    state.last_launch = now
    note(f"{why}: supervisor {'started' if started else 'launch failed'} (port {port})")


def check_once(state: _State, single: bool = False) -> int:
    """执行一次检查。返回 2 表示用户已显式停止，常驻循环应退出。"""
    host, port = proxy_lifecycle.configured_listen()
    status = proxy_health.probe(host, port, timeout=PROBE_TIMEOUT)

    if status == "ok":
        state.hang_fails = 0
        # 监听在 → 代理必须指向它（自愈"代理被人为关掉/被别的工具改掉"）
        if not proxy_lifecycle.points_to(port):
            try:
                proxy_lifecycle.acquire(port)
                note(f"proxy re-acquired -> 127.0.0.1:{port} (listener is up)")
            except Exception as exc:
                note(f"acquire failed: {type(exc).__name__}: {exc}")
        if recall() != f"up:{port}":
            remember(f"up:{port}")
        return 0

    if status == "hung":
        state.hang_fails += 1
        if single:
            state.hang_fails = HANG_TRIES
        if state.hang_fails < HANG_TRIES:
            remember(f"hang:{state.hang_fails}")
            return 0
        state.hang_fails = 0
        released = _release_everything(port, hung=True)
        note(f"port {port} hung (data-plane no response) -> "
             f"proxy released{'' if released else ' / already direct'}")
        if STOP_FLAG.exists():
            remember("stopped")
            return 2
        _ensure_running(host, port, state, "hung")
        remember("hung")
        return 0

    # dead：端口连不上
    state.hang_fails = 0
    prev = recall()
    released = _release_everything(port, hung=False)
    if STOP_FLAG.exists():
        if released:
            note(f"stopped by user: proxy released ({port} not listening)")
        remember("stopped")
        return 2
    if released or prev not in ("down", "hung"):
        note(f"port {port} not listening -> proxy released")
    _ensure_running(host, port, state, "dead")
    remember("down")
    return 0


def _cleanup_pid_file() -> None:
    try:
        if proxy_health.read_pid(PID_FILE) == os.getpid():
            PID_FILE.unlink()
    except OSError:
        pass


def main() -> int:
    state = _State()
    rc = check_once(state, single=True)
    return 2 if rc == 2 else 0


if __name__ == "__main__":
    if "--loop" in sys.argv:
        # 常驻模式：独立进程，由开机自启/控制中枢/supervisor 互保拉起。
        _guard = single_instance()
        if _guard is None:
            note("another watchdog already running, exit")
            sys.exit(0)
        proxy_health.write_pid(PID_FILE, os.getpid())
        _state = _State()
        try:
            while True:
                try:
                    if check_once(_state) == 2:
                        note("stop.flag present, watchdog exits")
                        break
                except Exception:
                    note("loop iteration failed:\n" + traceback.format_exc())
                time.sleep(LOOP_INTERVAL)
        finally:
            _cleanup_pid_file()
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:
        note("fatal:\n" + traceback.format_exc())
        raise
