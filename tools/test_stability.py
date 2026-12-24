# -*- coding: utf-8 -*-
"""P0 稳定性加固回归测试（纯标准库、离线、不写真实注册表/系统代理）。

覆盖：
  1. proxy_health 三态探针（ok / hung / dead）与心跳/进程存活工具；
  2. proxy_watchdog 状态机：端口死/卡死时先恢复直连再处理进程，连续两次才判卡死；
  3. 关键源码约束：开机自启双项+计划任务、supervisor 心跳/补拉看门狗/探活收紧、
     看门狗 5s 周期/不带 /T 杀进程、通用残留释放；
  4. env_proxy 备份记录写入端口：改 listen 后仍能按备份还原。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "EdgeCat-v1.0.3" / "dist" / "client"
sys.path.insert(0, str(CLIENT))

PASS = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(("  [PASS] " if cond else "  [FAIL] ") + label + (("  | " + detail) if detail else ""))


def _one_shot_server(mode: str):
    """起一个本地 TCP 服务：mode='ok' 立即回包，'hung' 接受后不回包。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def run() -> None:
        try:
            srv.settimeout(5)
            conn, _ = srv.accept()
            conn.settimeout(1)
            try:
                conn.recv(1024)
            except OSError:
                pass
            if mode == "ok":
                try:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass
            else:
                time.sleep(1.2)
            try:
                conn.close()
            except OSError:
                pass
        except OSError:
            pass
        finally:
            try:
                srv.close()
            except OSError:
                pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return port, t


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_health() -> None:
    print("== 1. proxy_health 三态探针 ==")
    import proxy_health

    dead_port = _free_port()
    check("未监听端口 probe=dead", proxy_health.probe("127.0.0.1", dead_port, timeout=0.5) == "dead")

    ok_port, t1 = _one_shot_server("ok")
    check("能回包的端口 probe=ok", proxy_health.probe("127.0.0.1", ok_port, timeout=1.0) == "ok")
    t1.join(timeout=3)

    hung_port, t2 = _one_shot_server("hung")
    st = proxy_health.probe("127.0.0.1", hung_port, timeout=0.4)
    check("只 accept 不回包 probe=hung（不再误判为健康）", st == "hung", st)
    t2.join(timeout=3)

    with tempfile.TemporaryDirectory() as td:
        proxy_health.touch_heartbeat(Path(td))
        age = proxy_health.heartbeat_age(Path(td))
        check("心跳写入后可读到年龄", age is not None and age < 2.0, str(age))
        old = time.time() - 120
        os.utime(Path(td) / proxy_health.HEARTBEAT_NAME, (old, old))
        age2 = proxy_health.heartbeat_age(Path(td))
        check("心跳过期可被识别", age2 is not None and age2 > 100, str(age2))
        check("不存在的目录心跳年龄为 None",
              proxy_health.heartbeat_age(Path(td) / "nope") is None)

    check("pid_alive 当前进程=True", proxy_health.pid_alive(os.getpid()) is True)
    check("pid_alive 无效 pid=False", proxy_health.pid_alive(0) is False)


