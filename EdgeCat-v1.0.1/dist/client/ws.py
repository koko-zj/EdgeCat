# -*- coding: utf-8 -*-
"""极简 WebSocket 实现（仅覆盖本项目所需子集，零第三方依赖）

为什么不用 websockets 库：项目要求"不安装任何 VPN/代理产品"，
用纯标准库实现可以保证客户端只有一个 .py 文件，拷走就能跑。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BIN = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

# v1.13.3：单帧上限。项目的 CHUNK 是 16~64 KiB 级，1 MiB 留足余量；
# 对端声明一个超大长度时立刻拒绝，而不是让 readexactly() 一直等/一直分配。
# 同时作为「分片消息」拼合后的总长上限：一条消息可以由多帧组成，
# 但拼完之后仍然受这个上限约束，避免无限累积。
MAX_FRAME_SIZE = 1024 * 1024
_VALID_OPCODES = (OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG)


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def _xor(data: bytes, key: bytes) -> bytes:
    """按 4 字节循环异或；用整数位运算比逐字节快一个数量级。

    v1.13.3：整帧一次性转大整数在超大帧上会产生成倍的大对象开销，
    改为分块（8 KiB，4 的倍数）异或，语义完全一致但内存有上界。
    """
    if not data:
        return b""
    k = (key * (len(data) // 4 + 1))[: len(data)]
    if len(data) <= 8192:
        return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(len(data), "big")
    out = bytearray(len(data))
    for i in range(0, len(data), 8192):
        d, kk = data[i:i + 8192], k[i:i + 8192]
        out[i:i + 8192] = (int.from_bytes(d, "big") ^ int.from_bytes(kk, "big")).to_bytes(len(d), "big")
    return bytes(out)


def encode_frame(payload: bytes, opcode: int = OP_BIN, mask: bool = True) -> bytes:
    n = len(payload)
    head = bytearray([0x80 | opcode])
    mbit = 0x80 if mask else 0x00
    if n < 126:
        head.append(mbit | n)
    elif n < 65536:
        head.append(mbit | 126)
        head += struct.pack("!H", n)
    else:
        head.append(mbit | 127)
        head += struct.pack("!Q", n)
    if not mask:
        return bytes(head) + payload
    key = os.urandom(4)
    return bytes(head) + key + _xor(payload, key)


async def _read_one(reader: asyncio.StreamReader,
                    expect_masked: bool | None) -> tuple[bool, int, bytes]:
    """读一个物理帧，返回 (fin, opcode, payload)。"""
    b1 = (await reader.readexactly(1))[0]
    fin = bool(b1 & 0x80)
    if b1 & 0x70:
        raise ValueError("非法 RSV 位")
    opcode = b1 & 0x0F
    if opcode not in _VALID_OPCODES:
        raise ValueError(f"非法 opcode {opcode:#x}")
    b2 = (await reader.readexactly(1))[0]
    masked = bool(b2 & 0x80)
    if expect_masked is not None and masked != expect_masked:
        raise ValueError("帧掩码方向与角色不符")
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", await reader.readexactly(2))[0]
    elif n == 127:
        raw = await reader.readexactly(8)
        if raw[0] & 0x80:
            raise ValueError("非法 64 位帧长度")
        n = struct.unpack("!Q", raw)[0]
    if opcode >= 0x8 and n > 125:
        raise ValueError("控制帧超过 125 字节")
    if n > MAX_FRAME_SIZE:
        raise ValueError(f"帧长度 {n} 超过上限 {MAX_FRAME_SIZE}")
    key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(n) if n else b""
    if masked:
        payload = _xor(payload, key)
    return fin, opcode, payload


async def read_frame(reader: asyncio.StreamReader,
                     expect_masked: bool | None = None) -> tuple[int, bytes]:
    """返回 (opcode, payload)；连接结束时抛 IncompleteReadError。

    v1.13.3 加固（审核意见 S06 / 问题 7）：
      · 单帧长度上限，且 64 位长度最高位必须为 0
      · 校验 RSV 保留位、opcode 白名单
      · 控制帧必须 FIN=1 且 <=125 字节
      · expect_masked 显式指定角色方向：客户端收服务端帧应未掩码，
        WS 服务端收客户端帧必须掩码；None 表示沿用旧行为（不校验）

    v1.17.1：支持分片消息（RFC 6455 §5.4）。
      原实现对任何 FIN=0 的帧直接抛「不支持分片帧」，把一条合法消息当成协议
      错误——Cloudflare 边缘在转发大消息时可能分片，症状是 mux/隧道**整条连接
      静默断开**，而且看不出原因。现在按标准拼合：首帧（TEXT/BIN）建立消息，
      OP_CONT 续帧累积，直到 FIN=1 一次性返回 (首帧 opcode, 完整 payload)。
      控制帧允许插入在分片之间：此时先把已累积的部分暂存在 reader 上，返回
      控制帧交给调用方处理，下次调用继续拼（RFC 明确允许这种插入）。
    这些检查不改变合法帧格式，Worker 用标准 WebSocket API 发的帧全部合规。
    """
    stored = getattr(reader, "_ws_frag", None)
    if stored is None:
        msg_op: int | None = None
        parts: list[bytes] = []
        total = 0
    else:
        msg_op, parts, total = stored
        try:
            del reader._ws_frag
        except AttributeError:
            pass

    while True:
        fin, opcode, payload = await _read_one(reader, expect_masked)

        # 控制帧：本身就不可分片，且可以出现在分片消息中间
        if opcode >= 0x8:
            if not fin:
                raise ValueError("控制帧不可分片")
            if msg_op is not None:
                reader._ws_frag = (msg_op, parts, total)
            return opcode, payload

        if opcode == OP_CONT:
            if msg_op is None:
                raise ValueError("孤立 continuation 帧")
        else:
            if msg_op is not None:
                raise ValueError("上一条分片消息未结束就收到新数据帧")
            msg_op = opcode
            if fin:                       # 常见路径：单帧消息，不做任何拷贝
                return opcode, payload

        total += len(payload)
        if total > MAX_FRAME_SIZE:
            raise ValueError(f"分片消息总长超过上限 {MAX_FRAME_SIZE}")
        parts.append(payload)
        if fin:
            return msg_op, b"".join(parts)


async def read_http_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw.decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            break
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    return lines[0], headers


async def client_handshake(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    host_header: str,
    path: str = "/tunnel",
) -> None:
    """向对端发起 WS 握手，失败抛 ConnectionError"""
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    )
    writer.write(req.encode())
    await writer.drain()
    start, headers = await read_http_head(reader)
    # v1.13.3：原先只判 "101" in start，任意含 101 的状态行都会放行。
    parts = start.split(" ")
    if len(parts) < 2 or parts[0].upper() != "HTTP/1.1" or parts[1] != "101":
        raise ConnectionError(f"WS 握手失败: {start}")
    if headers.get("upgrade", "").lower() != "websocket":
        raise ConnectionError("WS 握手失败：缺少 Upgrade: websocket")
    if "upgrade" not in [x.strip().lower() for x in headers.get("connection", "").split(",")]:
        raise ConnectionError("WS 握手失败：缺少 Connection: Upgrade")
    if headers.get("sec-websocket-accept") != accept_key(key):
        raise ConnectionError("WS 握手校验失败（Accept 不匹配）")


async def server_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                           with_line: bool = False):
    """接受对端 WS 握手；非 WS 请求返回 False（调用方可回普通 HTTP）

    with_line=True 时返回 (ok, 请求行)，便于服务端按路径区分明文 / 加密模式。
    """
    try:
        start, headers = await read_http_head(reader)
    except Exception:
        return (False, "") if with_line else False
    # v1.13.3：补齐 RFC 6455 服务端侧的最低校验，避免非标准请求也被升级成隧道。
    if not start.upper().startswith("GET "):
        return (False, start) if with_line else False
    if headers.get("upgrade", "").lower() != "websocket":
        return (False, start) if with_line else False
    if "upgrade" not in [x.strip().lower() for x in headers.get("connection", "").split(",")]:
        return (False, start) if with_line else False
    if headers.get("sec-websocket-version", "") != "13":
        return (False, start) if with_line else False
    key = headers.get("sec-websocket-key", "")
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return (False, start) if with_line else False
    except Exception:
        return (False, start) if with_line else False
    writer.write(
        (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_key(key)}\r\n"
            "\r\n"
        ).encode()
    )
    await writer.drain()
    return (True, start) if with_line else True
