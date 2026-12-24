# -*- coding: utf-8 -*-
"""落点链路体检 —— 部署前后都用它，纯标准库，不需要任何账号。

设计原则：**先验落点，再动 Worker**。
落点不合格时绝不改 Worker 变量，这样线上隧道始终不受影响（LANDING_URL 为空即旧行为）。

三种用法：

  1) 只验落点（刚部署完，还没碰 Worker）
     python landing_doctor.py --landing wss://<落点主机>/tunnel2 --landing-token <落点令牌>

  2) 只验 Worker 现状（改配置前，记录基线）
     python landing_doctor.py --worker https://xxx.workers.dev --token <TUNNEL_TOKEN>

  3) 整链体检（改完 Worker 后）
     python landing_doctor.py --worker https://xxx.workers.dev --token <TUNNEL_TOKEN> \
             --landing wss://<落点主机>/tunnel2 --landing-token <落点令牌>

退出码：0 全部通过；1 有失败项；2 参数不足。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ws  # noqa: E402

OK = "PASS"
BAD = "FAIL"
SKIP = "SKIP"

results: list[tuple[str, str, str]] = []


def record(name: str, state: str, detail: str = "") -> None:
    results.append((name, state, detail))
    mark = {OK: "[ OK ]", BAD: "[FAIL]", SKIP: "[SKIP]"}[state]
    print(f"{mark} {name}" + (f"\n        {detail}" if detail else ""), flush=True)


# --via 时使用的代理 opener；None 表示直连
_OPENER: urllib.request.OpenerDirector | None = None


def set_via(proxy: str | None) -> None:
    """让 HTTP 检查经本地代理（典型用法：指向隧道客户端的 18888）。

    为什么必须有这个开关：本脚本默认用**系统 DNS** 解析 workers.dev，而这个
    域名在国内常被污染（解析到无关 IP）或在 ClientHello 后被 RST。此时脚本会
    报「Worker 不在线」，但工具真实连法是「候选边缘 IP + 固定 Host」，根本不
    走 DNS——把「本机 DNS 不通」误判成「Worker 挂了」，是这个脚本最容易骗人的
    一处。经 --via 走隧道客户端，测的才是真实路径。
    """
    global _OPENER
    if not proxy:
        _OPENER = None
        return
    url = proxy if "://" in proxy else f"http://{proxy}"
    _OPENER = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": url, "https": url}))
    # no_proxy 会让 ProxyHandler 静默跳过代理，导致"以为走了代理其实直连"
    for k in ("no_proxy", "NO_PROXY"):
        os.environ.pop(k, None)


def http_json(url: str, timeout: float = 20.0,
              headers: dict | None = None) -> tuple[bool, str]:
    # 必须显式给 UA：urllib 默认的 Python-urllib/x.y 会被 Cloudflare 按指纹
    # 拦成 403 error 1010，看起来像 Worker 鉴权失败，实际与 Worker 无关。
    h = {"User-Agent": "EdgeCat-doctor/1.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        open_fn = _OPENER.open if _OPENER is not None else urllib.request.urlopen
        with open_fn(req, timeout=timeout) as r:
            return True, r.read(600).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        body = e.read(400).decode("utf-8", "replace").strip()
        return False, f"HTTP {e.code} {body[:200]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# 字节透传的备选测试站点：任何一个能拿到 HTTP 响应即证明字节流是通的
BYTE_TEST_FALLBACKS = ("example.com", "www.example.com", "neverssl.com", "mirrors.aliyun.com")


def byte_test_hosts(args) -> list[str]:
    hosts: list[str] = []
    if args.test_host:
        hosts.append(args.test_host)
    for h in BYTE_TEST_FALLBACKS:
        if h not in hosts:
            hosts.append(h)
    return hosts[:5]


async def ws_open(url: str, path: str, insecure: bool, timeout: float):
    u = urlsplit(url)
    secure = u.scheme in ("wss", "https")
    host = u.hostname or ""
    port = u.port or (443 if secure else 80)
    ctx = None
    if secure:
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

    started = time.monotonic()
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ctx,
                                server_hostname=host if secure else None),
        timeout=timeout,
    )
    tcp_ms = (time.monotonic() - started) * 1000
    host_header = host if port in (80, 443) else f"{host}:{port}"
    await asyncio.wait_for(ws.client_handshake(reader, writer, host_header, path), timeout=timeout)
    return reader, writer, tcp_ms


async def read_json(reader, timeout: float) -> dict:
    op, payload = await asyncio.wait_for(ws.read_frame(reader), timeout=timeout)
    try:
        return json.loads(payload.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return {"raw": payload[:120].decode("utf-8", "replace")}


async def check_landing(url: str, token: str, args) -> None:
    u = urlsplit(url)
    path = u.path or "/tunnel2"
    base_http = ("https://" + u.netloc) if u.scheme in ("wss", "https") else ("http://" + u.netloc)

    # 1) 平台健康检查（Render / Back4App / Cloady 等平台的探活也走这条，必须 200 且是 tunnel 服务）
    ok, body = http_json(base_http + "/", timeout=args.timeout)
    if ok and "service" in body and "tunnel" in body:
        record("落点根路径", OK, body[:120])
    elif ok:
        record("落点根路径", BAD, f"返回内容不像本服务：{body[:120]}")
    else:
        record("落点根路径", BAD, f"{body}  ← 落点没起来 / 域名写错 / 平台还在构建")

    if not token:
        record("落点令牌校验", SKIP, "未提供 --landing-token，跳过 WS 验证")
        return

    # 2) 错误令牌必须被拒（否则等于开放代理）
    try:
        r, w, _ = await ws_open(url, path, args.insecure, args.timeout)
        w.write(ws.encode_frame(json.dumps(
            {"t": "conn", "host": args.test_host, "port": args.test_port,
             "token": "definitely-wrong"}).encode(), ws.OP_TEXT))
        await w.drain()
        reply = await read_json(r, args.timeout)
        w.close()
        if reply.get("t") == "err":
            record("错误令牌被拒绝", OK, str(reply)[:100])
        else:
            record("错误令牌被拒绝", BAD, f"竟然接受了错误令牌：{str(reply)[:100]}（落点必须设 TUNNEL_TOKEN）")
    except Exception as e:
        record("错误令牌被拒绝", BAD, f"{type(e).__name__}: {e}")

    # 3) 正确令牌 + 连到 AI 目标（Worker 真正需要的能力）
    for host in [h.strip() for h in args.ai_hosts.split(",") if h.strip()]:
        try:
            r, w, tcp_ms = await ws_open(url, path, args.insecure, args.timeout)
            t0 = time.monotonic()
            w.write(ws.encode_frame(json.dumps(
                {"t": "conn", "host": host, "port": 443, "token": token}).encode(), ws.OP_TEXT))
            await w.drain()
            reply = await read_json(r, args.timeout)
            w.close()
            if reply.get("t") == "ok":
                record(f"落点连 {host}:443", OK,
                       f"TCP {tcp_ms:.0f}ms，落点建连 {(time.monotonic()-t0)*1000:.0f}ms")
            else:
                record(f"落点连 {host}:443", BAD, str(reply)[:160])
        except Exception as e:
            record(f"落点连 {host}:443", BAD, f"{type(e).__name__}: {e}")

    # 4) 真实字节透传（证明不是只握手成功）
    #    单个测试站点可能在某些网络下不可达，逐个回退，避免把「测试站点不通」误判成落点故障
    tried: list[str] = []
    last_detail = ""
    for host in byte_test_hosts(args):
        try:
            r, w, _ = await ws_open(url, path, args.insecure, args.timeout)
            w.write(ws.encode_frame(json.dumps(
                {"t": "conn", "host": host, "port": args.test_port,
                 "token": token}).encode(), ws.OP_TEXT))
            await w.drain()
            hello = await read_json(r, args.timeout)
            if hello.get("t") != "ok":
                tried.append(f"{host}(握手拒绝)")
                last_detail = str(hello)[:140]
                w.close()
                continue
            w.write(ws.encode_frame(
                f"GET / HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()))
            await w.drain()
            total = b""
            try:
                while len(total) < 4096:
                    op, payload = await asyncio.wait_for(ws.read_frame(r), timeout=args.timeout)
                    if op == ws.OP_CLOSE:
                        break
                    total += payload
            except Exception:
                pass
            w.close()
            head = total[:60].decode("utf-8", "replace").replace("\r\n", " | ")
            if total.startswith(b"HTTP/"):
                record("字节透传", OK, f"{host} -> {len(total)}B，首行 {head}")
                return
            tried.append(host)
            last_detail = f"{host} 回 {len(total)}B，首行 {head or '(空)'}"
        except Exception as e:
            tried.append(host)
            last_detail = f"{host}: {type(e).__name__}: {e}"
    record("字节透传", BAD,
           f"候选 {', '.join(tried)} 均未拿到 HTTP 响应。最后一次：{last_detail}\n"
           f"        若落点在国外而测试站点在国内，可用 --test-host 指定一个两边都能访问的站点")


def check_worker(worker: str, token: str, args) -> None:
    base = worker.rstrip("/")

    ok, body = http_json(base + "/", timeout=args.timeout)
    if ok and "tunnel" in body:
        try:
            info = json.loads(body)
        except json.JSONDecodeError:
            info = {}
        cached = info.get("landing_preferred_cached")
        record("Worker 在线", OK, f"colo={info.get('colo','?')} 落点缓存={cached}")
        if "landing_preferred_cached" not in info:
            record("Worker 版本", BAD,
                   "返回里没有落点字段 —— 线上还是旧代码，必须先部署 tunnel-worker.js")
    else:
        record("Worker 在线", BAD, body[:160])
        return

    if not token:
        record("Worker 落点端点", SKIP, "未提供 --token，跳过 /landing")
        return

    ok, body = http_json(
        f"{base}/landing?host={args.ai_hosts.split(',')[0].strip()}&port=443",
        timeout=max(args.timeout, 45.0),
        headers={"x-tunnel-token": token},
    )
    if ok:
        try:
            d = json.loads(body)
        except json.JSONDecodeError:
            record("Worker 落点端点", BAD, body[:160])
            return
        if "landing" not in d:
            # 旧代码没有 /landing 分支，会落到根路径的普通 JSON
            record("Worker 落点端点", BAD,
                   f"返回的不是落点探测结果：{str(d)[:120]} —— 线上是旧代码")
        elif d.get("ok"):
            record("Worker 落点端点", OK, f"经落点连通 {d.get('host')}，{str(d)[:120]}")
        else:
            err = str(d.get("error") or d)[:160]
            if "LANDING_URL" in err:
                record("Worker 落点端点", BAD,
                       "LANDING_URL 未配置 —— 这是下一步要填的值（落点验过再填）")
            else:
                record("Worker 落点端点", BAD, err)
    else:
        record("Worker 落点端点", BAD, body[:160])


def main() -> int:
    ap = argparse.ArgumentParser(description="落点链路体检（不修改任何配置）")
    ap.add_argument("--landing", default="", help="落点地址，如 wss://xxx.onrender.com/tunnel2（也可以是 Back4App / Cloady 等容器平台域名）")
    ap.add_argument("--landing-token", default="", help="落点 TUNNEL_TOKEN")
    ap.add_argument("--worker", default="", help="Worker 地址，如 https://xxx.workers.dev")
    ap.add_argument("--token", default="", help="Worker 的 TUNNEL_TOKEN")
    ap.add_argument("--ai-hosts", default="claude.ai,chatgpt.com",
                    help="要验证能连通的 AI 目标（逗号分隔，默认 claude.ai,chatgpt.com）")
    ap.add_argument("--test-host", default="",
                    help="字节透传优先使用的站点；留空则自动在 example.com 等几个站点里回退选择")
    ap.add_argument("--test-port", type=int, default=80)
    ap.add_argument("--timeout", type=float, default=25.0, help="单步超时，落点冷启动时调大")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 证书校验（仅排障用）")
    ap.add_argument("--via", default="",
                    help="HTTP 检查经本地代理，填隧道客户端的监听地址（如 127.0.0.1:8899）。"
                         "无 VPN 时必须给：否则 workers.dev 走系统 DNS 会被污染/阻断，"
                         "误报成「Worker 不在线」")
    args = ap.parse_args()

    set_via(args.via)

    if not args.landing and not args.worker:
        ap.print_help()
        print("\n至少给一个：--landing（验落点）或 --worker（验 Worker）")
        return 2

    print("=" * 72)
    print("落点链路体检  " + time.strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 72)

    if args.landing:
        print(f"\n-- 落点 {urlsplit(args.landing).netloc} " + "-" * 30)
        asyncio.run(check_landing(args.landing, args.landing_token, args))

    if args.worker:
        print(f"\n-- Worker {urlsplit(args.worker).netloc} " + "-" * 26)
        check_worker(args.worker, args.token, args)

    fails = [n for n, s, _ in results if s == BAD]
    print("\n" + "=" * 72)
    if not fails:
        print("结论：全部通过，可以进入下一步。")
        return 0
    print(f"结论：{len(fails)} 项失败 -> " + "、".join(fails))
    print("排查顺序：落点根路径 -> 落点令牌 -> 目标连通 -> 字节透传 -> Worker LANDING_URL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