def test_watchdog_state() -> None:
    print("== 2. proxy_watchdog 状态机 ==")
    import proxy_watchdog as wd

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        orig = {
            "STOP_FLAG": wd.STOP_FLAG,
            "probe": wd.proxy_health.probe,
            "release": wd._release_everything,
            "ensure": wd._ensure_running,
            "remember": wd.remember,
            "recall": wd.recall,
            "configured_listen": wd.proxy_lifecycle.configured_listen,
            "points_to": wd.proxy_lifecycle.points_to,
            "acquire": wd.proxy_lifecycle.acquire,
        }
        try:
            wd.STOP_FLAG = tmp / "stop.flag"
            status = {"v": "dead"}
            log: list[tuple] = []
            wd.proxy_health.probe = lambda host, port, timeout=2.0: status["v"]
            wd._release_everything = lambda port, hung=False: (log.append(("release", port, hung)) or True)
            wd._ensure_running = lambda host, port, state, why: log.append(("ensure", why))
            wd.remember = lambda state: None
            wd.recall = lambda: "up:18888"
            wd.proxy_lifecycle.configured_listen = lambda: ("127.0.0.1", 18888)
            wd.proxy_lifecycle.points_to = lambda port: True
            wd.proxy_lifecycle.acquire = lambda port: log.append(("acquire", port))

            state = wd._State()
            log.clear()
            status["v"] = "dead"
            rc = wd.check_once(state)
            check("dead：先释放代理再确保 supervisor",
                  rc == 0 and log[:2] == [("release", 18888, False), ("ensure", "dead")], str(log))

            log.clear()
            state = wd._State()
            status["v"] = "hung"
            wd.check_once(state)
            check("hung 第 1 次：不撤代理、不重启（防单次抖动）",
                  log == [] and state.hang_fails == 1, str(log))
            wd.check_once(state)
            check("hung 第 2 次：先恢复直连（hung=True）再结束卡死客户端",
                  log[:2] == [("release", 18888, True), ("ensure", "hung")], str(log))

            log.clear()
            state = wd._State()
            status["v"] = "dead"
            wd.STOP_FLAG.write_text("stop", encoding="utf-8")
            rc = wd.check_once(state)
            check("stop.flag：释放代理后返回 2，不再拉起 supervisor",
                  rc == 2 and all(x[0] != "ensure" for x in log), str(log))
            wd.STOP_FLAG.unlink()

            log.clear()
            state = wd._State()
            status["v"] = "ok"
            wd.proxy_lifecycle.points_to = lambda port: False
            rc = wd.check_once(state)
            check("ok 但代理未指向本端口：自动重新接管",
                  rc == 0 and ("acquire", 18888) in log, str(log))
        finally:
            wd.STOP_FLAG = orig["STOP_FLAG"]
            wd.proxy_health.probe = orig["probe"]
            wd._release_everything = orig["release"]
            wd._ensure_running = orig["ensure"]
            wd.remember = orig["remember"]
            wd.recall = orig["recall"]
            wd.proxy_lifecycle.configured_listen = orig["configured_listen"]
            wd.proxy_lifecycle.points_to = orig["points_to"]
            wd.proxy_lifecycle.acquire = orig["acquire"]


def test_sources() -> None:
    print("== 3. 关键源码约束 ==")
    wd = (CLIENT / "proxy_watchdog.py").read_text(encoding="utf-8")
    for kw in ("LOOP_INTERVAL = 5.0", "HANG_TRIES = 2", "PROBE_TIMEOUT = 2.0",
               "SUPERVISOR_STALE = 45.0", "proxy_health.probe", "apply_proxy.release_stale",
               '["taskkill", "/PID", str(pid), "/F"]', "CREATE_BREAKAWAY_FROM_JOB"):
        check(f"看门狗源码含 {kw}", kw in wd)
    check("看门狗杀进程不带 /T（避免误杀自己）",
          '"/T"' not in wd and '"/T",' not in wd)

    ls = (CLIENT / "launch_silent.py").read_text(encoding="utf-8")
    for kw in ("ALIVE_EVERY = 10.0", "ALIVE_TRIES = 2", "ALIVE_TIMEOUT = 2.0",
               "def ensure_watchdog", "proxy_health.touch_heartbeat", "def disable_env_proxy",
               "apply_proxy.release_stale", "return 0.25 if uptime <= tight_for else 1.0",
               "disable_proxy(port)\n    disable_env_proxy(port)\n    if not CLIENT.exists()"):
        check(f"supervisor 源码含 {kw}", kw in ls)
    check("supervisor 补拉看门狗与退出/卡死时清环境变量",
          "ensure_watchdog()" in ls and ls.count("disable_env_proxy(port)") >= 3)

    ec = (CLIENT / "ecat_control.py").read_text(encoding="utf-8")
    for kw in ("WATCHDOG_AUTOSTART_NAME", "CLEANUP_TASK_NAME", "EdgeCat-watchdog",
               "EdgeCat-Cleanup", "def _register_cleanup_task", "/SC", "MINUTE",
               "for name in (AUTOSTART_NAME, WATCHDOG_AUTOSTART_NAME)"):
        check(f"自启/计划任务源码含 {kw}", kw in ec)
    check("开机自启同时写入 EdgeCat-tunnel 与 EdgeCat-watchdog",
          'entries = {\n        AUTOSTART_NAME:' in ec
          and 'WATCHDOG_AUTOSTART_NAME:' in ec)
    start_body = ec[ec.find("def cmd_start("):ec.find("def cmd_stop(")]
    check("cmd_start 也会兜底注册清理任务", "_register_cleanup_task()" in start_body)

    ap = (CLIENT / "apply_proxy.py").read_text(encoding="utf-8")
    check("apply_proxy 提供通用残留释放 release_stale",
          "def release_stale(" in ap and "unhealthy" in ap)
    check("无快照还原后也会刷新系统缓存", "_minimal_off()\n        notify_changed(times=3)" in ap)

    pg = (CLIENT / "proxy_guard.py").read_text(encoding="utf-8")
    pc = (CLIENT / "proxy_cleanup.py").read_text(encoding="utf-8")
    check("守夜改用数据面探活", "proxy_health.probe" in pg and "release_stale" in pg)
    check("计划任务清理改用数据面探活", "proxy_health.probe" in pc and "release_stale" in pc)

    sa = (CLIENT / "setup_autostart.py").read_text(encoding="utf-8")
    ra = (CLIENT / "remove_autostart.py").read_text(encoding="utf-8")
    check("setup_autostart 注册看门狗自启", "WATCHDOG_VALUE_NAME" in sa and "proxy_watchdog.py" in sa)
    check("remove_autostart 同时移除看门狗与计划任务",
          "WATCHDOG_VALUE_NAME" in ra and "TASK_NAME" in ra)

    doc06 = (ROOT / "EdgeCat-v1.0.3" / "docs" / "06-桌面应用接入.md").read_text(encoding="utf-8")
    doc09 = (ROOT / "EdgeCat-v1.0.3" / "docs" / "09-故障排查.md").read_text(encoding="utf-8")
    doc05 = (ROOT / "EdgeCat-v1.0.3" / "docs" / "05-图形界面与便携版.md").read_text(encoding="utf-8")
    check("文档写明先恢复直连与 5 秒看门狗",
          "先恢复直连" in doc06 and "每 5 秒" in doc06
          and "每 5 秒" in doc05 and "约 10 秒" in doc06)
    check("排障文档更新为数据面 2 次探活", "连续 2 次" in doc09 and "每 10 秒" in doc09)


