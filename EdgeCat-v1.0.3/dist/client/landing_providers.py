# -*- coding: utf-8 -*-
"""落点平台档案：平台类型、默认保活间隔与唤醒方式（v1.0.3）。

为什么要有这个模块
------------------
落点不再只有 Render 一种。Cloady / ClawCloud Run / Oracle Always Free ARM
的休眠、暂停、额度与回收规则完全不同，继续用同一个 240s 保活去套既没必要
（Cloady 闲置 7 天才暂停，4 分钟一次一年多打十几万次请求）也不准确
（Cloady 暂停后 /health 永远等不到 200，只能人去面板按 Start；Oracle 虚拟机
永不休眠，但闲置 7 天可能被回收）。

本模块只放**纯数据与纯函数**（不 import 项目内任何模块，只用标准库），
客户端（tunnel_client）、界面（ecat_gui）、控制台（ecat_control）共用这一份
策略，避免三处各写一套数字后互相不一致。

配置写法（config.json 的 `landings`，兼容旧版纯字符串）：
    "landings": [
        "https://xxx.onrender.com/health",                       // 旧写法：自动识别
        {"health": "https://xxx.cloady.io/health",
         "kind": "cloady", "label": "Cloady 备用"},
        {"health": "https://xxx.clawcloudrun.com/health",
         "kind": "clawcloud", "keepalive": 1200},                 // 覆盖默认间隔
        {"health": "https://landing.example.com/health", "kind": "oracle"}
    ]

字段：
    health     必填。落点的 /health 健康检查地址。
    kind       可选。render / cloady / clawcloud / oracle / vps；留空或 "auto"
               按主机名自动识别（识别不了按 vps 处理）。
    label      可选。列表与「实时信息」里显示的短名称。
    keepalive  可选。覆盖该落点的保活间隔（秒），合法范围 30–604800。
"""

from __future__ import annotations

from urllib.parse import urlsplit

# 平台顺序 = 界面下拉/分段的展示顺序（Render 在前，它是既有默认落点）
KINDS = ("render", "cloady", "clawcloud", "oracle", "vps")

# 保活间隔允许的上下限（秒）。下限防止手滑写成 0 把平台打爆；上限 7 天。
MIN_KEEPALIVE = 30
MAX_KEEPALIVE = 604800

# 每个平台的策略。数字来自各平台 2026-12 的公开规则，改之前先看 docs/07、docs/08：
#   keepalive  平时多久探一次 /health（秒）
#   timeout    单次探测超时（秒）—— Render 休眠唤醒要 20–40s，故放宽到 45s
#   wake       探测失败/休眠时怎么把它弄醒：
#                http   —— 请求本身就会唤醒实例（Render）
#                manual —— 需要人去平台面板点「Start」（Cloady 闲置暂停）
#                quota  —— 额度用尽被停，充值或次月自动恢复（ClawCloud）
#                none   —— 本就不休眠；失败说明实例/域名/证书有问题（Oracle、VPS）
#   retry_min  首次失败后多久重试（秒），之后逐次翻倍
#   retry_max  单次重试间隔封顶（秒）
#   warn_after 连续失败几次后打印「该去平台做什么」的提示（0 = 不打专门提示）
#   hosts      自动识别用的主机名后缀（不含点，按后缀匹配）
PROVIDERS: dict[str, dict] = {
    "render": {
        "name": "Render 免费落点",
        "short": "Render",
        "keepalive": 240,
        "timeout": 45,
        "wake": "http",
        "retry_min": 30,
        "retry_max": 300,
        "warn_after": 0,
        "hosts": ("onrender.com",),
        "policy": "15 分钟无流量休眠，请求会自动唤醒（约 20–40 秒）。",
        "tip": "主落点首选。已有服务不要删除或重建；新建时被要求绑卡（402）属平台策略。",
    },
    "cloady": {
        "name": "Cloady",
        "short": "Cloady",
        # 7 天无流量才暂停 → 6 小时一次足够；4 次/天，一年约 1460 次请求，
        # 对「每月 100 万请求 / 10 GB 流量」的免费额度可忽略。
        "keepalive": 21600,
        "timeout": 20,
        "wake": "manual",
        "retry_min": 60,
        "retry_max": 1800,
        "warn_after": 2,
        "hosts": ("cloady.io",),
        "policy": "7 天无流量暂停，需在面板点 Start 恢复。",
        "tip": "不绑卡；每月 10 GB 流量，超限停到月底，别跑视频或大文件下载。",
    },
    "clawcloud": {
        "name": "ClawCloud Run",
        "short": "ClawCloud",
        # 平台不休眠，按月额度运行；15 分钟一次只是尽早发现额度耗尽/实例停止，
        # 流量可忽略（每次几百字节）。
        "keepalive": 900,
        "timeout": 20,
        "wake": "quota",
        "retry_min": 120,
        "retry_max": 1800,
        "warn_after": 3,
        "hosts": ("clawcloudrun.com",),
        "policy": "不休眠，按月额度运行；额度用完即暂停，次月或充值恢复。",
        "tip": "GitHub 账号满 180 天才有 $5/月；规格选 0.5 vCPU / 1 GB 约 $4/月。",
    },
    "oracle": {
        "name": "Oracle Always Free ARM",
        "short": "Oracle ARM",
        # 虚拟机永不休眠；5 分钟一次纯属探活（尽早发现实例停止/域名异常），
        # 也给 VM 一点稳定网络流量。
        "keepalive": 300,
        "timeout": 15,
        "wake": "none",
        "retry_min": 60,
        "retry_max": 900,
        "warn_after": 3,
        "hosts": ("oraclecloud.com", "oci.customer-oci.com"),
        "policy": "永不休眠；实例 7 天无足够负载可能被回收。",
        "tip": "需绑卡做 $1 预授权；直接跑 tunnel_server.py，用 systemd 和反代做 TLS。",
    },
    "vps": {
        "name": "VPS / 其它",
        "short": "VPS",
        "keepalive": 300,
        "timeout": 15,
        "wake": "none",
        "retry_min": 60,
        "retry_max": 900,
        "warn_after": 3,
        "hosts": (),
        "policy": "自己控制；默认每 5 分钟探一次 /health。",
        "tip": "独立 IPv4 才能避免出口漂移；需自备域名与 TLS 证书。",
    },
}

