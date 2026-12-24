# -*- coding: utf-8 -*-
"""Headless supervisor for the EdgeCat tunnel client.

Why this file exists
--------------------
The previous launcher ran ``cmd.exe /c ... >> live.log 2>&1``.  On this machine
that chain is blocked by policy: the VBS wrote ``.run\\start.log`` but produced
neither a client process nor ``live.log``, so after every reboot the system proxy
still pointed at a dead 127.0.0.1:18888 and the browser had no network at all.

Design rules (do not relax them)
--------------------------------
1. Never spawn cmd.exe / powershell / wscript: this host blocks those chains.
   Only python -> subprocess(python) is used.
2. pythonw.exe friendly: no console, every line goes to .run\\live.log.
3. Single instance: if the listen port is already served, exit quietly.
4. Boot race: at logon the NIC and DNS are often not ready; wait until the host
   can actually reach a public probe, then start.
5. Crash loop: restart with capped exponential backoff instead of dying once.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import apply_proxy
import proxy_health
import proxy_lifecycle
from ecat_cfg import cfg_path          # 配置在本机数据目录，不随程序目录走

HERE = Path(__file__).resolve().parent          # dist/client
ROOT = HERE.parent.parent                        # EdgeCat
RUN = ROOT / ".run"
LOG = RUN / "live.log"
LOG_PREV = RUN / "live.1.log"
LOG_MAX = 8 * 1024 * 1024       # 单份上限 8 MB，超出在**下次启动**时滚动一次
CLIENT = HERE / "tunnel_client.py"
WATCHDOG = HERE / "proxy_watchdog.py"
WATCHDOG_PID = RUN / proxy_health.WATCHDOG_PID_NAME
CFG = Path(cfg_path())
EDGES = HERE / "edges.txt"
STOP_FLAG = RUN / "stop.flag"

CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CONSOLE = "--console" in sys.argv        # 前台启动时把日志同时打到窗口
PROBE_TIMEOUT = 3.0
NET_WAIT_MAX = 120          # seconds to wait for the network at logon

# v1.19.8：edges.txt 默认整份都是注释（启动完全按评分来，没有任何置顶 IP）。
# 这时不能再用它判断「网络就绪」，否则开机会白等满 NET_WAIT_MAX(120s) 才拉起客户端。
# 回落到与 Cloudflare 无关的公共 DoH 端点：只回答「这台机器现在能不能出网」，
# 与「该用哪个边缘」彻底解耦（后者是客户端评分的事）。
READY_PROBES = ["223.5.5.5", "119.29.29.29"]
HEALTHY_UPTIME = 300        # a run longer than this resets the backoff

# v10：**数据面**探活。三层守护里有一层一直空着 ——
#   ① 客户端内部：监听 socket 丢了会自己重建（_listen_forever）；
#   ② supervisor：进程退出会撤销系统代理并重启；
#   ③ watchdog：整棵进程树被杀也会撤销系统代理。
# 但「进程活着、端口在监听、事件循环卡死」这一种没有任何人管：内核照常完成
# TCP 握手（连接进 backlog），于是 port_open() 一直返回 True，三只眼睛全瞎。
# 用户看到的是"网页转圈到超时"，重启电脑才好。
# 这里按固定间隔往本地代理发一条**注定被拒**的请求，回到任意字节就算活着。
# P0 稳定性：间隔从 60s 收紧到 10s，连续 2 次失败（约 20s）即判卡死；
# 看门狗 5s 周期并行探活，任一方先发现都会先撤代理恢复直连再重启。
ALIVE_EVERY = 10.0          # 探活间隔（秒）
ALIVE_TIMEOUT = 2.0         # 单次探活等回包的时限
ALIVE_TRIES = 2             # 连续失败几次才认定卡死（≈20 秒）
ENSURE_WATCHDOG_EVERY = 15.0
WATCHDOG_AUTOSTART_GRACE = 25.0
_BEAT_EVERY = 5.0
_started_at = time.time()
_last_beat = 0.0
_last_wd_ensure = 0.0


def alive(host: str, port: int, timeout: float = ALIVE_TIMEOUT) -> bool:
    """代理是否真的在干活（而不只是占着端口）。

    发一条本地 PAC 请求：这条路径经过 accept → 读请求头 → 写回，正好覆盖
    "事件循环有没有被卡住"；用 /edgecat.pac 可绕开进程白名单，避免探活自己
    刷 403 日志。回什么都没关系，**收到字节**就是活的。

    为什么不探一个真实网站：那会把"外网断了/落点挂了"误判成"进程卡死"，
    于是不停重启，越重启越慢，还平白烧掉 Worker 配额。
    """
    return proxy_health.data_plane(host, port, timeout=timeout)


def beat(force: bool = False) -> None:
    """刷新 supervisor 心跳（看门狗据此判断 supervisor 是否卡死）。"""
    global _last_beat
    now = time.time()
    if not force and now - _last_beat < _BEAT_EVERY:
        return
    _last_beat = now
    proxy_health.touch_heartbeat(RUN)


def _pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        alt = exe.with_name("pythonw.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def _watchdog_alive() -> bool:
    pid = proxy_health.read_pid(WATCHDOG_PID)
    return bool(pid) and proxy_health.pid_alive(pid)


def _watchdog_run_configured() -> bool:
    """HKCU Run 里是否已有独立的 EdgeCat-watchdog 项。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            val, _ = winreg.QueryValueEx(k, "EdgeCat-watchdog")
            return "proxy_watchdog.py" in str(val)
    except Exception:
        return False


