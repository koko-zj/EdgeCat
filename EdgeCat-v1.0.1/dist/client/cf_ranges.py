# -*- coding: utf-8 -*-
"""Cloudflare 自有 IP 段判定。

为什么需要：Worker 的 `connect()` 明确禁止连 Cloudflare 自己的 IP 段
（官方文档 Considerations 第 1 条：Outbound TCP sockets to Cloudflare IP ranges
are blocked）。目标站若托管在 CF 上，走 /direct 必然失败，白花一个 RTT 和一次
connect()。所以在决定"走 /direct 还是走落点"之前，先判一下目标 IP 归属。

判定依据是 **IP 而不是域名**：同一个域名在不同地区可能解析到不同机房，
按域名硬编码名单既有漏（新站）又有误（搬走后名单过期）。

数据来源：https://www.cloudflare.com/ips-v4 与 /ips-v6（2026-12 版）。
CF 偶尔增段，规律是**只增不减**，所以这份列表过期的最坏后果是"漏判"——
漏判的站会先试一次 /direct 再降级，多花约一个 RTT，不影响正确性。
"""
from __future__ import annotations

import ipaddress

IPV4 = (
    # Cloudflare 公共 DNS。不在官方 ips-v4 列表里，但同样属于 CF 自有网络，
    # 连它会被「TCP Loop detected」或直接拒绝，所以一并算进来。
    "1.1.1.1/32",
    "1.0.0.1/32",
    # 2026-12-04：Render 的 dashboard 前置在 cdn.cloudflare.net（216.24.57.x），
    # 这段**不在官方 ips-v4 白名单**里，但 whois 归属 Cloudflare，
    # Worker 的 connect() 连它会被平台拒绝（proxy request failed）。
    # 官方列表是「给客户配防火墙」用的边缘段，不等于 CF 的全部地址空间，
    # 所以除了这里补段，客户端还有一道「按错误特征识别」的兜底。
    "216.24.57.0/24",
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
)

IPV6 = (
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
)

_NETS = tuple(ipaddress.ip_network(n) for n in IPV4 + IPV6)


def is_cf_ip(ip: str) -> bool:
    """该 IP 是否落在 Cloudflare 自有段内。非法输入一律 False（不抛异常）。"""
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    for net in _NETS:
        if addr.version == net.version and addr in net:
            return True
    return False


def any_cf(ips) -> bool:
    """任一 IP 命中即算 CF 托管。

    多线 CDN 常见「一部分记录在 CF、一部分不在」，此时按 CF 处理更保守：
    走 /direct 若碰上 CF 那条记录就会失败，降级成本高于直接走落点。
    """
    return any(is_cf_ip(ip) for ip in (ips or ()))
