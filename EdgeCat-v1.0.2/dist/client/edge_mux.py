# -*- coding: utf-8 -*-
"""边缘 mux：一条 WebSocket 承载多条 TCP 流（Worker `/direct?mux=1` 的客户端侧）。

v1.0.1 起：**已停用**。Worker 侧的 `/direct?mux=1` 多路复用分支已被移除，
`tunnel_client.py` 固定单流（`MUX_ENABLED = False`），本模块不再被调用。
保留它只为兼容旧配置、以及将来若重新启用边缘 mux 时有一份可用的客户端实现。

历史背景（为什么当初需要它）
--------------------------
单流 `/direct` 是「一条浏览器 TCP 连接 = 一条 WS = 一次 Worker 调用」。
一个网页通常开 10–40 条连接，于是 10–40 次调用，每次还要重付 TCP + WS + hello
（2–3 个 RTT）。把 N 条流塞进一条 WS 之后：调用次数 N → 1，新页面只需开一条流，
首字节少 1–2 个 RTT。

线格式
-----
16 字节头：magic/ver/type/flags/stream_id/payload_len。没有会话密钥、AAD、
序列号与重放防护——HTTPS 在隧道里本来就是端到端 TLS 密文，而每帧解一次 AES
会把免费版 10ms CPU 打满（这正是 v1.15.0 从数据面拿掉加密的原因）。
所以只有三件事：开流、搬字节、收尾。

背压
----
不做每流窗口。一条 WS 的发送队列就是所有流共享的管道，瓶颈只有一处，
用「写入队列积压量」当全局水位即可；真正的暂停发生在 Worker 侧
（`server.bufferedAmount` 超过水位就停读 socket），客户端这边只需要不把
tcp_reader 读爆——`drain()` 里等 WS 写缓冲回落，背压会自然传回浏览器。
"""
from __future__ import annotations

import asyncio
import json
import struct
import time

import aesgcm
import ws

MAGIC = b"EGMX"
VERSION = 2
HEADER = struct.Struct("!4sBBHII")
# 发方向的切片大小：Worker 的 muxParse 也按 64 KiB 校验，两边必须一致。
MAX_PAYLOAD = 64 * 1024
# 收方向的单帧上限：**不能等于 MAX_PAYLOAD**。
# 原先 decode_frame 用 64 KiB 卡收帧，而 ws 层允许 1 MiB；Worker 读 socket 的
# chunk 一旦超过 64 KiB，客户端就会判定「帧格式错误」并把整条 mux 断开——
# 症状是跑一会儿就重建连接，日志里只能看到「mux 已建立」反复出现。
# 现在与 ws.MAX_FRAME_SIZE 对齐，Worker 侧另外保证发送切片（双保险）。
MAX_FRAME_PAYLOAD = ws.MAX_FRAME_SIZE

T_OPEN, T_DATA, T_FIN, T_RST, T_PING, T_PONG = 1, 2, 3, 4, 5, 6

# v10：单流接收队列的水位（按帧数）。帧最大 64 KiB，128 帧 ≈ 8 MiB 上限。
# 为什么需要：`_read_loop` 收到 T_DATA 就 put_nowait，本身不等 drain；而下游
# `mux_pump_down` 是逐块 `tcp_writer.drain()`，浏览器读得慢时背压只停在下游，
# 队列会一直涨 —— 这是这份代码里唯一没有上限的缓冲。
# 不能改成"队列满了就阻塞读循环"：一条 WS 上所有流共用这个读循环，
# 阻塞 = 全站 HOL 阻塞。所以选择"牺牲这一条流"：回 RST 让 Worker 停发，
# 本地泵收到 StreamError 结束，浏览器重试即可。与 Worker 侧 24 MiB 待发
# 水位断连接的取舍一致 —— 宁可断一条连接，不让进程吃光内存。
QUEUE_MAX_CHUNKS = 128

_OPENED = object()          # 流建立哨兵，与「数据」和「EOF(None)」区分开


class StreamError(ConnectionError):
    """Worker 明确拒绝（目标连不上、流数超限等）。"""


class Frame:
    __slots__ = ("type", "sid", "payload")

    def __init__(self, type_: int, sid: int, payload: bytes) -> None:
        self.type = type_
        self.sid = sid
        self.payload = payload


def encode_frame(type_: int, sid: int, payload: bytes = b"") -> bytes:
    return HEADER.pack(MAGIC, VERSION, type_, 0, sid, len(payload)) + payload


