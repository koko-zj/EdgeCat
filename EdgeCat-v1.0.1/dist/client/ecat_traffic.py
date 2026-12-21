# -*- coding: utf-8 -*-
"""实时流量采样 —— 代理进程记账、界面进程读账。

为什么需要一个文件
------------------
界面和代理是两个进程。界面要画「每秒进出多少字节」，只能由代理把读数交出来。
可选做法有三条：加一个本地统计端口（多一个攻击面、要鉴权）、走 stdout 日志
（会污染日志、还要解析字符串）、写一个小文件（零协议、零端口、坏掉不影响数据
通路）。这里选第三条：代理每秒把最近 10 分钟采样覆盖写入

    %LOCALAPPDATA%\\EdgeCat\\traffic.json

界面直接读这个文件。文件被删/写坏/版本对不上，界面只会显示「暂无数据」，
数据面一行代码都不会因此失败——这是刻意的：统计永远没有转发重要。

口径
----
只统计**客户端一侧**的字节，也就是用户真正感知的进出口：

    up   = 浏览器 -> 代理 方向
    down = 代理 -> 浏览器 方向

在 ``handle()`` 入口把 StreamReader/StreamWriter 各包一层计数代理得到，
上游（Worker/落点/目标站）的数据不回环计入，所以不会出现「上下行各翻倍」。

不做什么
--------
不落历史、不做聚合、不写日志。缓冲区 10 分钟滚动覆盖，进程退出即停止更新；
界面按最后一帧的时间戳判断数据是否新鲜。
"""

from __future__ import annotations

import json
import os
import time
from collections import deque

INTERVAL = 1.0          # 采样间隔（秒）
SAMPLE_MAX = 600        # 保留样本数：600 × 1s = 10 分钟
FILE_NAME = "traffic.json"


# ============================ 计数 ============================


class _Counter:
    """两个单调递增的字节数。只做 +=，不归零 —— 归零会让采样差分算成负数。"""

    __slots__ = ("up", "down")

    def __init__(self) -> None:
        self.up = 0
        self.down = 0


C = _Counter()


def add_up(n: int) -> None:
    if n > 0:
        C.up += int(n)


def add_down(n: int) -> None:
    if n > 0:
        C.down += int(n)


class CountedReader:
    """StreamReader 的计数外壳。除三个读方法外一律透传。"""

    __slots__ = ("_r",)

    def __init__(self, r) -> None:
        self._r = r

    def __getattr__(self, name):
        return getattr(self._r, name)

    async def read(self, n: int = -1) -> bytes:
        data = await self._r.read(n)
        if data:
            C.up += len(data)
        return data

    async def readuntil(self, separator: bytes = b"\n") -> bytes:
        data = await self._r.readuntil(separator)
        if data:
            C.up += len(data)
        return data

    async def readexactly(self, n: int) -> bytes:
        data = await self._r.readexactly(n)
        if data:
            C.up += len(data)
        return data


class CountedWriter:
    """StreamWriter 的计数外壳。写入先记账再透传，顺序无关正确性。"""

    __slots__ = ("_w",)

    def __init__(self, w) -> None:
        self._w = w

    def __getattr__(self, name):
        return getattr(self._w, name)

    def write(self, data) -> None:
        if data:
            C.down += len(data)
        self._w.write(data)

    def writelines(self, lines) -> None:
        for data in lines:
            self.write(data)


def instrument(reader, writer):
    """把一条客户端连接的读写包上计数。失败就原样返回 —— 绝不能因此断连。"""
    try:
        return CountedReader(reader), CountedWriter(writer)
    except Exception:       # noqa: BLE001
        return reader, writer


# ============================ 落盘 / 读取 ============================


def default_path() -> str:
    try:
        from ecat_cfg import user_dir
        return str(user_dir() / FILE_NAME)
    except Exception:       # noqa: BLE001  单文件分发时退回同目录
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), FILE_NAME)


def _dump(path: str, payload: dict) -> None:
    """原子覆盖：先写 .tmp 再 os.replace，界面永远读不到半个文件。"""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        pass


def load(path: str | None = None) -> dict | None:
    """读一帧采样。任何异常都返回 None（界面按「暂无数据」处理）。"""
    p = path or default_path()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        series = data.get("series")
        if not isinstance(series, list):
            return None
        data["series"] = series
        return data
    except (OSError, ValueError):
        return None


class Sampler:
    """每秒取一次差分，滚动保留最近 SAMPLE_MAX 条，并原子写盘。

    样本格式（容量优先，用数组不用对象）::

        [epoch_秒, 上行 B/s, 下行 B/s, 活跃连接数, 首包 p50 毫秒|null]
    """

    def __init__(self, path: str | None = None, active=None, latency=None,
                 interval: float = INTERVAL, keep: int = SAMPLE_MAX) -> None:
        self.path = path or default_path()
        self._active = active
        self._latency = latency
        self.interval = max(0.2, float(interval))
        self._buf: deque = deque(maxlen=max(10, int(keep)))
        self._writing = False

    def _snapshot(self, up_bps: float, down_bps: float) -> list:
        act = 0
        if self._active is not None:
            try:
                act = int(self._active())
            except Exception:       # noqa: BLE001
                act = 0
        lat = None
        if self._latency is not None:
            try:
                lat = self._latency()
                lat = None if lat is None else round(float(lat), 1)
            except Exception:       # noqa: BLE001
                lat = None
        return [round(time.time(), 1), int(up_bps), int(down_bps), act, lat]

    async def run(self) -> None:
        import asyncio

        loop = asyncio.get_running_loop()
        last_up, last_down = C.up, C.down
        t0 = time.monotonic()
        while True:
            await asyncio.sleep(self.interval)
            now_up, now_down = C.up, C.down
            t1 = time.monotonic()
            dt = max(1e-3, t1 - t0)
            t0 = t1
            # 计数器只增不减；万一被打回 0（重载模块等），差分按 0 处理
            up = max(0, now_up - last_up) / dt
            down = max(0, now_down - last_down) / dt
            last_up, last_down = now_up, now_down

            self._buf.append(self._snapshot(up, down))
            if self._writing:
                continue            # 上一次还没落完就跳过：宁可少一帧，不排队
            self._writing = True
            payload = {
                "v": 1,
                "pid": os.getpid(),
                "ts": time.time(),
                "interval": self.interval,
                "series": list(self._buf),
            }

            def _job(data=payload) -> None:
                try:
                    _dump(self.path, data)
                finally:
                    self._writing = False

            try:
                await loop.run_in_executor(None, _job)
            except Exception:       # noqa: BLE001
                self._writing = False