def ensure_watchdog(force: bool = False) -> None:
    """P0：supervisor 补拉看门狗（幂等，全局互斥体保证不会重复常驻）。

    开机自启现在会注册独立的 EdgeCat-watchdog 项；若该项存在，启动头 25 秒
    先让系统自启把它作为 explorer 的独立子进程拉起，避免它变成 supervisor
    的子进程、被 taskkill /T 顺手带走；过了保护期仍不在，则由 supervisor
    兜底拉起。看门狗被单独结束时，15 秒内会被这里补回。
    """
    global _last_wd_ensure
    now = time.time()
    if not force and now - _last_wd_ensure < ENSURE_WATCHDOG_EVERY:
        return
    _last_wd_ensure = now
    if _watchdog_alive() or not WATCHDOG.exists():
        return
    if _watchdog_run_configured() and now - _started_at < WATCHDOG_AUTOSTART_GRACE:
        return
    cmd = [_pythonw(), str(WATCHDOG), "--loop"]
    kwargs = dict(cwd=str(ROOT), env=child_env(), close_fds=True,
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL)
    for flags in (CREATE_NO_WINDOW | 0x00000008 | CREATE_BREAKAWAY_FROM_JOB,
                  CREATE_NO_WINDOW | 0x00000008):
        try:
            subprocess.Popen(cmd, creationflags=flags, **kwargs)
            return
        except OSError:
            continue


def rotate_log() -> None:
    """启动时滚一次日志，只保留「当前 + 上一份」。

    为什么需要：live.log 以前只追加，永不截断。跑一周的机器上它能到几十 MB，
    而 GUI 每 2 秒要读它（诊断页、总览实时信息），越大越慢；用户想把它发给
    AI 排查，几十 MB 也没法直接看。8 MB 足够装下最近一次完整故障现场。

    只在**启动**时滚，不在写日志的过程中滚：本进程是 live.log 的唯一写者
    （见 spawn 的注释），启动这一刻还没开写，改名不会丢行、也不会和
    GUI 的读端抢文件锁。上一份覆盖式保留，不做无限堆积。
    """
    try:
        if LOG.exists() and LOG.stat().st_size > LOG_MAX:
            if LOG_PREV.exists():
                LOG_PREV.unlink()
            LOG.rename(LOG_PREV)
    except OSError:
        pass                        # 滚不动就继续追加，日志永远不能妨碍启动


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n"
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    if CONSOLE:
        # 前台启动（EdgeCat-启动.bat --console）时把同样的行打到窗口里，
        # 日志文件仍是唯一真相源，不引入第二套格式。
        try:
            print(line, end="", flush=True)
        except Exception:
            pass


