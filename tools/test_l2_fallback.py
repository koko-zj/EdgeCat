# -*- coding: utf-8 -*-
"""v1.0.2「/direct 零回程不降级」回归测试（纯标准库、离线、不联网）。

背景（用户反馈「无法连接的网站变得更多了」）：
  Worker 的 /direct（自连）对相当一部分目标会出现「ack 成功、首字节前即
  收到 OP_CLOSE target closed」或零回传断开。旧实现有三处叠加缺陷：
    1. 数据面拿到零回程 EOF 就 break 关掉浏览器连接——同一请求内不降级落点，
       也不写学习表/不惩罚，于是每次请求都重撞同一条坏 /direct；
    2. 决策为 /direct 时 _LEG_URL[host] 存的是 /direct 的 URL，而「降级落点」
       走的 _open_with_failover 仍按 _LEG_URL 取入口 → 实际把 /direct 又拨了
       一遍，所谓降级从未真的落到落点；
    3. _l2_penalized 只对白名单 act == "tunnel" 生效，普通站的进程内惩罚无效。

覆盖：
  1. _open_landing_route 强制落点入口（不被 _LEG_URL 的 /direct 带偏）；
  2. ws_to_tcp 把 OP_CLOSE 的 target closed / down-eof 识别为 "closed"；
  3. _l2_penalized 对无白名单的普通目标生效；
  4. 端到端驱动 handle()：/direct 零回程被关闭 → 同请求改走落点并重放已发字节；
  5. 端到端驱动 handle()：/direct 建连即 TargetRejected → 同请求改走落点成功。
"""
from __future__ import annotations

import asyncio
import json
import sys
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


class FakeWriter:
    """够 handle() 用的假 StreamWriter：记录写入、drain/close 可等待。"""

    def __init__(self, sockname=("127.0.0.1", 18888)):
        self.data = bytearray()
        self.closed = False
        self._sockname = sockname

    def write(self, b) -> None:
        self.data += b

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    def get_extra_info(self, name, default=None):
        if name == "peername":
            return ("127.0.0.1", 50000)
        if name == "sockname":
            return self._sockname
        return default


def _decode_client_frames(data: bytes) -> list[tuple[int, bytes]]:
    """把客户端掩码帧解回 (opcode, payload)，用于断言重放内容。"""
    import ws
    out = []
    i = 0
    n = len(data)
    while i + 2 <= n:
        b1, b2 = data[i], data[i + 1]
        op = b1 & 0x0F
        masked = bool(b2 & 0x80)
        ln = b2 & 0x7F
        i += 2
        if ln == 126:
            ln = int.from_bytes(data[i:i + 2], "big")
            i += 2
        elif ln == 127:
            ln = int.from_bytes(data[i:i + 8], "big")
            i += 8
        key = data[i:i + 4] if masked else b""
        if masked:
            i += 4
        payload = data[i:i + ln]
        i += ln
        if masked:
            payload = ws._xor(payload, key)
        out.append((op, payload))
    return out


CH = b"\x16\x03\x01\x00\x30" + bytes(range(0x30))      # 一条合法的 TLS ClientHello 记录
HTTP_RESP = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