def decode_frame(data: bytes) -> Frame | None:
    if len(data) < HEADER.size:
        return None
    magic, ver, type_, _flags, sid, n = HEADER.unpack_from(data, 0)
    if magic != MAGIC or ver != VERSION or n > MAX_FRAME_PAYLOAD:
        return None
    if HEADER.size + n > len(data):
        return None
    return Frame(type_, sid, data[HEADER.size:HEADER.size + n])


def encode_open(host: str, port: int) -> bytes:
    h = host.encode("idna") if host.isascii() is False else host.encode("ascii")
    return struct.pack("!H", len(h)) + h + struct.pack("!H", port)


class MuxStream:
    """一条逻辑流：`read()` 拿裸字节，`write()` 发裸字节。"""

    def __init__(self, mux: "EdgeMux", sid: int, queue: asyncio.Queue) -> None:
        self.mux = mux
        self.sid = sid
        self._q = queue
        self.closed = False
        self.sent = 0
        self.recv = 0

    async def read(self) -> bytes:
        item = await self._q.get()
        if item is None:
            return b""                       # EOF
        if isinstance(item, BaseException):
            raise item
        self.recv += len(item)
        return item

    def write(self, data: bytes) -> None:
        if self.closed:
            return
        self.sent += len(data)
        for off in range(0, len(data), MAX_PAYLOAD):
            self.mux.send(T_DATA, self.sid, data[off:off + MAX_PAYLOAD])

    async def drain(self) -> None:
        await self.mux.drain()

    def finish(self) -> None:
        """浏览器侧结束了：发 FIN，让 Worker 关掉目标 socket（半关闭语义）。"""
        if self.closed:
            return
        self.closed = True
        self.mux.send(T_FIN, self.sid, b"")
        self.mux.streams.pop(self.sid, None)


