# -*- coding: utf-8 -*-
"""换机复刻自检：一条命令给出 PASS/FAIL 表，供接手方（人或 AI）判断环境是否可用。

设计原则
--------
1. 只用标准库（cryptography 有则用、无则降级），不依赖 pip 安装即可先跑起来。
2. 每一项都给出「失败时该看哪里」，而不是只报 FAIL——接手方最缺的是定位线索。
3. 网络项必须经本地代理端口发起，不允许直连冒充通过；出口归属单独打印，不计成败
   （因为落点可能漂移，org 变化不等于故障）。

用法
----
    python selfcheck.py                 # 完整自检（约 60-120 秒）
    python selfcheck.py --quick         # 跳过网络项，只查本地环境
    python selfcheck.py --port 8899     # 指定被测代理端口

退出码：0 = 全通过；1 = 有 FAIL；2 = 配置文件缺失或无法解析。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

# stdout 接管道时 Python 默认用系统 locale 编码（简体 Windows 为 cp936），
# 而调用方（图形界面）按 UTF-8 解码，不统一就会整屏乱码。这里显式统一，
# 使本脚本被任何父进程调用时输出都是 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from ecat_cfg import cfg_path as _cfg_path
    CFG_PATH = str(_cfg_path())
except ImportError:  # 缺模块时退回旧位置，自检本身不能因此跑不起来
    CFG_PATH = os.path.join(HERE, "config.json")

# 期望状态码。401/405 不是错误，而是"已到达对方、只是没带凭据"的证明。
TARGETS = [
    ("google/generate_204", "https://www.google.com/generate_204", {204}),
    ("chatgpt.com", "https://chatgpt.com/", {200, 403}),
    ("api.openai.com", "https://api.openai.com/v1/models", {401, 403}),
    ("api.anthropic.com", "https://api.anthropic.com/v1/messages", {405, 401, 403}),
    ("github.com", "https://github.com/", {200}),
]

_rows = []


def add(name: str, ok: bool, detail: str = "") -> bool:
    _rows.append((name, bool(ok), detail))
    tag = "PASS" if ok else "FAIL"
    print("[%s] %-28s %s" % (tag, name, detail), flush=True)
    return ok


def note(name: str, detail: str) -> None:
    _rows.append((name, None, detail))
    print("[INFO] %-28s %s" % (name, detail), flush=True)


def check_python() -> bool:
    v = sys.version_info
    ok = v >= (3, 10)
    return add("Python 版本", ok, "%d.%d.%d %s" % (v[0], v[1], v[2], "" if ok else "（需 3.10+）"))


def load_cfg() -> dict | None:
    if not os.path.exists(CFG_PATH):
        add("config.json 存在", False, CFG_PATH)
        return None
    try:
        cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    except Exception as exc:
        add("config.json 可解析", False, "%s: %s" % (type(exc).__name__, exc))
        return None
    add("config.json 可解析", True, "%d 个字段" % len(cfg))
    return cfg


def check_cfg(cfg: dict) -> bool:
    missing = [k for k in ("upstream", "token", "listen") if not cfg.get(k)]
    add("关键字段齐全", not missing, "缺 %s" % missing if missing else "upstream/token/listen")
    token = str(cfg.get("token") or "")
    add("令牌长度", len(token) >= 16,
        "%d 字符%s" % (len(token), "" if len(token) >= 16 else "（疑似未恢复令牌）"))
    up = str(cfg.get("upstream") or "")
    # ws:// 走 80 端口是本方案刻意选择（TLS 的 SNI 会被阻断），不是配置错误。
    # 但 wss:// 也可用（需绑自有域名，或网络本身放行 443）；两种都视为合法。
    note("上游地址", up)
    low = up.lower()
    if low.startswith("ws://"):
        note("上游传输", "ws://（80 端口，明文 HTTP；国内网络抗 SNI 阻断的默认选择）")
    elif low.startswith("wss://"):
        note("上游传输", "wss://（443 端口，TLS；若网络拦截 *.workers.dev 的 SNI 需绑自有域名）")
    add("加密开关", bool(cfg.get("encrypt", True)),
        "encrypt=%s" % cfg.get("encrypt"))
    add("路由策略", (cfg.get("route_policy") or "learned") == "learned",
        "route_policy=%s" % (cfg.get("route_policy") or "learned"))
    return not missing and len(token) >= 16


def check_crypto() -> bool:
    sys.path.insert(0, HERE)
    try:
        import aesgcm
    except Exception as exc:
        return add("加密模块可导入", False, "%s: %s" % (type(exc).__name__, exc))

    backend = getattr(aesgcm, "BACKEND", "?")
    # 纯 Python 后端可用但极慢（约 0.8 MB/s），落点侧会因此成为吞吐瓶颈
    note("加密后端", backend + ("（原生，推荐）" if backend == "native" else "（纯 Python，速度差约千倍）"))

    try:
        c = aesgcm.make_cipher("selfcheck-token-0123456789abcdef")
        data = bytes(65536)
        t0 = time.perf_counter()
        blob = c.seal(data)
        dt = max(time.perf_counter() - t0, 1e-9)
        ok = c.unseal(blob) == data
        add("加解密往返", ok, "64KB 耗时 %.1fms → 约 %.1f MB/s" % (dt * 1000, 0.0655 / dt))
        bad = bytearray(blob)
        bad[-1] ^= 0xFF
        try:
            c.unseal(bytes(bad))
            add("篡改检测", False, "被篡改的密文竟然解开了")
        except ValueError:
            add("篡改检测", True, "已拒绝")
    except Exception as exc:
        add("加解密往返", False, "%s: %s" % (type(exc).__name__, exc))
    return all(ok for _, ok, _ in _rows if ok is not None)


def check_policy() -> bool:
    try:
        import route_policy
        import route_rules
    except Exception as exc:
        return add("路由模块可导入", False, "%s: %s" % (type(exc).__name__, exc))

    try:
        p = route_policy.RoutePolicy(HERE, True, route_rules.FOREIGN_LLM)
        ai = p.decide("chatgpt.com")
        cn = p.decide("www.baidu.com")
        add("AI 域名强制隧道", ai == "tunnel", "chatgpt.com -> %s" % ai)
        add("国内站点不强制隧道", cn != "tunnel", "baidu.com -> %s" % cn)
    except Exception as exc:
        add("路由判定", False, "%s: %s" % (type(exc).__name__, exc))

    # 新布局把学习表放在安装根「路由表/学习表.txt」，旧的 route_learn.json 仅作兼容。
    # 只认 JSON 会让人以为"没生成"，其实学到的东西都写进 txt 了。
    learn_txt = os.path.join(os.path.dirname(os.path.dirname(HERE)),
                             "路由表", "学习表.txt")
    learn = os.path.join(HERE, "route_learn.json")
    if os.path.exists(learn_txt):
        try:
            with open(learn_txt, encoding="utf-8") as f:
                rules = [ln for ln in f.read().splitlines()
                         if ln.strip() and not ln.lstrip().startswith("#")
                         and not ln.strip().startswith("[")]
            note("学习表", "路由表/学习表.txt 共 %d 条（本机累积，换机后重新学习）"
                 % len(rules))
        except Exception:
            note("学习表", "存在但无法读取，可删除后重新学习")
    elif os.path.exists(learn):
        try:
            d = json.load(open(learn, encoding="utf-8"))
            note("学习表", "隧道 %d 条 / 直连 %d 条（本机累积，换机后应重新学习）"
                 % (len(d.get("tunnel", [])), len(d.get("direct", []))))
        except Exception:
            note("学习表", "存在但无法解析，建议删除后重新学习")
    else:
        note("学习表", "尚未生成，首次请求时会自动建立")
    return all(ok for _, ok, _ in _rows if ok is not None)


def port_open(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1.5)
        return s.connect_ex((host, port)) == 0


def check_listen(cfg: dict) -> tuple[bool, str]:
    addr = str(cfg.get("listen") or "127.0.0.1:18888")
    host, _, p = addr.rpartition(":")
    host = host or "127.0.0.1"
    try:
        port = int(p)
    except ValueError:
        return add("监听地址格式", False, addr), ""
    ok = port_open(host, port)
    add("代理端口监听", ok, "%s%s" % (addr, "" if ok else "（未监听：客户端没启动或已退出）"))
    return ok, "%s:%d" % (host, port)


def check_system_proxy(proxy_addr: str) -> bool:
    if os.name != "nt":
        note("系统代理", "非 Windows，跳过注册表检查")
        return True
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")

        def _get(name):
            try:
                return winreg.QueryValueEx(k, name)[0]
            except FileNotFoundError:
                return None

        enabled = int(_get("ProxyEnable") or 0)
        server = str(_get("ProxyServer") or "")
        override = str(_get("ProxyOverride") or "")
        pac = str(_get("AutoConfigURL") or "")
    except Exception as exc:
        return add("系统代理可读", False, "%s: %s" % (type(exc).__name__, exc))

    port = proxy_addr.split(":")[-1]
    # v1.0.1：系统代理由本地 PAC 接管（AutoConfigURL=http://127.0.0.1:<port>/edgecat.pac）；
    # 旧版 ProxyEnable/ProxyServer 写法保留兼容判断。
    pac_ok = pac.rstrip("/").lower().endswith(f":{port}/edgecat.pac")
    legacy_ok = bool(enabled) and port in server
    ok = pac_ok or legacy_ok
    if pac_ok:
        detail = "AutoConfigURL=%s（代理不可达自动回退直连）" % pac
    else:
        detail = "ProxyEnable=%d ProxyServer=%s" % (enabled, server or "<空>")
    add("系统代理指向客户端", ok, detail)
    if ok and not pac_ok:
        # 旧版手动代理模式：这三个域若仍在绕过列表，浏览器会直连，表现为"能上网但打不开 AI 站"
        bad = [d for d in ("openai.com", "anthropic.com", "claude.ai", "claude.com")
               if d in override]
        add("绕过列表未包含 AI 域", not bad, "命中 %s" % bad if bad else "已清理")
    return ok


def _opener(proxy_addr: str, verify_tls: bool = True):
    # 默认走标准证书校验：自检是要判断「链路到底通不通」，关闭校验会把
    # 中间人 / 证书错误也判成通，等于把最关键的一类故障藏起来。
    # 仅保留显式 verify_tls=False 的参数用于特殊排障。
    h = {"http": "http://" + proxy_addr, "https": "http://" + proxy_addr}
    handler = (urllib.request.HTTPSHandler()
               if verify_tls else
               urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    return urllib.request.build_opener(urllib.request.ProxyHandler(h), handler)


def check_network(proxy_addr: str, timeout: float) -> bool:
    op = _opener(proxy_addr, verify_tls=True)
    all_ok = True
    for name, url, expect in TARGETS:
        t0 = time.perf_counter()
        code = 0
        try:
            r = op.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 selfcheck"}),
                        timeout=timeout)
            code = r.status
            try:
                r.read(65536)
            except Exception:
                pass
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception as exc:
            add("连通 %s" % name, False, "%s: %s" % (type(exc).__name__, str(exc)[:60]))
            all_ok = False
            continue
        dt = time.perf_counter() - t0
        ok = code in expect
        add("连通 %s" % name, ok, "HTTP %d  %.1fs  期望 %s" % (code, dt, sorted(expect)))
        all_ok = all_ok and ok

    # 出口归属：只做信息展示。org 变化说明落点漂移，不等于故障。
    try:
        r = op.open("https://ipinfo.io/json", timeout=timeout)
        info = json.loads(r.read().decode("utf-8", "replace"))
        note("出口归属", "%s / %s / %s" % (info.get("ip"), info.get("org"),
                                          (info.get("country"), info.get("city"))))
        # 说清这条信息的边界：ipinfo 不在落点名单里，走的是 Worker 自连；
        # 而 OpenAI/Claude 走落点，出口是另一个地址。两者不同，不能互相代替。
        note("出口说明", "ipinfo 走 Worker 自连；AI 站走落点，出口地址与此不同")
        if str(info.get("ip", "")).startswith(("192.168.", "10.", "172.16.")):
            add("出口不是本机内网", False, "疑似走了本地直连")
            all_ok = False
    except Exception as exc:
        note("出口归属", "查询失败（不影响判定）：%s" % type(exc).__name__)
    return all_ok


def main() -> int:
    ap = argparse.ArgumentParser(description="EdgeCat 换机自检")
    ap.add_argument("--quick", action="store_true", help="跳过网络项")
    ap.add_argument("--port", default=None, help="覆盖被测代理端口，如 8899")
    ap.add_argument("--timeout", type=float, default=40.0, help="单目标超时秒数")
    args = ap.parse_args()

    print("=" * 62)
    print(" EdgeCat 自检    %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print(" 目录 %s" % HERE)
    print("=" * 62)

    check_python()
    cfg = load_cfg()
    if cfg is None:
        print("\n结论：无法继续。请先运行安装向导生成 config.json，")
        print("      或把备份的 config.json 放回：%s" % os.path.dirname(CFG_PATH))
        return 2

    check_cfg(cfg)
    check_crypto()
    check_policy()

    if args.port:
        cfg["listen"] = "127.0.0.1:%s" % args.port
    alive, proxy_addr = check_listen(cfg)
    if alive:
        check_system_proxy(proxy_addr)
        if not args.quick:
            check_network(proxy_addr, args.timeout)
        else:
            note("网络项", "已按 --quick 跳过")
    else:
        note("网络项", "端口未监听，跳过")

    fails = [r for r in _rows if r[1] is False]
    print("-" * 62)
    if fails:
        print("结论：%d 项未通过 → %s" % (len(fails), "；".join(f[0] for f in fails)))
        print("定位顺序：先看「代理端口监听」，再看「系统代理指向客户端」，最后看具体站点的状态码。")
        return 1
    print("结论：全部通过。人工再看一眼「出口归属」是否不是本地运营商，即可交付使用。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