# 连续失败达到 warn_after 后，给用户的操作提示（一行，直接可执行）。
WAKE_HINTS: dict[str, str] = {
    "http": "休眠后下一次请求会自动唤醒（约 20–40 秒），不用手动操作。",
    "manual": "登录 Cloady 面板，在该应用上点 Start 恢复；探测失败不会改变落点判定。",
    "quota": "登录 ClawCloud 控制台看本月额度和实例状态；额度用完要到次月或充值恢复。",
    "none": "实例应常驻：检查虚拟机或容器是否在运行，以及域名解析、TLS 证书。",
}

# 平台级补充提示（warn_after 触发时跟在通用提示后面，讲清平台自己的坑）
KIND_TROUBLE: dict[str, str] = {
    "cloady": "（免费额度：10 GB 流量 / 100 万请求 / 4 CPU 小时，按月）",
    "clawcloud": "（0.5 vCPU + 1 GB 约 $4/月，额度用完即暂停）",
    "oracle": "（Oracle 不会休眠；失败多为实例被停止或证书问题）",
}


def resolve_kind(kind: str | None, health_url: str = "") -> str:
    """把配置里的 kind 落成一个确定平台：显式合法值优先，否则按主机名识别。"""
    k = str(kind or "").strip().lower()
    if k in PROVIDERS:
        return k
    return detect_kind(health_url)


def detect_kind(health_url: str) -> str:
    """按主机名猜测平台；猜不出按 vps（自定义/其它）处理。"""
    try:
        host = (urlsplit(str(health_url or "").strip()).hostname or "").lower()
    except ValueError:
        host = ""
    if not host:
        return "vps"
    for k in KINDS:
        if k == "vps":
            continue
        for suf in PROVIDERS[k].get("hosts", ()):
            if host == suf or host.endswith("." + suf):
                return k
    return "vps"


def _clamp_keepalive(value) -> int | None:
    """解析用户覆盖的保活秒数；非法或越界给 None（用平台默认）或夹到边界。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        n = int(f)
    except (TypeError, ValueError, OverflowError):
        return None
    if n <= 0:
        return None
    return max(MIN_KEEPALIVE, min(MAX_KEEPALIVE, n))


def profile(kind: str | None = "", health_url: str = "",
            keepalive=None) -> dict:
    """返回一个落点的最终策略 dict（平台默认 + 用户覆盖）。

    返回的是新 dict，调用方可以放心改；`resolved_kind` 是识别后的平台键，
    `keepalive` 是最终生效的保活间隔（秒），其余字段来自 PROVIDERS。
    """
    k = resolve_kind(kind, health_url)
    base = PROVIDERS[k]
    ka = _clamp_keepalive(keepalive)
    p = dict(base)
    p["kind"] = k
    p["resolved_kind"] = k
    p["keepalive"] = ka if ka is not None else int(base["keepalive"])
    p["keepalive_overridden"] = ka is not None
    return p


def wake_text(kind: str) -> str:
    k = resolve_kind(kind)
    return WAKE_HINTS.get(PROVIDERS[k].get("wake", "none"), WAKE_HINTS["none"])


def keepalive_text(seconds: float) -> str:
    """把秒数写成人能读的短文本（界面列表用）。"""
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if s < 60:
        return f"{int(s)} 秒"
    if s < 3600:
        m = s / 60.0
        return f"{int(m)} 分钟" if abs(m - int(m)) < 0.05 else f"{m:.1f} 分钟"
    if s < 86400:
        h = s / 3600.0
        return f"{int(h)} 小时" if abs(h - int(h)) < 0.05 else f"{h:.1f} 小时"
    d = s / 86400.0
    return f"{int(d)} 天" if abs(d - int(d)) < 0.05 else f"{d:.1f} 天"


def describe(kind: str | None = "", health_url: str = "", keepalive=None) -> str:
    """一行描述：`Cloady · 保活 6 小时 · 7 天无流量暂停`（提示/列表用）。"""
    p = profile(kind, health_url, keepalive)
    return f"{p['short']} · 保活 {keepalive_text(p['keepalive'])} · {p['policy']}"


def normalize_entry(item) -> dict | None:
    """把 config 里 landings 的一项规范成 dict；解析不出来返回 None。

    兼容三种历史写法：纯字符串、{"health": u, "label": l}、完整 dict。
    """
    if isinstance(item, str):
        u = item.strip()
        return {"health": u} if u else None
    if isinstance(item, dict):
        u = str(item.get("health") or item.get("url") or "").strip()
        if not u:
            return None
        out: dict = {"health": u}
        kind = str(item.get("kind") or "").strip().lower()
        if kind and kind != "auto":
            out["kind"] = kind
        lab = str(item.get("label") or "").strip()
        if lab:
            out["label"] = lab
        ka = _clamp_keepalive(item.get("keepalive"))
        if ka is not None:
            out["keepalive"] = ka
        return out
    return None