class _Env:
    """保存 / 复原 handle() 依赖的模块级全局。"""

    SAVED_ATTRS = [
        "UPSTREAM", "UPSTREAM_L2", "TOKEN", "LANDINGS", "LANDING_LABELS",
        "LANDING_PRIMARY", "LANDING_MODE", "LANDING_OFF", "PROXYIP_ON",
        "LANDING_COOL_UNTIL", "L2_SUPPORTED", "L2_HOSTS", "L2_DENY", "POLICY",
        "STRICT_EGRESS", "BYPASS_CN", "GEO_CN", "PIPELINE_CONNECT", "STALL_RETRY",
        "HEDGE_AFTER", "AUTO_MODE", "ACTIVE_IP", "MUX_ENABLED", "_POOL",
        "PROXY_ALLOW", "PROXY_ALLOW_ON", "CIPHER", "FIRST_BYTE_TIMEOUT",
        "open_tunnel", "_target_is_cf", "ecat_traffic", "route_rules",
        "ACTIVE_REQ_ATTR",
    ]

    def __init__(self, tc):
        self.tc = tc
        self.saved = {}
        self.saved_leg_url = dict(tc._LEG_URL)
        self.saved_leg_kind = dict(tc._LEG_KIND)
        self.saved_penalty = {k: list(v) for k, v in tc._L2_PENALTY.items()}
        self.saved_race_seen = dict(tc._ROUTE_RACE_SEEN)
        for a in self.SAVED_ATTRS:
            if a == "ACTIVE_REQ_ATTR":
                continue
            if hasattr(tc, a):
                v = getattr(tc, a)
                self.saved[a] = list(v) if isinstance(v, list) else v

    def __enter__(self):
        tc = self.tc
        tc.UPSTREAM = "ws://land.test/tunnel2"
        tc.UPSTREAM_L2 = "ws://land.test/direct"
        tc.TOKEN = "test-token"
        tc.LANDINGS[:] = ["https://land.test/health"]
        tc.LANDING_LABELS[:] = []
        tc.LANDING_PRIMARY = 0
        tc.LANDING_MODE = "auto"
        tc.LANDING_OFF = False
        tc.PROXYIP_ON = False
        tc.LANDING_COOL_UNTIL = 0.0
        tc.L2_SUPPORTED = True
        tc.L2_HOSTS = []
        tc.L2_DENY = []
        tc.POLICY = None
        tc.STRICT_EGRESS = True
        tc.BYPASS_CN = False
        tc.GEO_CN = False
        tc.PIPELINE_CONNECT = True
        tc.STALL_RETRY = True
        tc.HEDGE_AFTER = 0.0
        tc.AUTO_MODE = False
        tc.ACTIVE_IP = None
        tc.MUX_ENABLED = False
        tc._POOL = None
        tc.PROXY_ALLOW = []
        tc.PROXY_ALLOW_ON = False
        tc.CIPHER = None
        tc.FIRST_BYTE_TIMEOUT = 3.0
        if hasattr(tc, "ecat_traffic"):
            tc.ecat_traffic = None
        tc._LEG_URL.clear()
        tc._LEG_KIND.clear()
        tc._L2_PENALTY.clear()
        tc._ROUTE_RACE_SEEN.clear()

        async def _not_cf(host, port):
            return False

        tc._target_is_cf = _not_cf
        return self

    def __exit__(self, *exc):
        tc = self.tc
        for a, v in self.saved.items():
            setattr(tc, a, v)
        tc._LEG_URL.clear()
        tc._LEG_URL.update(self.saved_leg_url)
        tc._LEG_KIND.clear()
        tc._LEG_KIND.update(self.saved_leg_kind)
        tc._L2_PENALTY.clear()
        tc._L2_PENALTY.update(self.saved_penalty)
        tc._ROUTE_RACE_SEEN.clear()
        tc._ROUTE_RACE_SEEN.update(self.saved_race_seen)
        return False


def _ws_ack_reader(extra_frames: bytes = b"") -> asyncio.StreamReader:
    """假 open_tunnel 返回的已建连 WS 读取端。

    真实 open_tunnel 在返回前已把 conn/ack 交换读完，所以这里从「ack 之后」
    的帧开始喂（ack 不能留在流里，否则会被数据面当成回程数据写给浏览器）。
    """
    r = asyncio.StreamReader()
    if extra_frames:
        r.feed_data(extra_frames)
    r.feed_eof()
    return r