def _single_instance():
    """全局命名互斥体：一台机器只允许一个 supervisor。

    为什么需要：看门狗每分钟会尝试拉起 supervisor。若不做单实例，端口尚未
    监听的窗口里会出现两个 supervisor，各 spawn 一个客户端，互相抢同一个
    监听端口（WinError 10048），日志噪音且启动变慢。
    返回句柄（需保持引用直到进程结束）或 None（已有实例）。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(None, False, "Global\\EdgeCat-launcher")
        if not handle:
            return None
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return object()          # 互斥体不可用时不要阻断启动


def disable_proxy(port: int) -> None:
    """客户端已退出/卡死：立刻撤销系统代理，不等新实例起来。

    为什么不能省：撤销前的这几秒里，浏览器每个请求都发向一个无人监听的端口，
    用户看到的是"整个浏览器打不开"，而不是"境外站点暂时打不开"。先恢复
    直连（国内可用），等新实例真正监听后再切回去。

    P0：用 release_stale 而不是只认配置端口，且传 unhealthy=(port,) 强制
    还原——卡死时端口 TCP 还在监听，但已无数据响应，必须当作不可用处理。
    """
    try:
        if apply_proxy.release_stale(port, unhealthy=(port,)):
            log(f"[launcher] proxy released -> direct ({port} unavailable)")
    except Exception as exc:
        log(f"[launcher] proxy release failed: {type(exc).__name__}: {exc}")


def disable_env_proxy(port: int) -> None:
    """客户端退出/卡死时同步还原桌面应用环境变量，避免它们指向死端口。"""
    try:
        import env_proxy
        if env_proxy.needs_cleanup(port):
            env_proxy.disable(quiet=True, port=port)
            log("[launcher] env proxy vars restored")
    except Exception as exc:
        log(f"[launcher] env proxy cleanup failed: {type(exc).__name__}: {exc}")


def _sleep_with_beat(seconds: float) -> None:
    """退避/等待期间持续心跳并确保看门狗在跑，避免被误判为卡死。"""
    end = time.time() + max(0.0, float(seconds))
    while True:
        beat()
        ensure_watchdog()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(1.0, left))


def listen_addr() -> tuple[str, int]:
    try:
        cfg = json.loads(CFG.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    addr = str(cfg.get("listen") or "127.0.0.1:18888")
    if ":" in addr:
        host, _, port = addr.rpartition(":")
        try:
            return host or "127.0.0.1", int(port)
        except ValueError:
            pass
    return "127.0.0.1", 18888


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _poll_delay(uptime: float, tight_for: float = 15.0) -> float:
    """等待端口的轮询间隔（v1.19.9.5）：前 tight_for 秒密查，之后拉长。

    原来这里是固定 `time.sleep(5)`：客户端实测 1.8s 就能监听，但 supervisor
    要等到第 5 秒那次轮询才**发现**端口通了，而 `enable_proxy()` 正好在这之后
    才执行——用户体感里的"启动 5–6 秒才能上网"有一多半来自这 3 秒空等，
    不是客户端评分慢（见 README §6.10）。0.25s 的密查让代理在端口就绪后
    0.25s 内切过去；15s 之后仍拉回 5s，避免长时间重试时空转。
    """
    return 0.25 if uptime <= tight_for else 1.0


def edge_candidates(limit: int = 6) -> list[str]:
    out: list[str] = []
    try:
        for raw in EDGES.read_text(encoding="utf-8").splitlines():
            ip = raw.strip()
            if ip and not ip.startswith("#"):
                out.append(ip)
            if len(out) >= limit:
                break
    except Exception:
        pass
    if not out:
        try:
            cfg = json.loads(CFG.read_text(encoding="utf-8"))
            pinned = str(cfg.get("pinned_ip") or "").strip()
            if pinned:
                out.append(pinned)
        except Exception:
            pass
    if not out:
        # 文件无置顶（默认情况）：用公共探测点判断网络是否就绪，见 READY_PROBES 注释
        out = list(READY_PROBES)
    return out


def network_ready() -> bool:
    """True as soon as any known edge accepts a TCP connection."""
    for ip in edge_candidates():
        for port in (80, 443):
            beat()                  # 网络慢时单轮探测可拖很久，别让心跳过期
            try:
                with socket.create_connection((ip, port), timeout=PROBE_TIMEOUT):
                    return True
            except OSError:
                continue
    return False


def wait_network() -> bool:
    deadline = time.time() + NET_WAIT_MAX
    logged = False
    while time.time() < deadline:
        beat()
        ensure_watchdog()
        if network_ready():
            if logged:
                log("[launcher] network ready")
            return True
        if not logged:
            log("[launcher] waiting for network (NIC not ready at logon)")
            logged = True
        time.sleep(3)
    log("[launcher] network still unreachable, starting client anyway")
    return False


def interpreter() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        alt = exe.with_name("python.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def child_env() -> dict:
    env = os.environ.copy()
    # a proxy env var would make the client dial itself
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _pump_client_log(proc: subprocess.Popen) -> None:
    """把客户端 stdout/stderr 泵进日志。supervisor 是唯一写者（见 spawn 注释）。"""
    try:
        for raw in iter(proc.stdout.readline, b""):
            if not raw:
                break
            text = raw.decode("utf-8", "replace").rstrip("\r\n")
            if text:
                log(text)
    except Exception:
        pass
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass


def spawn() -> subprocess.Popen:
    # 若 config.json 指定了 pinned_ip，改用 --connect-ip 显式锁定出口：
    # --connect-ip 的优先级高于 --ip-file，能把 pinned_ip 真正生效。
    # 同时附上第二个已验证的香港边缘作后备，保证 candidates > 1，
    # 从而保留运行期换边能力（单 IP 时 AUTO_MODE 会退化为 False）。
    # 回滚：删掉 config.json 里的 pinned_ip 即可恢复「全池评分」自动优选
    # （v1.19.8 起 edges.txt 默认只有注释，启动出口完全由评分决定）。
    pinned = ""
    env_proxy_on = False
    try:
        _cfg = json.loads(CFG.read_text(encoding="utf-8"))
        pinned = (_cfg.get("pinned_ip") or "").strip()
        # v1.0.2：桌面应用接入开关（访问控制页）由守护进程显式传给客户端；
        # 客户端 --env-proxy auto 也会读同一个字段，这里显式传一遍更直观、可排障。
        env_proxy_on = bool(_cfg.get("env_proxy_on"))
    except Exception:
        pinned = ""                      # 配置读不出就保持原有自动优选行为

    if pinned:
        HKG_BACKUP = "104.16.151.1"      # 实测同属 HKG 机房的备份边缘
        chain = pinned if HKG_BACKUP == pinned else f"{pinned},{HKG_BACKUP}"
        # v1.19.9.3：不再硬编码 --pool-size。它会覆盖 config.json 的 pool_size，
        # 使"调大连接池"这个改配置的动作完全无效（实测 16 被压回 4，
        # 12 个并发资源又排回 3 轮）。池大小交给 config.json 决定。
        cmd = [interpreter(), "-u", str(CLIENT), "--connect-ip", chain]
    else:
        cmd = [interpreter(), "-u", str(CLIENT), "--ip-file", str(EDGES)]
    if env_proxy_on:
        cmd += ["--env-proxy", "on"]
    log("[launcher] spawn " + " ".join(cmd))
    # v1.19.9.5：**日志只能有一个写者**。原来把客户端 stdout 接到自己打开的
    # `open(LOG, "ab")` 句柄上，于是两个进程同时写一个文件，而 Windows 上
    # **继承给子进程的句柄不保持追加语义**——子进程按自己的偏移从 0 往后写，
    # 直接把 supervisor 追加的行覆盖掉（实测 `listening on … after 1.8s` 就是
    # 这么消失的，日志只剩 `nothing listening`；用 os.O_APPEND 打开一样不行，
    # 已用双写者最小复现验证）。现在改成 PIPE + 泵线程：客户端所有输出由
    # supervisor 这个唯一写者落盘，行序也不再交错。
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=child_env(), creationflags=CREATE_NO_WINDOW, close_fds=True,
    )
    threading.Thread(target=_pump_client_log, args=(proc,), daemon=True).start()
    return proc


APPLY_PROXY = HERE / "apply_proxy.py"


def enable_proxy(port: int = 0) -> None:
    """客户端就绪后把系统代理指向本地监听端口。

    为什么必须放在守护进程里：开机自启走的是
    vbs -> pythonw -> 本文件，这条链上没有 EdgeCat-启动.bat，
    也就没有任何环节会去开系统代理——结果就是隧道起来了但浏览器不走它。
    apply_proxy.py --from-config 按 config.json 的 proxy_mode 决定
    写 PAC 还是写 ProxyServer，与手动启动的效果一致。

    port 给了就先做幂等短路：客户端在 bind 成功后已自行指向该端口，
    这里再写一次只会多广播一轮 WM_SETTINGCHANGE，没有意义。
    """
    if port and proxy_lifecycle.points_to(port):
        return
    if not APPLY_PROXY.exists():
        return
    try:
        res = subprocess.run(
            [interpreter(), "-u", str(APPLY_PROXY), "--from-config"],
            cwd=str(ROOT), env=child_env(), creationflags=CREATE_NO_WINDOW,
            capture_output=True, timeout=30,
        )
        out = (res.stdout or b"").decode("utf-8", "ignore").strip()
        log("[launcher] proxy " + (out.replace("\n", " | ") or f"rc={res.returncode}"))
    except Exception as exc:
        log(f"[launcher] proxy enable failed: {type(exc).__name__}: {exc}")


def _version() -> str:
    try:
        return (ROOT / "dist" / "VERSION.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return "?"


def main() -> int:
    # 先滚日志，再写任何一行 —— 顺序反了，本次启动的现场会跟着被改名。
    rotate_log()
    host, port = listen_addr()
    # 启动横幅：AI/人排查拿到的第一行就该回答"这是什么版本、在哪、监听谁"。
    # 没有它，一份 live.log 无法判断是不是用户换了安装目录、换了解释器版本。
    log(f"[launcher] EdgeCat {_version()} supervisor 启动 "
        f"pid={os.getpid()} python={sys.version.split()[0]} root={ROOT}")
    log(f"[launcher] 监听 {host}:{port}")
    # 单实例必须在 port_open 之前：端口还没监听的窗口里，看门狗会重复拉起
    # supervisor，两个实例各 spawn 一个客户端、互相抢端口（WinError 10048）。
    # 之前把 guard 放在 port_open 之后，实跑复现过双实例，所以前置到这里。
    guard = _single_instance()
    if guard is None:
        log("[launcher] another supervisor is already starting, exit")
        return 0
    # P0：心跳一启动就写，并确保看门狗在跑（开机自启缺旧项/被单独杀掉时互保）。
    beat(force=True)
    ensure_watchdog(force=True)
    if port_open(host, port):
        # 端口已在服务：可能是上次残留的客户端，也可能是另一实例。
        # 既然被拉起就代表"要运行"，代理同样要确保处于开启状态。
        log("[launcher] 端口已被占用，只确保代理开启后退出")
        enable_proxy(port)
        return 0                      # already served, nothing to do

    # 端口还没起来：**先把系统代理撤掉**。开机时上一轮会话很可能留下
    # ProxyEnable=1 指向这个端口，不撤就是"开机后整台机器没网"。
    # P0：放在所有提前 return 之前（客户端文件缺失也要先恢复直连）。
    disable_proxy(port)
    disable_env_proxy(port)
    if not CLIENT.exists():
        log(f"[launcher] missing client: {CLIENT}")
        return 1

    # A stale stop.flag only exists after an explicit stop (EdgeCat-停止.bat).
    # Starting the launcher by hand or at logon means "run", so drop it.
    try:
        STOP_FLAG.unlink()
    except OSError:
        pass

    log("[launcher] start requested")
    wait_network()

    backoff = 5
    while True:
        started = time.time()
        beat()
        ensure_watchdog()
        try:
            proc = spawn()
        except Exception as exc:
            log(f"[launcher] spawn failed: {type(exc).__name__}: {exc}")
            _sleep_with_beat(backoff)
            backoff = min(backoff * 2, 60)
            continue

        announced = False
        last_alive = 0.0
        alive_fails = 0
        while proc.poll() is None:
            uptime = time.time() - started
            beat()
            ensure_watchdog()
            time.sleep(_poll_delay(uptime))
            uptime = time.time() - started
            if not announced and port_open(host, port):
                log(f"[launcher] listening on {host}:{port} after {uptime:.1f}s")
                announced = True
                # 端口通了才开代理：过早指向一个还没监听的端口会让开机后
                # 头十几秒所有联网请求直接失败，用户会误判成"没网"。
                enable_proxy(port)
                last_alive = time.time()
            if not announced and uptime > 90:
                log("[launcher] no listener after 90s, client may be retrying")
            # 数据面探活（见 alive() 的注释）：端口在、进程在，不代表还能转发。
            if announced and time.time() - last_alive >= ALIVE_EVERY:
                last_alive = time.time()
                if alive(host, port):
                    if alive_fails:
                        log(f"[launcher] 探活恢复（此前连续失败 {alive_fails} 次）")
                    alive_fails = 0
                else:
                    alive_fails += 1
                    log(f"[launcher] 探活失败 {alive_fails}/{ALIVE_TRIES}"
                        f"（{ALIVE_TIMEOUT:g}s 内无任何响应）")
                    if alive_fails >= ALIVE_TRIES:
                        # 连续两次（约 20 秒）一个字节都不回：事件循环已卡死。
                        # 先撤代理恢复国内直连（严格出口下缓存 PAC 也没有 DIRECT），
                        # 再终止客户端让端口彻底释放，随后重启。
                        log("[launcher] 代理无响应已 2 次，先撤代理，再终止客户端并重启")
                        disable_proxy(port)
                        disable_env_proxy(port)
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        try:
                            proc.wait(timeout=10)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        break

        rc, uptime = proc.returncode, time.time() - started
        log(f"[launcher] client exited rc={rc} after {uptime:.0f}s")
        # 关键：先撤代理再重启。否则从这一刻到新实例监听成功之间，系统代理
        # 一直指向死端口，浏览器表现为"完全没网"。环境变量也一并还原。
        disable_proxy(port)
        disable_env_proxy(port)

        if STOP_FLAG.exists():
            log("[launcher] stop.flag present, exit without restart")
            return 0
        if port_open(host, port):
            log("[launcher] port now served by another instance, stop supervising")
            return 0
        if uptime > HEALTHY_UPTIME:
            backoff = 5
        log(f"[launcher] restart in {backoff}s")
        _sleep_with_beat(backoff)
        backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        log("[launcher] fatal:\n" + traceback.format_exc())
        raise