def test_env_backup_port() -> None:
    print("== 4. env_proxy：改端口后仍按备份还原 ==")
    import env_proxy

    real = {k: getattr(env_proxy, k) for k in
            ("_WINDOWS", "_get", "_set", "_del", "_broadcast", "backup_path", "configured_port")}
    store: dict[str, str] = {}
    casts: list[int] = []
    with tempfile.TemporaryDirectory() as td:
        try:
            env_proxy._WINDOWS = True
            env_proxy._broadcast = lambda: casts.append(1)
            env_proxy.configured_port = lambda default=18888: 18999
            env_proxy.backup_path = lambda: Path(td) / "env_proxy_backup.json"
            env_proxy._get = lambda name: store.get(str(name).lower(), "")
            env_proxy._set = lambda name, val: store.__setitem__(str(name).lower(), str(val))
            env_proxy._del = lambda name: store.pop(str(name).lower(), None)

            store["http_proxy"] = "http://user:pass@corp.local:8080"
            env_proxy.enable(18888, quiet=True)
            snap = json.loads(env_proxy.backup_path().read_text(encoding="utf-8"))
            check("备份记录写入端口", snap.get("_edgecat_port") == "18888", str(snap))
            check("备份保留用户原值", snap.get("http_proxy") == "http://user:pass@corp.local:8080")

            # 用户后来改了 listen（configured_port=18999），disable 仍按备份还原
            env_proxy.disable(quiet=True)
            check("改端口后仍能还原用户原值",
                  store.get("http_proxy") == "http://user:pass@corp.local:8080"
                  and "https_proxy" not in store, str(store))
            check("备份用后即删", not env_proxy.backup_path().exists())

            # 备份里残留旧端口值：不能当成原值还原回去
            store.clear()
            env_proxy.backup_path().write_text(json.dumps({
                "_edgecat_port": "18888",
                "http_proxy": "http://127.0.0.1:18888",
            }), encoding="utf-8")
            store["http_proxy"] = "http://127.0.0.1:18999"
            env_proxy.disable(quiet=True)
            check("改端口后旧 EdgeCat 残留仍被清掉", store == {}, str(store))
        finally:
            for k, v in real.items():
                setattr(env_proxy, k, v)


def main() -> int:
    test_health()
    test_watchdog_state()
    test_sources()
    test_env_backup_port()
    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