def test_open_landing_route() -> None:
    print("== 1. 降级入口强制落点，不被 _LEG_URL 的 /direct 带偏 ==")
    import tunnel_client as tc
    with _Env(tc):
        captured = []

        async def fake_open(upstream, token, host, port, ip=None):
            captured.append(upstream)
            raise RuntimeError("stop-here")

        tc.open_tunnel = fake_open
        tc._LEG_URL["u.example"] = "ws://land.test/direct"
        tc._LEG_KIND["u.example"] = "edge"
        try:
            asyncio.run(tc._open_landing_route("u.example", 443))
        except Exception:
            pass
        check("_open_landing_route 拨的是落点入口",
              bool(captured) and all("tunnel2" in u for u in captured),
              str(captured))
        check("没有一次拨回 /direct", not any(u.rstrip("/").endswith("/direct") for u in captured))


def test_ws_close_reason() -> None:
    print("== 2. ws_to_tcp 区分 target closed / down-eof 与普通 EOF ==")
    import tunnel_client as tc
    import ws

    async def run(frames: bytes) -> str:
        r = asyncio.StreamReader()
        r.feed_data(frames)
        r.feed_eof()
        w = FakeWriter()
        return await tc.ws_to_tcp(r, w, first_timeout=2.0, label="t:443")

    for payload, want in ((b"\x03\xf2target closed", "closed"),
                          (b"\x03\xf2down-eof", "closed"),
                          (b"target_silent", "stall"),
                          (b"", "eof")):
        r = asyncio.run(run(ws.encode_frame(payload, ws.OP_CLOSE, mask=False)))
        check(f"OP_CLOSE {payload!r} -> {want}", r == want, r)


def test_penalty_applies_to_plain_host() -> None:
    print("== 3. 进程内惩罚对无白名单的普通目标生效 ==")
    import tunnel_client as tc
    with _Env(tc):
        host = "plain-penalty.example"
        tc._L2_PENALTY[host] = [0, time.monotonic() + 100.0]
        got = asyncio.run(tc._decide_edge_route_base(host, 443))
        check("被惩罚的普通目标不再先试 /direct", got is False, str(got))
        tc._L2_PENALTY.pop(host, None)
        check("未惩罚时回到默认先试 /direct",
              asyncio.run(tc._decide_edge_route_base(host, 443)) is True)


def _drive_handle(tc, host: str, fake_open) -> FakeWriter:
    """跑一次 CONNECT + 管线化首包，返回浏览器侧 writer。"""
    tc.open_tunnel = fake_open

    async def go():
        br = asyncio.StreamReader()
        br.feed_data(
            f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode()
            + CH)
        bw = FakeWriter()
        await asyncio.wait_for(tc.handle(br, bw), timeout=8.0)
        return bw

    return asyncio.run(go())


def test_handle_fallback_from_l2_zero_bytes() -> None:
    print("== 4. 端到端：/direct ack 成功但零回程被关 → 同请求改走落点并重放 ==")
    import tunnel_client as tc
    import ws
    with _Env(tc):
        host = "zero-byte.example"
        calls = []
        writers = {}

        async def fake_open(upstream, token, h, port, ip=None):
            calls.append(upstream)
            w = FakeWriter()
            if upstream.endswith("/direct"):
                frames = ws.encode_frame(b"\x03\xf2target closed", ws.OP_CLOSE, mask=False)
                return _ws_ack_reader(frames), w
            writers["landing"] = w
            # 落点：回一段 HTTP 响应后正常关闭
            frames = (ws.encode_frame(HTTP_RESP, ws.OP_BIN, mask=False)
                      + ws.encode_frame(b"", ws.OP_CLOSE, mask=False))
            return _ws_ack_reader(frames), w

        bw = _drive_handle(tc, host, fake_open)
        body = bytes(bw.data)
        check("请求最终成功（200 响应体到达浏览器）",
              HTTP_RESP in body, repr(body[:80]))
        check("先试 /direct、失败后改拨落点（tunnel2）",
              len(calls) >= 2 and calls[0].endswith("/direct")
              and "tunnel2" in calls[-1], str(calls))
        check("降级后路由表改写为落点",
              tc._LEG_KIND.get(host) == "landing"
              and "tunnel2" in (tc._LEG_URL.get(host) or ""),
              f"kind={tc._LEG_KIND.get(host)} url={tc._LEG_URL.get(host)}")
        check("记入进程内 /direct 惩罚", host in tc._L2_PENALTY,
              str(tc._L2_PENALTY))
        lw = writers.get("landing")
        replayed = _decode_client_frames(bytes(lw.data)) if lw is not None else []
        check("落到落点后完整重放了 ClientHello",
              any(op == ws.OP_BIN and payload == CH for op, payload in replayed),
              f"frames={[(op, len(p)) for op, p in replayed]}")
        check("浏览器侧只收到一次 200 Connection Established",
              body.count(b"HTTP/1.1 200 Connection Established") == 1, repr(body[:80]))


