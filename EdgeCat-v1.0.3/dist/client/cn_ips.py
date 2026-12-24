# -*- coding: utf-8 -*-
"""国内 IP 段判定 —— 「策略代理」的第二层分流依据

为什么需要它（实测驱动）：
    只靠 cn_domains.py 的静态后缀表分流是不够的。表里约 200 条域名，
    国内站点用 .com 的、以及没被收录的，一律进了隧道。实测：
        www.58.com     经隧道 4.99s / 直连 0.13s
        sspai.com      经隧道 9.11s / 直连 0.57s
    逐个往表里加域名是打地鼠，改成「按目标 IP 归属判定」才收敛。

数据来源：
    chnroutes2（misakaio/chnroutes2）由 BGP 路由表推导并聚合，
    当前 3882 条 IPv4 前缀，随文件 cn_routes.txt 一起分发，运行期不联网。
    IPv4-only 是刻意的：表里没有 IPv6 段，IPv6 目标一律按「不命中」处理，
    回退走隧道——宁可慢，不可判错。

匹配方式：
    前缀已聚合且有序，加载时展开为 (start, end) 两个整型数组，
    查询用二分，单次判定 O(log n)，无需为每条连接遍历。

失败时的行为：
    cn_routes.txt 缺失或解析失败时 is_cn_ip() 恒返回 False，
    即退化为「只按域名表分流」，与引入本模块之前完全一致，不会更差。
"""

from __future__ import annotations

import bisect
import ipaddress
import os
import threading

# 排序后的前缀区间。两个数组等长且按下标对应，便于二分。
_starts: list[int] = []
_ends: list[int] = []
_loaded = False
_lock = threading.Lock()


def _load() -> int:
    """解析 cn_routes.txt，返回载入的前缀数（失败返回 0）"""
    global _loaded
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cn_routes.txt")
    pairs: list[tuple[int, int]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                try:
                    net = ipaddress.ip_network(s, strict=False)
                except ValueError:
                    continue  # 脏行跳过，不因一行坏数据废掉整表
                if net.version != 4:
                    continue
                pairs.append((int(net.network_address), int(net.broadcast_address)))
    except OSError:
        _loaded = True
        return 0

    pairs.sort()
    _starts.extend(p[0] for p in pairs)
    _ends.extend(p[1] for p in pairs)
    _loaded = True
    return len(pairs)


def ensure_loaded() -> int:
    """幂等加载；并发首次调用只加载一次"""
    global _loaded
    if _loaded:
        return len(_starts)
    with _lock:
        if not _loaded:
            return _load()
    return len(_starts)


def is_cn_ip(ip: str) -> bool:
    """IP 字面量是否落在中国网段。

    只接受 IPv4 字面量；域名、IPv6、非法字符串一律返回 False，
    由调用方回退到隧道（判错成直连的代价是打不开，比变慢严重得多）。
    """
    if not _loaded:
        ensure_loaded()
    if not _starts:
        return False
    try:
        addr = ipaddress.ip_address(str(ip).strip().strip("[]"))
    except ValueError:
        return False
    if addr.version != 4:
        return False
    x = int(addr)
    i = bisect.bisect_right(_starts, x) - 1
    return i >= 0 and x <= _ends[i]


def size() -> int:
    """已载入的前缀条数（诊断用）"""
    if not _loaded:
        ensure_loaded()
    return len(_starts)