class EdgeMux:
    def __init__(self, reader, writer, label: str = "") -> None:
        self.reader = reader
        self.writer = writer
        self.label = label
        self.streams: dict[int, asyncio.Queue] = {}
        self.next_sid = 1
        self.closed = False
        self.reason = ""
        self.streams_opened = 0
        # 实测用：记录收到过的最大 DATA 帧。用来判断 64 KiB 这条线到底有没有
        # 被撞过——有，说明 Worker 的发送切片是必要的；没有，说明是别的原因。
        self.max_frame = 0
        self._last_rx = time.monotonic()
        self._task = asyncio.create_task(self._read_loop())
        self._ping = asyncio.create_task(self._ping_loop())

    async def _ping_loop(self) -> None:
        """空闲保活。

        一条 mux 连接可能挂着几分钟没有任何流；中间设备（NAT、CF 边缘）对
        长时间静默的 WS 有回收倾向，一旦被回收，下次开流会先撞一次超时。
        45 秒一次 PING 的成本可以忽略，换来的是"随时开流都是热的"。
        """
        try:
            while not self.closed:
                await asyncio.sleep(45)
                if self.closed:
                    return
                self.send(T_PING, 0, b"")
                await self.writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 保活失败通常意味着连接已死，交给 read_loop 收尾
            return

    # ---------------- 收发 ----------------
    def send(self, type_: int, sid: int, payload: bytes = b"") -> None:
        if self.closed:
            raise StreamError(self.reason or "mux 已关闭")
        self.writer.write(ws.encode_frame(encode_frame(type_, sid, payload),
                                          ws.OP_BIN, mask=True))

    async def drain(self) -> None:
        if not self.closed:
            await self.writer.drain()

    def _dispatch(self, f: Frame) -> None:
        q = self.streams.get(f.sid)
        if q is None:
            return
        if f.type == T_DATA:
            if f.payload:
                self._last_rx = time.monotonic()
                # 见 QUEUE_MAX_CHUNKS 的注释：这里只掐断这一条流，不阻塞读循环。
                if q.qsize() >= QUEUE_MAX_CHUNKS:
                    self.streams.pop(f.sid, None)
                    q.put_nowait(StreamError("接收缓冲溢出（下游读不动，已重置该流）"))
                    try:
                        self.send(T_RST, f.sid, b"client queue overflow")
                    except Exception:
                        pass
                    print(f"[tunnel] mux 流 {f.sid} 接收队列超过 "
                          f"{QUEUE_MAX_CHUNKS} 帧，已重置（下游读得比 Worker 发得慢）",
                          flush=True)
                    return
                q.put_nowait(f.payload)
        elif f.type == T_OPEN:
            q.put_nowait(_OPENED)
        elif f.type == T_FIN:
            self.streams.pop(f.sid, None)
            q.put_nowait(None)
        elif f.type == T_RST:
            self.streams.pop(f.sid, None)
            msg = f.payload.decode("utf-8", "replace") or "目标拒绝连接"
            q.put_nowait(StreamError(msg))

    async def _read_loop(self) -> None:
        try:
            while not self.closed:
                opcode, payload = await ws.read_frame(self.reader)
                if opcode == ws.OP_CLOSE:
                    self.reason = "服务端关闭"
                    break
                if opcode == ws.OP_PING:
                    self.writer.write(ws.encode_frame(payload, ws.OP_PONG, mask=True))
                    continue
                if opcode != ws.OP_BIN:
                    continue
                f = decode_frame(payload)
                if f is None:
                    self.reason = f"帧格式错误（{len(payload)} 字节）"
                    break
                n = len(f.payload)
                if n > self.max_frame:
                    self.max_frame = n
                self._dispatch(f)
        except asyncio.CancelledError:
            self.reason = "已取消"
            raise
        except Exception as exc:
            self.reason = f"{type(exc).__name__}: {exc}"
        finally:
            self.closed = True
            # 断开原因必须留痕：否则只能从「mux 已建立」反复出现推断出问题，
            # 却看不到是谁断的（服务端 close / 帧解析失败 / WS 层异常）。
            if self.reason and self.reason != "已取消":
                print(f"[tunnel] mux 断开：{self.reason}"
                      f"（累计 {self.streams_opened} 条流）", flush=True)
            self._fail_all(self.reason or "连接已断开")

    def _fail_all(self, why: str) -> None:
        for sid, q in list(self.streams.items()):
            q.put_nowait(StreamError(why))
        self.streams.clear()

    # ---------------- 流 ----------------
    async def open_stream(self, host: str, port: int,
                          timeout: float = 15.0) -> MuxStream:
        """开一条流并等 Worker 确认 `connect()` 真的成功。

        必须等这个确认：`/direct` 的失败（目标在 CF 网段、DNS 不存在）只会出现在
        这一步，早一点返回会让上层以为隧道通了，然后把首字节超时误判成"边缘卡了"。
        """
        if self.closed:
            raise StreamError(self.reason or "mux 已关闭")
        sid = self.next_sid
        self.next_sid += 1
        q: asyncio.Queue = asyncio.Queue()
        self.streams[sid] = q
        try:
            self.send(T_OPEN, sid, encode_open(host, port))
            await self.writer.drain()
            ev = await asyncio.wait_for(q.get(), timeout)
        except BaseException:
            self.streams.pop(sid, None)
            raise
        if isinstance(ev, BaseException):
            raise ev
        if ev is not _OPENED:
            self.streams.pop(sid, None)
            raise StreamError("流建立响应异常")
        self.streams_opened += 1
        if self.streams_opened % 10 == 0:
            print(f"[tunnel] mux 累计承载 {self.streams_opened} 条流"
                  f"（当前在途 {len(self.streams)}，一条 WS，"
                  f"最大帧 {self.max_frame // 1024} KiB）", flush=True)
        return MuxStream(self, sid, q)

    # ---------------- 生命周期 ----------------
    def alive(self) -> bool:
        return not self.closed and not self._task.done()

    async def close(self) -> None:
        self.closed = True
        for t in (self._task, self._ping):
            if not t.done():
                t.cancel()
        for t in (self._task, self._ping):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        try:
            self.writer.close()
        except Exception:
            pass

    def stats(self) -> str:
        return (f"流 {self.streams_opened} 条，在途 {len(self.streams)}，"
                f"空闲 {time.monotonic() - self._last_rx:.0f}s")


async def connect_mux(upstream: str, token: str, open_ws,
                      timeout: float = 10.0) -> EdgeMux:
    """建立一条 mux 连接：WS 握手 → 加密 hello → 等 ack。

    hello 是这条连接上**唯一**的加密帧。能解开即证明持有令牌（等同于鉴权），
    之后全部明文——理由见模块开头。
    """
    reader, writer = await asyncio.wait_for(open_ws(upstream), timeout=timeout)
    cipher = aesgcm.make_cipher(token)
    try:
        hello = json.dumps({"t": "mux", "v": 1}).encode()
        writer.write(ws.encode_frame(cipher.seal(hello), ws.OP_BIN, mask=True))
        await writer.drain()
        opcode, payload = await asyncio.wait_for(ws.read_frame(reader), timeout=timeout)
        if opcode == ws.OP_CLOSE:
            raise StreamError("mux 握手被拒绝（令牌不匹配或 Worker 不支持）")
        ack = json.loads(cipher.unseal(payload).decode())
        if ack.get("t") != "ok":
            raise StreamError(f"mux 握手失败：{ack}")
    except BaseException:
        try:
            writer.close()
        except Exception:
            pass
        raise
    return EdgeMux(reader, writer, label=upstream)