def test_handle_fallback_from_l2_reject() -> None:
    print("== 5. 端到端：/direct 建连被拒 → 同请求改走落点成功 ==")
    import tunnel_client as tc
    import ws
    with _Env(tc):
        host = "reject-l2.example"
        calls = []

        async def fake_open(upstream, token, h, port, ip=None):
            calls.append(upstream)
            if upstream.endswith("/direct"):
                raise tc.TargetRejected("cannot connect to the specified address")
            frames = (ws.encode_frame(HTTP_RESP, ws.OP_BIN, mask=False)
                      + ws.encode_frame(b"", ws.OP_CLOSE, mask=False))
            return _ws_ack_reader(frames), FakeWriter()

        bw = _drive_handle(tc, host, fake_open)
        body = bytes(bw.data)
        check("降级落点后请求成功", HTTP_RESP in body, repr(body[:120]))
        check("落点请求确实用了落点入口",
              any("tunnel2" in u for u in calls), str(calls))
        check("入口表已改写为落点",
              tc._LEG_KIND.get(host) == "landing"
              and "tunnel2" in (tc._LEG_URL.get(host) or ""),
              f"kind={tc._LEG_KIND.get(host)} url={tc._LEG_URL.get(host)}")


def test_sources() -> None:
    print("== 6. 源码约束 ==")
    src = (CLIENT / "tunnel_client.py").read_text(encoding="utf-8")
    check("数据面存在自连零回程降级分支",
          "自连 {why_txt}且零回程" in src)
    check("降级统一走 _open_l3（落点不可用即改公用反代）",
          "async def _open_l3(" in src and "await _open_l3()" in src
          and "本次立即改走公用反代" in src)
    check("兜底入口按实际腿写入 _LEG_KIND/_LEG_URL（landing / proxy）",
          '_LEG_KIND[host] = "proxy"\n                _LEG_URL[host] = purl' in src
          and '_LEG_KIND[host] = "landing"\n            _LEG_URL[host] = lurl' in src)
    check("_open_with_failover 支持显式 url",
          "async def _open_with_failover(host: str, port: int, force_new_edge: bool = False,\n"
          "                             url: str | None = None):" in src)
    check("_open_once 支持显式 url",
          "async def _open_once(host: str, port: int, allow_pool: bool = True,\n"
          "                     url: str | None = None):" in src)
    check("普通目标也检查 _l2_penalized",
          "if _l2_penalized(host):\n        return False" in src)
    check("落点路径握手全失败时边缘判活退回 /direct",
          'if ACTIVE_IP is None and candidates and "/direct" not in path.split("?")[0]:' in src
          and "落点路径 {_old_path} 握手失败" in src
          and "UPSTREAM_PATH = path = _l2_probe" in src)


def main() -> int:
    test_open_landing_route()
    test_ws_close_reason()
    test_penalty_applies_to_plain_host()
    test_handle_fallback_from_l2_zero_bytes()
    test_handle_fallback_from_l2_reject()
    test_sources()
    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
