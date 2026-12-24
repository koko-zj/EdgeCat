# -*- coding: utf-8 -*-
"""本地代理客户端 v2 —— 不依赖任何 VPN 客户端，也不依赖 WARP

与 v1 的区别（这三点是"不开 WARP 也能用"的关键）：
    1. IP 直连：境内 DNS 对 *.workers.dev 有污染，解析得到的是假地址（Facebook 段）。
       本版绕开系统 DNS，直接连接内置的 Cloudflare 边缘 IP 池。
    2. 自动优选：Cloudflare 的 IP 在境内有部分被 QoS，启动时并发探测，
       选第一个 WebSocket 握手成功的 IP，并把结果缓存 24 小时。
    3. 明文 80 端口：境内对 443 的 SNI 做了阻断（同一 IP 换 SNI 即可握手，用本域名就失败），
       而 80 端口未被阻断。因此默认走 ws:// + 80。

  为什么浏览器只需要一个"HTTP 代理"：
      浏览器只认标准 HTTP 代理接口，把系统代理指向 127.0.0.1:18888 即可，
      全程不需要安装任何 VPN/代理产品，也不需要管理员权限。

用法：
    python tunnel_client.py --upstream ws://xxx.workers.dev/tunnel2 --auto-ip
    python tunnel_client.py --upstream ws://xxx.workers.dev/tunnel2 --connect-ip 172.67.216.88
    # 浏览器/curl 指向 http://127.0.0.1:18888
    # ws:// 走 80 端口是默认（国内网络抗 SNI 阻断）；wss:// 需绑自有域名。
"""

from __future__ import annotations

import time

# 进程启动时刻：必须紧跟上方的 future 导入，**先于标准库的其余导入**。
# 实测标准库（argparse/asyncio/ssl/subprocess…）加载占 0.38s，若把它记在这些
# import 之后，日志里的"进程启动后 X.Xs"就少算这一段——而这正是用户体感里
# "点了图标到能用"的一部分。只用于日志，不参与任何判断。见 README §6.10。
_PROC_T0 = time.monotonic()


def _process_age() -> float:
    """本进程已经活了多久（秒），用来报"启动耗时"。

    为什么不用 `time.monotonic() - _PROC_T0`：那个差值从**模块开始执行**算起，
    而 Windows 上 CreateProcess + 解释器初始化（site/sitecustomize 实测 0.27s，
    杀软扫描另计）发生在任何用户代码之前，实测差 0.6s 量级。用 GetProcessTimes
    拿系统记录的创建时刻，才是用户体感里"点了图标到能用"的那段时间。
    取不到就退回模块内计时（数字偏小，但不会崩）。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        # argtypes 必须显式声明：HANDLE 是 64 位，缺省按 c_int 转换会抛
        # "int too long to convert"，然后静默退回偏小的模块内计时（实测踩过）。
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(k32.GetCurrentProcess(),
                                   *[ctypes.byref(x) for x in times]):
            raise OSError("GetProcessTimes 失败")
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        # FILETIME 是 1601-01-01 起的 100ns 计数；11644473600 = 1970 之前的秒数
        return max(0.0, time.time() - (created / 1e7 - 11644473600))
    except Exception:
        return time.monotonic() - _PROC_T0

import argparse
import asyncio
import atexit
import contextvars
import ipaddress
import json
import os
import re
import socket
import ssl
import zlib
from urllib.parse import urlsplit

import aesgcm
import cf_ranges
import edge_mux
import cn_domains
import env_proxy
import ip_score
import landing_providers
import net_metrics
import proxy_lifecycle
import proxy_acl
# 实时流量采样（界面「总览」的曲线数据源）。纯本地记账 + 写一个小文件，
# 缺这个模块只影响界面，不影响转发 —— 因此允许缺失。
try:
    import ecat_traffic
except ImportError:              # pragma: no cover
    ecat_traffic = None
import route_policy
import route_rules
try:
    import static_policy
except ImportError as _exc:      # 单文件分发缺模块：白名单链路必需，直接拒绝启动
    raise SystemExit(f"[错误] 缺少 static_policy.py（白名单策略层），拒绝启动：{_exc}")
import cn_ips

import ws

# 控制台输出统一锁定 UTF-8：Windows 下 chcp 与 Python 默认编码常常不一致，
# 中文日志会出现乱码；输出被重定向到文件时还会因 locale 编码抛 UnicodeEncodeError。
import sys as _sys

for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 日志写入失败绝不能打断数据通路。
# 真实场景：用户关掉控制台窗口、输出重定向到已写满的磁盘、管道下游提前退出。
# 此时 print 会抛 BrokenPipeError / OSError；若该异常发生在连接处理函数里，
# 表现是「请求被静默丢弃」——客户端只看到连接被关（curl 显示 000），
# 而服务端日志一片安静，极难定位。实测正是这样丢掉了每个域名的首次请求。
# 处理：模块内覆盖内置 print，写入失败即永久停用日志，服务继续工作。
_builtin_print = print
_LOG_ENABLED = True


def print(*args, **kwargs):        # noqa: A001 —— 有意遮蔽内置 print
    """容错版 print：只影响日志，不影响业务"""
    global _LOG_ENABLED
    if not _LOG_ENABLED:
        return
    try:
        _builtin_print(*args, **kwargs)
    except Exception:
        _LOG_ENABLED = False

UPSTREAM = ""
TOKEN = ""
CHUNK = 2048

# 首字节看门狗：连接建立后若 N 秒内收不到任何数据帧，主动断开（0 = 关闭）
# 针对 Cloudflare 边缘偶发「WS 握手成功但不回字节」，把静默等待从 30 秒压到数秒级。
# 取 8 秒而非更短：该预算按 65%/35% 切给"首次"与"换边重试"，
# 8s 意味着首次有 5.2s 拿首字节——实测 api.github.com 这类站点经隧道首字节约 3-4s，
# 设成 4s 会让它每次都在 2.6s 被掐断，反而把能通的站判死（已复现）。
FIRST_BYTE_TIMEOUT = 8.0

# 首字节超时后是否换边缘重试（仅 TLS 握手阶段、零回程数据时允许）
STALL_RETRY = True
# 允许重放的握手字节上限；超过说明已进入应用数据阶段，不再重试
STALL_RETRY_CAP = 65536

# v1.13.3：本地写方向先结束（浏览器半关闭）时，给下行留的宽限秒数。
# 只在「服务器迟迟不回数据」时才生效，正常响应会立即让下行任务结束。
HALF_CLOSE_GRACE = 5.0

# v1.13.3：严格出口模式（默认关闭）。开启后禁止「默认直连探测」和
# 「隧道失败回落本机直连」，境外目标隧道失败直接给 502，不把本机 IP 交给目标。
# 这是可选加固，不改变普通模式的默认可用性（见审核意见处理说明）。
STRICT_EGRESS = False

# v1.13.4（SEC-08）：本代理没有访问认证，非回环监听必须显式授权。
# 默认 False 时遇到非回环 listen 直接拒绝启动（fail-closed）。
ALLOW_LAN_LISTEN = False

# v10：监听队列长度（backlog）。asyncio.start_server 的默认值是 100，
# 而一个首屏的 Chrome 就能并发拉起 30～60 条 CONNECT，加上后台标签页、
# 系统更新、IM 客户端的连接，瞬时并发很容易顶到 100 以上。队列一满，
# Windows 直接丢掉新的 SYN —— 浏览器表现为"第一次打开要转圈重试"，
# 而代理日志里连一条对应记录都不会有（请求根本没被 accept）。
# 512 只是内核里的一个队列长度，不占内存、不需要调优，纯兜底。
_LISTEN_BACKLOG = 512

# 应用层加密：非 None 时所有 WS 数据帧都用它 seal/unseal（v1.3，落点路径 /tunnel2）
CIPHER: aesgcm.Cipher | None = None

# v1.16.0：一条连接可以有自己的数据面加密方式。
# /direct（Worker 自连）只加密首帧 hello，之后是裸字节——Worker 解完 hello 就不再
# 碰数据，这正是它能把免费版 10ms CPU 留给转发的原因。用哨兵区分「未指定，用全局」
# 与「显式明文」，避免 None 被误当成"没传参数"。
_AUTO_CIPHER = object()


def _pick_cipher(c):
    """把哨兵换成全局 CIPHER；返回 None 表示这条连接的数据面不加密。"""
    return CIPHER if c is _AUTO_CIPHER else c


def _seal_with(c, data: bytes) -> bytes:
    c = _pick_cipher(c)
    return c.seal(data) if c is not None else data

# 未绑定目标的 WebSocket 预热池；0 = 关闭并完全走 v1.12 的一次性建连路径
POOL_SIZE = 4
_POOL: "WarmTunnelPool | None" = None

# 代理连接上游时使用的 IP（None 表示走系统 DNS，即 v1 行为）
ACTIVE_IP: str | None = None
# v1.18：当前边缘的落地机房（如 HKG / LHR）。用于阻止「跨大洲换边」——
# CF 的候选 IP 会落到不同机房，换到 LHR 会让每条连接多付 150-300ms。
ACTIVE_COLO = ""
# v1.18：跨机房换边被拦的次数。连续拦住 3 次说明「同机房候选已经全不可用」，
# 此时必须放行一次异地切换，否则 HKG 整体故障会变成永久不可用（比旧版更差）。
_CROSS_BLOCKED = 0

HERE = os.path.dirname(os.path.abspath(__file__))
IP_CACHE_FILE = os.path.join(HERE, ".ip_cache")

# 配置文件与备用令牌文件都放**本机用户数据目录**，不放在程序目录：
# 程序目录会被复制、打包、拷到别的电脑，令牌放在里面等于跟着走。
try:
    from ecat_cfg import cfg_path as _cfg_path, user_dir as _user_dir
    CONFIG_FILE = str(_cfg_path())
    TOKEN_FILE = str(_user_dir() / ".tunnel_token")
except ImportError:            # 单文件拷到别处调试时退回旧位置
    CONFIG_FILE = os.path.join(HERE, "config.json")
    TOKEN_FILE = os.path.join(HERE, ".tunnel_token")

# 同一目标反复失败只提示一次，避免浏览器后台重试刷屏
_WARNED: set[str] = set()
_DIRECT_SEEN: set[str] = set()
_WL_LOGGED: set[str] = set()   # v1.18：白名单命中日志去重（一个页面同域名几十条连接）

# 策略代理的客户端兜底：命中国内/内网规则时绕开隧道直接连
BYPASS_CN = False

# ---- 路由策略（默认直连 + 强制隧道名单 + 自动学习）----
# None 表示未启用，全部走旧逻辑（国内判定 -> 直连，其余 -> 隧道）。
# 由 config.json 的 route_policy 或 --route-policy learned 打开，
# 关掉只需把它置回 None / 传 legacy，属于"一行配置退回去"的通道。
POLICY = None
_POLICY_PROBE_TIMEOUT = 1.2     # 默认直连的建连上限：超过即认为直连走不通
# 1.8 -> 1.2：这是每个未学过的域名都要付一次的固定成本，而实测国内站建连
# 100–300ms、境外可达站也在 1s 内。超时调小省的是首屏，误判的代价只是走隧道。

# ---- v1.18：低延迟 / 高成功率开关（借鉴 edgetunnel 的机制，纯客户端实现）----
# pipeline：收到 CONNECT 立刻回 200，同时并行建隧道，浏览器首包先落在内存里。
# 省掉「建隧道完成 -> 才回 200 -> 浏览器才发 TLS」这一整个串行 RTT（实测 60-200ms）。
# 代价：隧道最终失败时已经回过 200，只能硬关连接（浏览器显示 ERR_EMPTY_RESPONSE），
# 无法再回 502 文本。因此只在「隧道/落点」路径启用；直连本来就快，不改。
PIPELINE_CONNECT = False

# race_dial：同一条请求同时向两个边缘 IP 拨号，先握手+hello 成功者胜。
# edgetunnel 的 TCP_CONCURRENT_DIAL=2 是同一个思路，但它做在 Worker 出站侧；
# 这里做在「本机 -> 边缘」侧，收益的是弱网下最容易失败的那一段。
#   off      ：只用当前边缘（v1.17.7 行为）
#   adaptive ：默认。首次访问某主域、或最近 60s 失败率 >= 10% 时启用（推荐）
#   always   ：每次都竞速（Worker 调用配额 ×2，只在排障时用）
RACE_DIAL = "adaptive"
_RACE_INFLIGHT = 0
_RACE_INFLIGHT_MAX = 3            # 同时竞速的连接数上限，防止首屏 30 条并发全部翻倍
_RACE_FAILS: list[float] = []
_RACE_OKS: list[float] = []
_RACE_WINDOW = 60.0
_RACE_MIN_SAMPLES = 5
_RACE_FAIL_RATE = 0.10
_RACE_SEEN: dict[str, float] = {}  # 已竞速成功的主域 -> 时间戳（用于「首次启用」）

# v1.0.1：本进程的监听端口（main 里赋值）。系统代理的 AutoConfigURL 指向
# http://127.0.0.1:<port>/edgecat.pac，handle() 收到该 GET 时用这个端口生成
# `PROXY 127.0.0.1:<port>; DIRECT`。0 表示尚未赋值（理论上不会命中）。
_LISTEN_PORT = 0

# v1.0.1：本地代理访问控制（客户端进程白名单）。
# 仅当 config.json 的 proxy_allow_on=true 且 proxy_allow 非空时生效：
# 名单外进程的连接在 handle() 入口直接回 403，防止被防火墙禁止出站的
# 软件借道 127.0.0.1:<port> 的本地代理绕出去。开关关闭（默认）时任何
# 本机程序都能使用本地代理，与旧版行为一致。
PROXY_ALLOW: list[str] = []
PROXY_ALLOW_ON = False
_SELF_EXE = ""
_ACL_LOGGED: dict[str, float] = {}
_ACL_LOG_INTERVAL = 60.0

# 按 IP 归属分流（域名表之外的兜底）：目标解析到国内网段就试直连。
# 域名表只有两百来条，长尾国内站点（58同城、少数派这类 .com 站）会掉进隧道，
# 实测单次请求 5–9 秒；IP 归属判定能覆盖到这些。
GEO_CN = True
_GEO_CACHE: dict[str, tuple[bool, float]] = {}   # host -> (是否国内, 判定时间)
_GEO_TTL = 600.0                                  # 判定缓存 10 分钟
_GEO_MAX = 2048                                   # 缓存上限，超出整体清空
# 同一 host 正在进行的归属探测（singleflight）。只装未完成的 Task，
# 完成后由 done_callback 摘除，不参与长期缓存。
_GEO_INFLIGHT: dict[str, "asyncio.Task[bool]"] = {}
_DNS_TIMEOUT = 2.0                                # 本地解析上限，超时按未命中处理
_DIRECT_PROBE_TIMEOUT = 1.5                       # 直连探测上限，失败即回退隧道

# ---- 隧道被拒后自动降级直连 ----
# 为什么需要：Worker 连不了 Cloudflare 自家网络内的地址（自指限制），
# 但同一个域名在本机往往直连完全可用。实测 claude.ai / zoom.us / notion.so
# 首跳直连成功，重定向到 claude.com、zoom.com、notion.com 后第二次请求
# 又落回隧道被拒，页面因此打不开——静态白名单永远追不上重定向链。
# 所以让隧道在「明确被拒」时就地降级，并记住结果，后续直接走直连。
_PREFER_DIRECT: set[str] = set()                  # 已确认需绕开隧道的 host
_PREFER_DIRECT_MAX = 512
_PROBE_SHARE: dict[str, tuple[bool, float]] = {}   # v1.18：主域 -> (可用, 时间)
_PROBE_LOCKS: dict[str, "asyncio.Lock"] = {}
_DIRECT_FLIP_AT: dict[str, list] = {}              # v1.18：主域 -> [连续失败次数, 首次时间]
_DIRECT_FLIP_NEED = 2                             # 连续失败几次才允许 direct->tunnel 翻转
_DIRECT_FLIP_WINDOW = 60.0                        # 计数窗口（秒）
_DIRECT_FALLBACK_TIMEOUT = 4.0                    # 降级直连的建连上限

# 落点侧干净解析的结果缓存：host -> (IP 列表, 过期时间戳)
# 存在的意义：境内 DNS 被污染时系统解析返回假地址，直连必然打空；
# 这份缓存里的地址由落点（境外干净出口）解析得到，可直接用于建连。
_REAL_IP_CACHE: dict[str, tuple[list[str], float]] = {}
_REAL_IP_TTL = 900.0                              # 解析成功后 15 分钟内复用
_REAL_IP_TTL_EMPTY = 20.0                         # 解析为空时只短暂缓存，边缘抖动不该被判死
_REAL_IP_MAX = 256                                # 上限，防随机域名刷爆内存
_REAL_IP_TIMEOUT = 6.0                            # /resolve 单次往返上限
_RESOLVE_ABSENT = False                           # 该落点无 /resolve 端点（自建 VPS 常见）

# ---- 边缘测速优选 ----
# 现状问题：内置 IP 池里各边缘质量差异极大（实测同一运营商下既有 0.2s 完成握手，
# 也有整场 12s 超时的），而原实现取「第一条握手成功的候选」，等价于随机抽签。
# 抽到坏边缘的代价是每条新连接都多等数秒，且要等看门狗 12s 才触发换边。
# 改为：同档候选并行测一次 WS 握手耗时，取最快的——这条耗时正是用户每条新连接
# 都要付的固定成本，按它排序即按真实体感延迟排序。
_EDGE_PROBE_K = 6                                 # 同档并行测速的候选数上限
_EDGE_PROBE_TIMEOUT = 3.0                         # 单个候选测速上限：超过 3s 已属坏边缘
# 启动期快速评分的抽样数（v1.19.8）。50 条候选 × 5 次采样要 9–16s，端口等不起；
# 抽样 12 条 × 2 次采样约 3–5s（8 条约 2–4s），换来的是"端口可用那一刻用的就是
# 评过分的出口"，且抽样覆盖的网段更宽——12 条能铺进 104.16/104.17/104.18/104.21/
# 172.67/188.114 六个段，8 条只够覆盖其中约四个。
_BOOTSTRAP_SAMPLE = 12
# 启动评分的墙钟约束（v1.19.9.5）。端口就绪前只做这一件事，所以每一步都要有硬上限：
#   _BOOTSTRAP_SOFT_S      等有效样本的软截止。到点就用已有样本排序——少数候选
#                          握手卡住不该拖住整台机器（实测 12 条里有 2 条各耗满 3s，
#                          等于白等 6s）
#   _BOOTSTRAP_STRAGGLER_S 样本不足 _BOOTSTRAP_KEEP_MIN 时的追加等待
#   _BOOTSTRAP_COLO_TIMEOUT / _BOOTSTRAP_COLO_GRACE
#                          colo 探测与握手评分**并行**发起，排序前只再等 GRACE 秒。
#                          拿不到 colo 的候选不加机房惩罚（仍参与评分），
#                          绝不能反过来「先探 colo 再握手」——实测那样启动 11s。
_BOOTSTRAP_SOFT_S = 2.6
_BOOTSTRAP_STRAGGLER_S = 2.0
_BOOTSTRAP_COLO_TIMEOUT = 1.5
_BOOTSTRAP_COLO_GRACE = 0.3
# colo 信息探测的硬上限（v1.19.2）。它只服务于「跨机房惩罚」和日志显示，
# 不值得按 6s 等：实测该池原生端点最慢 1.36s，2.5s 已覆盖长尾。
_INFO_TRACE_TIMEOUT = 2.5

# ---- v1.19.0（P0-1）：多指标稳健评分 ----
# 每次候选测 5 次握手，按 p50/抖动/丢包折算分数，而不是取单次最小值。
# 依据：同一 IP 连续握手的方差（p50 0.31s / max 1.9s）比候选之间的真实差距
# （30–80ms）大一个量级，单次取最小等于抽签。算法在 ip_score.py，此处只管参数。
_IP_SCORE_REPEATS = ip_score.REPEATS              # 每候选重复次数
_IP_SCORE_GAP = ip_score.GAP                      # 两次之间的间隔（秒）
_IP_SCORE_BUDGET = 6.0                            # 单候选的总预算：超出即用已有样本收敛
_IP_SCORE_MAX_CAND = 12                           # 扩样后的候选上限（首轮 K 不够时才扩）
# 机房软约束：跨机房的候选加这份惩罚分。不做硬过滤，因为"别的机房明显更快"
# 时仍该让它赢（HKG 整体故障时异地机房是唯一出路）；但只要差距在 150ms 内，
# 优先同机房——跨机房会让之后每条连接都多付一个跨洲往返。
_COLO_PENALTY_MS = 150.0
# 延迟指纹阈值：TCP 握手差在这个范围内视为同一机房（colo 探测失败时的兜底判据）
_COLO_FINGER_S = 0.030

# ---- v1.19.9.2：启动快速评分的「机房档位」 ----
# 为什么单独一套：`_COLO_PENALTY_MS=150` 只够区分"同洲不同机房"，压不住跨大洲。
# 实测回归（2026-12-07 22:44 启动）：快速评分抽到 162.159.129.1（LHR，p50 860ms），
# 后台完整评分给出 104.16.61.108（SEA，p50 922ms），却因「新候选须快 25%」被挡回，
# 于是整台机器绕伦敦，www.google.com 首字节 5.2s 未到达才被动换边。
# 原因是 v1.19.8 把启动出口从「清单置顶」改成「快速评分」时，直接用了
# `pick_ip_fast` —— 它的定位是故障切换「只回答谁能用、不做机房排序」，
# 于是候选池里 11 条伦敦 IP（占 22%，且等间隔抽样必被抽中）可以和西雅图同台比 p50。
# 亚洲↔欧洲的物理差距是 200–300ms，档位惩罚必须远大于 150 才有意义。
_BOOTSTRAP_REPEATS = 2              # 启动快速评分每候选采样次数（单次 = 抽签）
_BOOTSTRAP_KEEP_MIN = 4             # 剔除跨大洲候选后至少保留这么多条，否则回退全池
_COLO_TIER_MS = 30.0                # 在偏好机房列表内，按序每档加 30ms（LAX 0 / SEA 60…）
_COLO_NEAR_ASIA_PENALTY = 120.0     # 亚洲近邻（HKG/TPE/NRT/SIN…）：比美西慢，但不算远
_COLO_FAR_PENALTY = 400.0           # 欧洲/中东等跨大洲机房：只在别处全坏时才该选
_COLO_NEAR_ASIA = frozenset(
    {"HKG", "TPE", "NRT", "KIX", "ICN", "SIN", "MNL", "BKK", "KUL", "SGN", "CGK"})
# 「换到更近机房」的容忍上限：新候选慢到这个倍数以上就不换了——那说明近机房
# 本身出了问题（拥塞/丢包），硬换过去只会更慢。
_COLO_SWITCH_MAX_SLOW = 1.8
# v1.19.9.4：p50 不够快时，score（尾延迟+丢包）比当前出口低多少才值得换。
# 0.85 = 低 15% 以上。作用：当前出口 p50 正常但常出 2–3s 长尾时，
# 允许换成"p50 只快一点、p90 好一半"的候选。
_SCORE_SWITCH_RATIO = 0.85

# ---- v1.19.0（P0-2）：时段分缓存 + 空闲后台复测 ----
# CF anycast 的落地机房由 BGP 决定，而 BGP 偏好在晚高峰会变；缓存 24 小时一档
# 意味着"早八点选的 IP 用到晚十点"，两者常常已不是同一个机房。
# 改为四个时段桶各自独立，并在空闲时低频复测，劣化超过阈值才热切换。
_IP_BUCKETS = ((0, 6, "凌晨"), (6, 12, "上午"), (12, 18, "下午"), (18, 24, "晚间"))
_IP_CACHE_TTL = 21600.0                           # 桶内有效期 6h（原 24h，见 _load_cached_ip）
# v1.19.9.3：缓存"足够新"的阈值。此时直接用缓存起服务（启动 ~1s），
# 超过这个年龄则重新快速评分（2–4s）——两小时的 BGP/负载漂移足以让
# 一条旧结论不再是抽样里最快的，而启动耗时要不要付这 3 秒取决于这个年龄。
_CACHE_FAST_AGE = 7200.0
# v10（2026-12-13）：最后一次「全池评分」允许挡在端口前面的时间预算（秒）。
# 现场依据：上游 workers.dev 被按 SNI 阻断时，67 个候选 × 5 次采样全部失败，
# 这段实测跑了 50 秒以上，端口迟迟不开 —— 用户体感是"点了启动没反应"，
# 向导的启动等待也会被撞穿，最后拿到"20 站全灭"的假结论。
# 超时后不再继续等：先把端口绑上让本地代理可用，选路交给后台重选循环
# （ACTIVE_IP 为空时该循环本来就会跑）。"现在能用"优先于"一开始就最优"。
_PRESELECT_BUDGET = 12.0
# ---- v1.20.1（修复 B）：复测判据与节奏 ----
# 旧实现把"后台任务能不能跑"写成"并发连接数是否为 0"，而浏览器场景下
# `_ACTIVE_REQ` 几乎常驻非零（keep-alive、SSE、扩展轮询），于是复测一次都没跑过。
# 现在拆成两档：
#   · 轻量判据（只对当前出口串行 3 次握手，约 1.5s）：不判空闲，直接跑；
#   · 重活（评级换边，6 候选 × 3 次采样 + 机房探测）：等"低干扰窗口"。
# 理由见 `_wait_quiet_window` 与 `_ip_recheck_loop` 的注释。
_IP_RECHECK_INTERVAL = 1200.0                     # 复测基础间隔（秒）= 20min（原 2h）
_IP_RECHECK_MAX = 7200.0                          # 换不动时的退避上限（秒）= 2h
_IP_RECHECK_SAMPLES = 3                           # 复测时的握手次数（串行，衡量抖动）
_IP_DEGRADE_RATIO = 1.4                           # p50 劣化超过 40% 触发重新优选
# 绝对慢档：比值判据抓不到"一上来就慢"的出口（首次复测会把 1.9s 存成基线，
# 之后 ratio 恒 < 1.4）。串行口径正常 p50 是 400–950ms，1300ms 已是明确坏档。
# **必须放在比值判据之前**，否则等于没加（顺序就是正确性）。
_SLOW_EDGE_P50 = 1300.0
# 低干扰窗口：阈值不能设 0（那就是原 bug），也不能设 10 以上（等于"永远认为安静"）。
# 6 = 浏览器一个页面常开的 keep-alive 连接数上限；实测空闲时 0–6，下载时十几条。
_QUIET_MAX_ACTIVE = 6
_QUIET_WAIT_S = 60.0                              # 等低干扰窗口的上限（秒）
# 换边评级：参与评级的候选数与每候选并发采样次数。
# 并发而非串行：换边时用户已经在卡，6 条 × 3 次串行要 2s+，并发约 1s。
_SWITCH_CANDIDATES = 6
_SWITCH_REPEATS = 3
_SWITCH_FAILOVER_BUDGET = 2.4                     # 故障切换路线的评级墙钟上限（秒；对齐原 2.5s 探测超时）
_SWITCH_QUALITY_BUDGET = 3.0                      # 复测路线的评级墙钟上限（秒）
# "换得值不值"：新候选要么 p50 快 20% 以上，要么总分低 150ms 以上。
# 没有这道门槛，整池都慢时每轮都会"换到同样慢的邻居"，只增加抖动。
_SWITCH_RATIO = 1.20
_SWITCH_SCORE_GAIN = 150.0
# 启动后台评分等空闲窗口的上限（v1.19.2）。评分要打 30 次握手，与首批请求
# 抢同一段带宽——实测不等空闲会让首条 204 从 0.8s 劣化到 16.8s，且测量被污染。
# 45s 内等不到真空闲就降级为轻量确认（只比当前出口 + 1 个备选）。
_STARTUP_SCORE_WAIT = 45.0
# 启动后台评分"换边"的门槛：新候选必须比当前出口快这么多才换（v1.19.2）。
# 启动期测量受干扰最大，1.25 是"明显更好"与"噪声"之间的分界。
_STARTUP_SWITCH_RATIO = 1.25
_IP_BASE_P50: dict[str, float] = {}               # IP -> 基线 p50(ms)，复测用于比值判断

# ---- v1.19.1：优选结果的质量闸门 ----
# 起因（实测）：某个时段整池都在抖，评分在"都不好"的候选里挑了一个
# 丢包 80%、p50 938ms 的 LAX 落点。它确实是最优——但把这种结果写进 6h 缓存，
# 等于用一次瞬时抖动换掉接下来六小时的质量（实测重启后仍然命中该缓存）。
# 两条闸门：
#   1) 质量不达标 → 不写缓存（下次启动重新评分）；
#   2) 缓存里的质量不达标 → 直接忽略（不因为"它还在缓存里"就继续用）。
# 阈值取 50% 丢包：正常链路上边缘的丢包是 0，偶发也就 1/5；到一半以上就是池子坏了。
_POOR_LOSS = 0.5
_POOR_SCORE = 2000.0                              # 2000ms 以上等于"能用但不好用"

# ---- v1.19.0（P1-3）：落点冷启动感知 ----
# Render 免费实例休眠后首个请求要唤醒，实测单次 11.3s。一次踩中之后若继续
# 走落点，会连着重付。标记 60s，期内该主域改走 /direct（白名单 landing 除外）。
_LANDING_COLD: dict[str, float] = {}
_LANDING_COLD_TTL = 60.0
# v1.20.1（修复 A 附带）：3.0 → 6.0。正常落点建连就要 1.3–2.4s，把阈值定在 3s
# 会让"正常波动"被判成实例唤醒，于是该主域被强制走 /direct 60s——等于用一个
# 新的、常态触发的降级去对冲一个偶发问题。6.0 只覆盖真正的唤醒成本（21s 级）。
_LANDING_SLOW = 6.0                               # 落点建连超过这个秒数即视为冷启动

# ---- v1.19.9（A）：首字节预算分档 ----
# 22s 的来由是落点冷启动（Render 唤醒窗口首字节实测 21.1s），但它被套在了
# **所有**连接上：一旦某条链路静默，浏览器就要干等 22s 才知道失败。
# 日志取证（12-07）：7 次卡死里 4 次等满 14.3s、1 次明文 HTTP 等满 22s，全是
# 已经用过很多次的站点（login.live.com / googlevideo / gstatic）。
# 规则：真的"不知道能不能用"的给满额，已经证明能用的给 15s（9.75 + 5.25 重试）。
# 2026-12-09 从 8s 上调：8s 档下已知主机首字节窗口只有 5.2s，生成式 AI 页面
# （claude.ai / chatgpt.com）在长上下文或高峰时段首字节可能超过它；一旦客户端
# 误判 stall 切断连接，前端会重发整条消息，直接造成每日额度双倍消耗。
_HOST_OK: dict[str, float] = {}
_HOST_OK_TTL = 6 * 3600.0                         # 半天内成功过就算"已知可用"
_HOST_BUDGET_FAST = 15.0                          # 已知可用主域的首字节总预算
# 明文 HTTP 的幂等方法：零回程时重放不会造成副作用（RFC 7231 §4.2.1）
_REPLAY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# ---- v1.19.9（B）：首字节对冲 ----
# 主链路静默 HEDGE_AFTER 秒后，并行开第二条（换边缘）抢首字节，谁先回字节用谁。
# 依据：TLS 握手期客户端在收到 ServerHello 之前不会再发任何字节，所以两条连接
# 各持同一份 ClientHello 是安全的；明文 GET 也只有一次幂等请求，重复无副作用。
# 0 = 关闭（回退开关）；对冲只在「零回程」时触发，正常请求不额外建连。
HEDGE_AFTER = 2.5
# 落点路径（CF 网段目标 / 落点冷启动窗口）的阈值必须放宽（v1.19.9.1）：
# 这类目标走「中国→CF边缘→Worker→落点→再回 CF」，正常建连就要 1.3–2.4s，
# TLS 还要 0.8s。用 2.5s 判断会把「正常」当成「卡死」，于是每次都并行开第二条，
# 两条都走同一落点 → 双倍建连争抢，首字节更晚，首个请求经常直接 000。
# 实测 my.dnshe.com：经落点单请求 2.4–2.9s，每次都被误触发对冲。
HEDGE_AFTER_SLOW = 5.0

# ---- v1.19.9.1：落点保活 ----
# Render 免费实例 15 分钟无入站流量即休眠，唤醒实测 21.5–39.8s（本次日志 12 次）。
# 别的站可以降级走自连，但 CF 网段目标只能走落点，这 22s 无处可躲，只能不让它睡。
# 间隔 240s：远小于 15 分钟阈值，一天约 360 次 GET，对免费额度与带宽都可忽略。
# 置空 `landing_health` 即关闭（例如改成付费实例、或落点换成不休眠的 VPS）。
# EdgeCat：默认空。真实地址由 config.json 的 `landing_health` 提供（安装向导写入），
# 代码中不预置任何人的落点，避免把特定账号的资源带进分发包。
# v1.0.3：这个 240s 现在只是 Render 与「无平台信息的旧配置」的兜底默认值；
# 各平台（Render/Cloady/ClawCloud/Oracle/VPS）的实际间隔见 landing_providers.py。
LANDING_HEALTH_URL = ""
LANDING_KEEPALIVE_S = 240.0

# ---- v1.20.2：无落点模式（向导第 5 步「跳过」）----
# 语义：整条链路只走 Worker 的 /direct 自连，不存在第二条腿。
# 为什么需要这个开关：没有落点时，「选路要落点」「/direct 失败降级落点」
# 「/direct 与落点竞速」这三处都会去拨一条必然失败的隧道 —— 表现为每个 CF 托管
# 站点（ChatGPT / Claude / Discord）先白等一次握手、再报一个含糊的错误。
# 这些目标在平台侧就是"Worker 不能连 Cloudflare 自己的网段"，重试无意义，
# 直接给出可读原因比降级更有用。
# 默认 False：有落点的常规安装一个字节的行为都不变。
LANDING_OFF = False
# ---- v1.21 公用反代（proxyIP）----
# 与 LANDING_OFF 的区别只有一条：Worker 在那头还有一条兜底腿。客户端在 /direct
# 入口上加 `?proxy=1`，Worker 直连失败后会改连一台公用反代服务器（按 TLS 的 SNI
# 转发），于是 ChatGPT / Claude / Discord 这些"Worker 不能连"的站也能打开。
#
# 客户端自己不需要知道反代地址：候选表在 Worker 里，换地址只在 Worker 侧做。
# 打开这个开关就三件事：
#   1. 入口带上 proxy=1（单流与 mux 两条路都要带）；
#   2. 选路一律走 /direct —— 没有落点时没有第二种选择；
#   3. 错误文案换成"公用中转也没连上"，而不是含糊的"无落点模式无兜底"。
# 默认 False：不开启时入口 URL 与 v1.20 完全一致，Worker 也看不到这个参数。
PROXYIP_ON = False
# v1.22：配置里写了 proxy_ip、但同时又有可用落点 —— 此时中转**被忽略**（落点优先）。
# 这个布尔只用于启动日志，把"开了没效果"讲明白，不参与选路。
PROXYIP_IGNORED = False
# Worker 是否声明支持 ?proxy=1。探测后填，用于在启动日志里把"开关开了但 Worker 太旧"
# 这种静默失效讲明白 —— 否则用户只会看到"开了公用中转，ChatGPT 还是打不开"。
PROXYIP_SUPPORTED = False

# ---- v5：落点池 + 三策略（landing_mode）----
# 用户语义（安装向导「落点（可选）」+ 设置页「落点设置」三选一）：
#   landing  : CF 站点全走自建落点
#   proxyip  : CF 站点全走公用反代
#   auto     : AI 站点走自建落点（首选落点）；其余按实测时延在落点/反代间择优；
#              落点不可用或额度耗尽时回落公用反代
# 「直连优先」这条主原则不变：本机能连的一律直连，进不到这里。
LANDING_MODE = "auto"                 # landing | proxyip | auto
LANDINGS: list[str] = []              # 每个落点的健康地址（/health），空 = 没有落点
LANDING_LABELS: list[str] = []        # 与 LANDINGS 对齐的显示名
# v1.0.3：每个落点的平台类型与用户覆盖的保活间隔（与 LANDINGS 对齐）。
# 配置里可以是纯字符串（自动识别平台）或 {"health","kind","label","keepalive"}。
LANDING_KINDS: list[str] = []         # 空串 = 按主机名自动识别
LANDING_KEEPALIVES: list = []         # None = 用平台默认间隔
LANDING_PROFILES: list[dict] = []     # 最终策略（kind/keepalive/timeout/wake/retry_*）
LANDING_PRIMARY = 0                   # 用户指定的首选落点下标
LANDING_COOL_UNTIL = 0.0              # 整池不可用时的冷却截止（monotonic）
_LANDING_COOL_SEC = 180.0             # 整池不可用后，多久再试一次落点
_LANDING_OK: dict[int, bool] = {}     # 下标 -> 健康与否（仅真实隧道结果与探活 200 写入）
# v1.0.2：落点是否可用只看「真实走落点的隧道结果」，不看本机直连 /health 探活。
# 本机到 /health 常被网络环境阻断（超时/重置），而真实流量走「本机→Worker→落点」
# 是通的；旧实现把探活失败当「额度耗尽或服务已停」整池冷却 180s，CF 站点全被
# 切去公用反代，表现为大量网站突然打不开。现在传输层连续失败达到阈值才降级。
_LANDING_FAIL_WINDOW = 90.0           # 连续失败计数窗口（秒）
_LANDING_FAIL_TRIES = 3               # 同一落点窗口内 N 次真实失败 -> 判不可用
_LANDING_FAILS: dict[int, list[float]] = {}   # 下标 -> 窗口内失败时刻

# 本次连接该用哪条腿：host -> (kind, url)。
# 之所以要按 host 记，是因为「走落点」和「走 /direct」是两个不同的入口 URL，
# 而选路结论要到建连那一刻才用得上；存一张小表比给每个调用点加参数干净。
_LEG_URL: dict[str, str] = {}
_LEG_KIND: dict[str, str] = {}        # host -> direct / edge / landing / proxy
# 本次连接实际落在哪个节点上（host -> 标识），只给总览「实时信息」用。
# proxy 腿的值来自 Worker 的 ack（`{t:"ok", route, proxy}` 里的 proxy 就是它
# 实际改走的那台反代服务器），落点与边缘腿的值按需现算，不在这里存。
_LEG_NODE: dict[str, str] = {}

# 两条腿的首字节 EWMA（秒）与样本数：auto 模式下非 AI 站点按它择优。
_LEG_EWMA = {"landing": 0.0, "proxy": 0.0}
_LEG_SAMPLES = {"landing": 0, "proxy": 0}
_EWMA_ALPHA = 0.35

# AI 站点：这些站按平台规则必须走「干净出口」，也就是自建落点；
# 走公用反代时必须挑美国节点（反代节点地区不可控，香港节点会被 OpenAI 直接 403）。
AI_HOSTS = (
    "chatgpt.com", "chat.com", "openai.com", "oaistatic.com", "oaiusercontent.com",
    "sora.com", "claude.ai", "claude.com", "anthropic.com",
    "gemini.google.com", "bard.google.com", "aistudio.google.com",
    "copilot.microsoft.com", "perplexity.ai", "grok.com", "x.ai",
    "poe.com", "character.ai", "midjourney.com", "openrouter.ai",
    "together.ai", "cohere.ai", "replicate.com", "huggingface.co",
)


def _is_ai_host(host: str) -> bool:
    """是否 AI 站点。按后缀匹配：api.chatgpt.com / ab.chatgpt.com 都算。"""
    h = (host or "").lower().rstrip(".")
    for x in AI_HOSTS:
        if h == x or h.endswith("." + x):
            return True
    return False


def _with_q(url: str, **kw) -> str:
    """给入口 URL 追加查询参数（已有同名参数则不覆盖）。"""
    if not url:
        return url
    u = urlsplit(url)
    q = [x for x in (u.query or "").split("&") if x]
    have = {x.split("=")[0] for x in q}
    for k, v in kw.items():
        if v is None or k in have:
            continue
        q.append(f"{k}={v}")
    query = f"?{'&'.join(q)}" if q else ""
    return f"{u.scheme}://{u.netloc}{u.path}{query}"


def _active_landing() -> int:
    """当前该用哪个落点：首选健康就用首选，否则用第一个健康的，全挂了回首选。"""
    if not LANDINGS:
        return 0
    if 0 <= LANDING_PRIMARY < len(LANDINGS) and _LANDING_OK.get(LANDING_PRIMARY, True):
        return LANDING_PRIMARY
    for i in range(len(LANDINGS)):
        if _LANDING_OK.get(i, True):
            return i
    return max(0, min(LANDING_PRIMARY, len(LANDINGS) - 1))


def _landing_cooling() -> bool:
    return time.monotonic() < LANDING_COOL_UNTIL


def _build_landing_profiles() -> None:
    """按 LANDINGS 重建最终策略表（v1.0.3）。

    旧配置（文字符串/只有 health 的 dict）自动按域名识别平台；识别不了的按
    vps 处理（5 分钟一次探活）。所有列表必须与 LANDINGS 对齐，后面的保活循环
    用下标直接取。
    """
    LANDING_PROFILES.clear()
    for i, url in enumerate(LANDINGS):
        kind = LANDING_KINDS[i] if i < len(LANDING_KINDS) else ""
        ka = LANDING_KEEPALIVES[i] if i < len(LANDING_KEEPALIVES) else None
        LANDING_PROFILES.append(
            landing_providers.profile(kind, url, ka))


def _landing_url(host: str = "", idx: int | None = None) -> str:
    """落点入口。多落点时带 ?lp=N 让 Worker 去取 LANDING_URLS[N]；
    只有一个落点就不加参数——旧 Worker 的入口 URL 一个字节都不变。"""
    i = _active_landing() if idx is None else idx
    if len(LANDINGS) <= 1:
        return UPSTREAM
    return _with_q(UPSTREAM, lp=i)


def _leg_url(host: str, default: str = "") -> str:
    return _LEG_URL.get(host) or default or UPSTREAM


def _cf_leg(host: str) -> tuple[str, str]:
    """CF 托管目标该走哪条腿 -> (kind, 入口 URL)。kind ∈ {landing, proxy}。"""
    ai = _is_ai_host(host)
    if LANDING_MODE == "off":
        # 明确「跳过落点」：既不建落点也不借反代。走原来的落点入口，
        # 由 Worker 报出"落点没配置"，而不是偷偷用反代 —— 那是用户没选的方案。
        return "landing", UPSTREAM
    has_landing = bool(LANDINGS) and not LANDING_OFF
    # ① 明确要中转、② 没有落点、③ 落点整池在冷却（额度耗尽/不可用）→ 走反代
    if LANDING_MODE == "proxyip" or not has_landing or _landing_cooling():
        return "proxy", _l2_url(host, proxy=True, us=ai)
    # ④ AI 站点：代理不认反代 IP，必须走自己的落点
    if LANDING_MODE == "landing" or ai:
        return "landing", _landing_url(host)
    # ⑤ auto + 非 AI：按实测择优。样本不足时偏向落点（它是可控的那条腿）
    sl, sp = _LEG_EWMA["landing"], _LEG_EWMA["proxy"]
    if (_LEG_SAMPLES["proxy"] >= 3 and sl > 0 and sp > 0 and sp + 0.15 < sl):
        return "proxy", _l2_url(host, proxy=True, us=False)
    return "landing", _landing_url(host)
# ---- v1.20.1（修复 A）：保活超时与退避 ----
# 内层超时必须覆盖 Render 的最坏唤醒成本（实测 21.5–39.8s）。旧实现外层给 25s，
# 而 `_http_status` 内部默认又是 20s——实例在睡时保活请求自己先超时，判为失败后
# 要空等一整个周期才重试，等于"叫醒它的人被自己叫醒的过程拖死"。
_KEEPALIVE_TIMEOUT = 45.0
_KEEPALIVE_POLL = 5.0                             # 等到点前的睡眠粒度（秒）
# 失败重试：30s 起、倍增、封顶 300s。旧方案固定 30s 无限重试——一旦 /health
# 所在域名被阻断，等于每小时 120 次 45s 级的连接尝试，纯噪。
_KEEPALIVE_RETRY_MIN = 30.0
_KEEPALIVE_RETRY_MAX = 300.0
# 最近一次保活成功的时间戳。用途不是调度，而是**归因**：
# 落点建连被判冷启动时，如果保活刚刚成功过，说明 /health 命中的实例不是落点
# 实际使用的那个（多半 `landing_health` 与 Worker 的 LANDING_URL 不是同一服务）——
# 这种情况改客户端代码无解，必须在日志里说清楚，否则会反复"修了没用"。
_LAST_KEEPALIVE_OK = 0.0

# ---- v1.19.0（P1-2）：路线级竞速 ----
# 与 _open_race 的区别：那个是在落点路线内部换边缘 IP，这个是 /direct 与落点
# 两条**路线**并行，谁先回 ok 用谁。只在"决策为落点 + 该站无学习结论 + 非白名单"
# 时启用，且并发上限 1——不做双向常态竞速，避免 Worker 配额全面翻倍。
_ROUTE_RACE_INFLIGHT = 0
_ROUTE_RACE_MAX = 1
_ROUTE_RACE_TIMEOUT = 6.0
_ROUTE_RACE_SEEN: dict[str, float] = {}
_ROUTE_RACE_SEEN_MAX = 400

# v1.19.0（P0-3）：运行期质量指标。每条连接一条记录，每 100 次一行摘要。
_METRICS = net_metrics.RouteMetrics()
_ACTIVE_REQ = 0                                   # 活跃代理连接数（低干扰窗口的判据，v1.20.1）

# ---- 单次建连的硬上限（TCP + WS 握手）----
# 为什么必须有：正常握手 0.4–0.5s，被 QoS 的边缘 IP 会**吞掉 SYN 不回应**，
# 只能靠超时发现。原来 open_ws 自身不设限，全靠外层 wait_for(20s) 兜底，
# 一次坏 IP 要干等 20s，重试再 15s，用户看到的是 35s 后整页 502。
# 5s 对「TCP + 明文 WS 升级」已是极宽裕的上限：超过就说明这个 IP 此刻不可用，
# 早点失败才能早点换边。
_WS_CONNECT_TIMEOUT = 5.0
_WS_HANDSHAKE_TIMEOUT = 5.0

# ---- 二级出口：本地 SOCKS5 / HTTP 代理（免费 VPN 常开这类端口）----
# 存在的意义：chatgpt.com / claude.ai 判定的是「出口 IP 在哪个国家」，
# 隧道落点是 Worker，国家码取原始客户端 IP，伪造不了（已实测 loc=CN）。
# 而免费 VPN 客户端虽然不给公网端口，却常在本机开一个 SOCKS5/HTTP 代理，
# 把它接成境外目标的优先出口，就等于给隧道补上一个真实境外 IP。
# 国内目标仍走直连，不会被它拖慢；出口不可用时自动退回隧道。
EXIT_URL = ""                                     # socks5://[user:pass@]host:port 或 http://host:port
_EXIT_KIND = ""                                   # socks5 / http（单出口时代保留，兼容旧配置）
_EXIT_ADDR: tuple[str, int] | None = None
_EXIT_AUTH: tuple[str, str] | None = None
# 多出口：免费节点存活期常以小时计，单出口一挂就整条链路不可用。
# 配多个时按顺序尝试，成功过的优先（见 _EXIT_OK），并受总预算约束——
# 否则 5 个坏出口 × 8s 会把用户拖到 40s。
_EXITS: list[dict] = []                           # [{raw, kind, addr, auth}]
_EXIT_OK = ""                                     # 最近一次成功的出口 raw
_EXIT_BUDGET = 12.0                               # 单次建连在所有出口上的总预算
_EXIT_HOSTS: tuple[str, ...] = ()                 # 空 = 全部境外目标；非空则按子串匹配
_EXIT_TIMEOUT = 8.0
_EXIT_WARNED: set[str] = set()
_EXIT_LOGGED: set[str] = set()
_EXIT_FILE_RAW = ""                              # 最后一次成功加载的文件内容
_EXIT_RELOAD_INTERVAL = 30.0                     # 出口文件轮询间隔；0 = 关闭热重载


class TargetRejected(Exception):
    """落点已经建立连接、但拒绝转发到目标（目标不可达/端口被封），属目标侧问题

    与「边缘 IP 失效」必须区分：前者换边缘 IP 也没用，后者必须换边缘 IP。
    """


# ---- 边缘 IP 失效切换（v1.3.1）----
# 实测：某些 CF 边缘 IP 平时可用，但会在某个时刻开始拒绝 WebSocket 升级
# （客户端侧表现为 ConnectionResetError / WinError 64），而普通 GET / 仍 200。
# 只做启动时一次性优选会把这种 IP 缓存 24 小时，导致之后所有请求全部 502。
# 因此运行期一旦握手失败，立刻换一个边缘 IP 重试，并把失效 IP 拉黑 5 分钟。
FAILED_UNTIL: dict[str, float] = {}
_FAILOVER_IP_COOLDOWN = 45.0  # 失效 IP 冷却秒数（原 300s 会让并发失败把池子锁死）
_FAILOVER_LOCK: asyncio.Lock | None = None

# 单次连接失败不等同于边缘死亡：浏览器并发建连时，同一边缘偶发超时很常见。
# 同一 IP 在窗口内连续失败达到阈值才退役，避免一条坏请求引发全池换边。
_EDGE_FAILS: dict[str, list[float]] = {}
_EDGE_FAIL_WINDOW = 20.0
_EDGE_FAIL_THRESHOLD = 3

# 可换 IP 的前提：候选集里有多个 IP（内置池 / --connect-ip 多个 / --ip-file）
AUTO_MODE = False
CANDIDATES: list[str] = []
CFG_PREFER: list[str] | None = None
CFG_PREFER_COLO: list[str] | None = None
CFG_EXCLUDE: set[str] | None = None
UPSTREAM_HOST = ""
UPSTREAM_PORT = 80
# 默认上游路径。正常启动时会被 config.json 的 upstream 覆盖（见 _load_cfg），
# 这里只兜「配置里漏写路径」：旧值 /tunnel 是 v1.13 之前的明文入口，Worker 虽仍会
# 把它当中继路径接受，但落点只认 /tunnel2，白建一条连接。统一成 /tunnel2。
UPSTREAM_PATH = "/tunnel2"

# Cloudflare 边缘机房代码 -> 所在国家。用于「出口地区开关」：
# 隧道出口的真实国家 = 接入落地的 colo 所在国（实测 162.159.150.213 -> LHR -> GB）
COLO_COUNTRY = {
    # 北美
    "SJC": "US", "LAX": "US", "SEA": "US", "IAD": "US", "ORD": "US", "DFW": "US",
    "ATL": "US", "MIA": "US", "DEN": "US", "PHX": "US", "EWR": "US", "BOS": "US",
    "YYZ": "CA", "YVR": "CA", "MEX": "MX",
    # 东亚 / 东南亚
    "NRT": "JP", "KIX": "JP", "HND": "JP", "OKA": "JP",
    "SIN": "SG", "ICN": "KR", "HKG": "HK", "TPE": "TW",
    "BKK": "TH", "KUL": "MY", "CGK": "ID", "MNL": "PH", "SGN": "VN", "HAN": "VN",
    "BOM": "IN", "DEL": "IN", "BLR": "IN", "MAA": "IN",
    # 欧洲
    "LHR": "GB", "LGW": "GB", "MAN": "GB", "DUB": "IE",
    "FRA": "DE", "AMS": "NL", "CDG": "FR", "MAD": "ES", "MXP": "IT",
    "ARN": "SE", "WAW": "PL", "ZRH": "CH", "VIE": "AT", "BRU": "BE",
    "LIS": "PT", "OSL": "NO", "HEL": "FI", "CPH": "DK", "PRG": "CZ",
    "BUD": "HU", "BUH": "RO", "SOF": "BG", "IST": "TR", "TLV": "IL",
    # 大洋洲 / 南美 / 中东 / 非洲
    "SYD": "AU", "MEL": "AU", "AKL": "NZ",
    "GRU": "BR", "EZE": "AR", "SCL": "CL", "BOG": "CO",
    "DXB": "AE", "RUH": "SA", "JNB": "ZA", "LOS": "NG", "CAI": "EG",
}

# 同一国家内优先的机房：默认首选美国洛杉矶（LAX），其次圣何塞/西雅图
PREFER_COLO = ["LAX", "SJC", "SEA", "SFO", "IAD", "ORD"]

# 默认模式候选池（50 个）：实测在境内 80 端口可返回 200 的 Cloudflare 边缘 IP。
# 覆盖美国西部（SEA/SJC/LAX）、香港（HKG）、伦敦（LHR），默认模式不做地区约束，
# 由评分引擎按「0.35×p50 + 0.65×p90 + 600×丢包率」挑最快（v1.19.9.4 起尾延迟主导）。
DEFAULT_IPS = [
    # 美国西部
    "104.16.114.36", "104.16.140.63", "104.16.52.174", "104.16.57.7",
    "104.16.34.32", "104.16.47.198", "104.16.61.108", "104.16.122.215",
    "104.17.111.60", "104.17.15.24", "104.17.216.9", "104.17.44.152",
    "104.17.228.134", "104.17.242.44", "104.18.101.184", "104.18.13.144",
    "104.18.214.57", "104.18.229.151", "104.18.229.1", "104.18.1.1",
    "104.18.156.199", "104.18.163.154", "104.18.218.50", "104.18.54.106",
    "104.21.22.187", "104.21.49.92", "104.21.16.155", "104.21.64.96",
    "104.26.2.240", "172.64.68.63", "172.66.40.196", "172.67.64.143",
    "188.114.96.159", "188.114.96.161", "188.114.96.221", "188.114.96.1",
    "162.159.150.213", "162.159.235.138",
    # 香港
    "104.16.151.1",
    # 伦敦
    "162.159.128.1", "162.159.129.1", "172.67.216.88", "172.67.142.208",
    "172.67.81.179", "172.67.128.1", "172.67.132.1", "172.67.140.1",
    "172.67.192.1", "172.67.208.1", "172.67.196.1",
]


# ---- v1.19.9.2：启动期「远机房先验」 ----
# 为什么用先验而不是现场查 colo：启动速度已经是用户能感知的指标（v1.19.2 冷启动
# 0.8–1.1s，v1.19.8 抽样评分后 5.0s）。若再给 12 条候选各打一次 /cdn-cgi/trace，
# 实测（2026-12-07 23:06）启动被推到 **11s** —— 而这一趟只是为了回答"它是不是欧洲机房"。
#
# 这些 IP 落哪个机房在部署时就已逐个实测：下面全部是「实测稳定落 LHR」的地址，
# 另外补上 DEFAULT_IPS 伦敦块里唯一不在其中的 172.67.81.179。启动时直接从握手池
# 里摘掉，不占握手预算、也不参与 p50 比较。
#
# BGP 漂移后的代价有限：最坏是少一批候选（池里还有 39 条美国/香港），而且
# `_startup_score` 发现当前出口落在远机房档位时会主动换回来（见 _COLO_SWITCH_MAX_SLOW）。
_FAR_EDGE_HINTS = frozenset({
    "162.159.150.213", "162.159.128.1", "162.159.129.1",
    "162.159.132.1", "162.159.140.1", "162.159.144.1",
    "162.159.148.1", "162.159.152.1", "162.159.156.1",
    "172.67.216.88", "172.67.142.208", "172.67.128.1",
    "172.67.132.1", "172.67.136.1", "172.67.140.1",
    "172.67.192.1", "172.67.196.1", "172.67.204.1",
    "172.67.208.1", "172.67.212.1", "172.67.216.1",
}) | {"172.67.81.179"}


def _is_direct_host(hostname: str) -> bool:
    """落点是否为 IP 字面量、localhost 或内网地址（此时不该做边缘 IP 优选）"""
    h = (hostname or "").strip().lower()
    if not h:
        return True
    if h == "localhost" or h.endswith(".local"):
        return True
    if h.startswith("[") or ":" in h:
        return True  # IPv6 字面量
    parts = h.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        a, b = int(parts[0]), int(parts[1])
        return a == 127 or a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31) or a == 0
    return False


def _hour_bucket(ts: float | None = None) -> int:
    """当前时段桶编号（0..3）。

    v1.19.0（P0-2）：CF anycast 的落地机房由 BGP 决定，而 BGP 偏好在晚高峰会变。
    缓存 24 小时一档的实质是"早八点选的 IP 用到晚十点"，而那时它往往已经
    换到了另一个机房。按 6 小时分区，各时段独立结论。
    """
    h = time.localtime(time.time() if ts is None else ts).tm_hour
    for i, (lo, hi, _name) in enumerate(_IP_BUCKETS):
        if lo <= h < hi:
            return i
    return 0


def _hour_bucket_name(idx: int) -> str:
    return _IP_BUCKETS[idx][2] if 0 <= idx < len(_IP_BUCKETS) else "?"


def _load_cached_ip(prefer: list[str] | None, hostname: str = "") -> dict | None:
    """读取本时段内的优选结果；落点域名、国家偏好或时段变了一律作废。

    v1.19.0 起有三项变化：
      1) 缓存按 `_IP_BUCKETS` 分时段存储，跨时段不复用（BGP 漂移）；
      2) 桶内 TTL 从 24h 收紧到 6h（同桶内也可能漂移）；
      3) 旧格式（无 bucket 字段）直接判失效 —— 升级后重新评估一次当前时段。
    """
    try:
        data = json.loads(open(IP_CACHE_FILE, encoding="utf-8").read())
        if data.get("bucket") != _hour_bucket():
            return None
        if time.time() - float(data.get("ts", 0)) >= _IP_CACHE_TTL:
            return None
        if not data.get("ip"):
            return None
        # 缓存必须与当前落点域名绑定，否则切换到别的落点会套用旧 IP
        if hostname and data.get("host") != hostname:
            return None
        # 偏好指纹不一致则重新优选
        if (data.get("prefer") or []) != (prefer or []):
            return None
        # v1.19.3：没有质量数据的条目不可信。
        # 实测踩到过：看门狗换边时把"应急 IP"写进了缓存（只带 colo，
        # score/p50 全是 null），下次启动把它当成"优选结论"直接复用，
        # 而它恰恰是当前出口坏掉时临时选的替补。缓存只应存评分结论。
        if data.get("score") is None and data.get("p50") is None:
            return None
        # v1.19.9.4：评分口径升级（0.5/0.5 → 0.35/0.65）后，旧缓存的 score
        # 与新刻度不可比，直接判失效——代价是升级后首次启动重评一次（3–5s），
        # 换来的是质量闸门不会拿两套刻度做绝对比较。
        if data.get("scorer") != ip_score.SCORER_VERSION:
            return None
        return data
    except Exception:
        return None


def _save_cached_ip(ip: str, info: dict | None, prefer: list[str] | None,
                    hostname: str = "") -> None:
    try:
        payload = {
            "ip": ip,
            "host": hostname,
            "colo": (info or {}).get("colo"),
            "country": COLO_COUNTRY.get(str((info or {}).get("colo", "")).upper()),
            "prefer": prefer or [],
            "ts": time.time(),
            # v1.19.0：时段桶 + 评分留证。评分落盘的价值是"下次能对比"，
            # 出问题时可以直接看出是"选的时候就差"还是"用着变差了"。
            "bucket": _hour_bucket(),
            "bucket_name": _hour_bucket_name(_hour_bucket()),
            "score": (info or {}).get("_score"),
            "p50": (info or {}).get("_p50"),
            "p90": (info or {}).get("_p90"),
            "loss": (info or {}).get("_loss"),
            # 评分口径版本（v1.19.9.4）：不带它就分不清缓存里的 score 是按
            # 0.5/0.5 还是 0.35/0.65 算的，质量闸门会拿两套刻度做绝对比较。
            "scorer": ip_score.SCORER_VERSION,
        }
        with open(IP_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


def _startup_switch_worthwhile(p50_new: float, p50_old: float) -> bool:
    """后台评分给出新候选时，值不值得换边（v1.19.2）。

    启动期的测量最容易受干扰（首批请求正在握手、系统代理刚切过来），
    一次评分不足以推翻"已经在服务"的出口。要求新候选至少快 25%。
    实测反例：HKG 实测 450ms，后台评分给出 LAX 937ms 却被判为更优——
    就是这个门槛要拦的。任一 p50 缺失时返回 False（宁可不动，等 2h 复测）。
    """
    if not p50_new or not p50_old:
        return False
    # 注意这里是除法：要求新候选**快** 25%（p50 ≤ 旧值/1.25）。
    # 写成乘法（≤ 旧值×1.25）就变成"不比旧慢 25% 就换"，方向正好反了——
    # 那会让一个只快 10ms 的候选也触发换边，白白重建连接池。
    return p50_new <= p50_old / _STARTUP_SWITCH_RATIO


def _switch_verdict(p50_new: float, p50_old: float,
                    score_new: float | None, score_old: float | None,
                    old_pen: float, new_pen: float, old_bad: bool = False) -> str:
    """后台评分要把出口换成新候选时，给出理由；空串表示"别换"（v1.19.9.4）。

    三档理由，优先级从高到低——分开成纯函数是因为这套判据被三次实测各踩了一脚，
    留在 80 行的 `_startup_score` 里看不出对错：

      "tier"   跨档换边：新机房档位与旧机房**差够一个语义边界**
               （≥ `_COLO_NEAR_ASIA_PENALTY` = 120ms）。这是 v1.19.9.2 要救的场景：
               当前在伦敦（400）而候选在西雅图（60），跨大洲多付的 200–300ms
               不在握手 p50 里体现，压死在每条请求上，所以免"快 25%"。
      "faster" p50 至少快 25%（`_startup_switch_worthwhile`）。
      "score"  p50 没快够，但 score 低 15% 以上——救"p50 正常却常出 2–3s 长尾"的出口。

    反面案例（2026-12-08 00:05 实测）：SEA 104.16.34.32（p50 922）被
    LAX 104.18.229.151（p50 969）换掉，只因**复核当前出口的样本被判坏**
    （5 次里出现长尾/丢包）。而同一时刻复测那台 LAX 是 score 3167、p90 4046、
    丢包 33%——它自己更坏。`old_bad=True` 就是这条：复核不可信时证据不足，
    换边等于抽签，宁可保持（请求路径有首字节看门狗兜底，真坏了会被换掉）。
    """
    if old_bad:
        return ""                       # 复核结果不可信：证据不足，宁可不动
    if not p50_new or not p50_old:
        return ""                       # 任一侧没有有效延迟：宁可不动
    tier_gap = (old_pen or 0.0) - (new_pen or 0.0)
    if tier_gap >= _COLO_NEAR_ASIA_PENALTY and p50_new <= p50_old * _COLO_SWITCH_MAX_SLOW:
        return "tier"
    if _startup_switch_worthwhile(p50_new, p50_old):
        return "faster"
    if score_new and score_old and float(score_new) <= float(score_old) * _SCORE_SWITCH_RATIO:
        return "score"
    return ""


def _ip_quality_bad(d: dict | None) -> bool:
    """这次优选结果是不是"能用但没好到值得固化"。

    兼容两种输入：优选返回的 info（`_loss`/`_score`）与缓存条目（`loss`/`score`）。
    字段缺失一律当作"未知"，不判坏——旧版缓存没有分数，不能因此判死。
    """
    if not d:
        return False
    loss = d.get("_loss", d.get("loss"))
    score = d.get("_score", d.get("score"))
    try:
        if loss is not None and float(loss) >= _POOR_LOSS:
            return True
        if score is not None and float(score) >= _POOR_SCORE:
            return True
    except (TypeError, ValueError):
        return False
    return False


# 探测用的 TLS 上下文缓存（create_default_context 会读 CA 库，不适合每次探测重建）
_PROBE_SSL_CTX = None


def _tls_ctx_for(port: int):
    """443 端口视为 TLS（wss），其余保持明文。

    v1.17.8 修复：原先 _probe_info / _probe_ip / _probe_ip_latency 一律用明文
    asyncio.open_connection，在 wss/443 上游下会把明文 WS 握手发到 TLS 端口，
    必然失败。后果是 --connect-ip 完全失效，只能吃系统 DNS 解析到的默认边缘。
    """
    global _PROBE_SSL_CTX
    if port != 443:
        return None
    if _PROBE_SSL_CTX is None:
        _PROBE_SSL_CTX = ssl.create_default_context()
    return _PROBE_SSL_CTX


async def _probe_info_json(ip: str, port: int, hostname: str,
                           timeout: float = 6.0) -> dict | None:
    """旧路径：GET / 交给 Worker 处理，返回 JSON。

    仅作兜底保留：自建落点或非 CF 前置时 /cdn-cgi/trace 不存在，
    但落点自己的 / 仍能回带 colo 的 JSON。
    """
    ctx = _tls_ctx_for(port)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx,
                                    server_hostname=hostname if ctx else None),
            timeout=timeout,
        )
    except Exception:
        return None
    try:
        req = (
            f"GET / HTTP/1.1\r\nHost: {hostname}\r\n"
            "Accept: application/json\r\nConnection: close\r\n\r\n"
        )
        writer.write(req.encode())
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=timeout)
        head, _, body = raw.partition(b"\r\n\r\n")
        if b" 200 " not in head.split(b"\r\n")[0]:
            return None
        data = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(data, dict) or not data.get("colo"):
            return None
        return data
    except Exception:
        return None
    finally:
        _safe_close(writer)


async def _probe_info(ip: str, port: int, hostname: str, timeout: float = 6.0) -> dict | None:
    """读取接入侧信息（含 colo），同时验证端口可达与 Host 路由正确。

    v1.19.2：优先打 CF 原生 `/cdn-cgi/trace`。旧实现走 `GET /` 交给 Worker
    处理，实测 7 个候选并发要 **6.2s**；同一个池打原生端点只要 **1.7s**——
    边缘直接应答，根本不进 Worker 逻辑。启动优选因此少等约 4.5s。

    trace 拿不到 colo（自建落点、非 CF 前置）时回落 JSON 路径，
    对外行为与旧版一致；建连都失败则直接返回 None，不做无意义的第二次尝试。
    """
    ctx = _tls_ctx_for(port)
    limit = min(float(timeout), _INFO_TRACE_TIMEOUT)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx,
                                    server_hostname=hostname if ctx else None),
            timeout=limit,
        )
    except Exception:
        return None
    try:
        writer.write((f"GET /cdn-cgi/trace HTTP/1.1\r\nHost: {hostname}\r\n"
                      "Accept: */*\r\nConnection: close\r\n\r\n").encode())
        await writer.drain()
        # 必须读到 EOF（依赖 Connection: close），不能 read(N)：响应常被拆成
        # 多个 TCP 段，只读一次往往只拿到 header，body 空 → 误判"协议不符"
        # → 白白多走一次 JSON 兜底（实测把 1.4s 的 info 拖成 6–8s）。
        raw = await asyncio.wait_for(reader.read(), timeout=limit)
        head, _, body = raw.partition(b"\r\n\r\n")
        if b" 200 " in head.split(b"\r\n")[0]:
            kv: dict = {}
            for line in body.decode("utf-8", "replace").splitlines():
                k, sep, v = line.partition("=")
                if sep and k.strip() and v.strip():
                    kv[k.strip()] = v.strip()
            if kv.get("colo"):
                kv["_native"] = True        # 留证：这条 colo 来自原生端点
                return kv
    except Exception:
        pass
    finally:
        _safe_close(writer)
    # 协议不符（返回 HTML / 404）时才兜底；此时多半不是 CF 边缘，值得再试一次 JSON。
    # 兜底也必须受同一个上限约束：否则一条慢候选就能把整轮 info 拖回 6s（实测过）。
    return await _probe_info_json(ip, port, hostname, limit)


async def _probe_ip(ip: str, port: int, hostname: str, path: str, timeout: float = 6.0) -> bool:
    """验证某 IP 能否完成 WS 握手（真正的隧道前置条件）"""
    ctx = _tls_ctx_for(port)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx,
                                    server_hostname=hostname if ctx else None),
            timeout=timeout,
        )
    except Exception:
        return False
    try:
        await asyncio.wait_for(ws.client_handshake(reader, writer, hostname, path), timeout=timeout)
        return True
    except Exception:
        return False
    finally:
        _safe_close(writer)


async def _probe_ip_latency(ip: str, port: int, hostname: str,
                            path: str, timeout: float = 6.0) -> float | None:
    """完成一次 WS 握手并返回耗时（秒），失败返回 None。

    耗时 = TCP 建连 + WS 升级，正是每条新连接都要重付的固定成本；
    用它排序等价于排序用户真实体感。与 _probe_ip 的区别是保留计时结果，
    后者只回布尔值，无法区分 0.2s 与 11.9s。
    """
    t0 = time.monotonic()
    ctx = _tls_ctx_for(port)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx,
                                    server_hostname=hostname if ctx else None),
            timeout=timeout,
        )
    except Exception:
        return None
    try:
        await asyncio.wait_for(ws.client_handshake(reader, writer, hostname, path), timeout=timeout)
        return time.monotonic() - t0
    except Exception:
        return None
    finally:
        _safe_close(writer)


# ---- v1.23.1：先问 Worker「哪条腿真的存在」，再决定拿哪条路径做握手 ----
async def _fetch_worker_card(ip: str, port: int, hostname: str,
                             timeout: float = 3.0) -> dict | None:
    """读 Worker 的能力自述（`GET /` 回的 JSON）。

    为什么必须先问：Worker 没有配自建落点时，`/tunnel2` 与 `/tunnel` 一律回
    **503 `relay path not configured`**。而边缘优选是拿落点路径做 WS 握手来判活的，
    于是「67 个候选全部握手失败」——真正的病因是路径不存在，不是边缘不可用。
    自述里 `relay.tunnel` 说明落点腿在不在，`proxyip` 给出公用反代候选数量。
    """
    ctx = _tls_ctx_for(port)
    writer = None
    raw = b""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx,
                                    server_hostname=hostname if ctx else None),
            timeout=timeout)
        writer.write(
            (f"GET / HTTP/1.1\r\nHost: {hostname}\r\n"
             f"User-Agent: EdgeCat-probe/1.0\r\nAccept: application/json\r\n"
             f"Connection: close\r\n\r\n").encode())
        await writer.drain()
        # 不依赖 EOF：Worker 可能保持长连接（实测 egress 那只就一直不关），
        # 所以按「凑够一对花括号的 JSON」收，最多读到 4KB。
        while len(raw) < 4096:
            try:
                chunk = await asyncio.wait_for(reader.read(2048), timeout=timeout)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            raw += chunk
            if b"\r\n\r\n" in raw and raw.count(b"{") and raw.count(b"}"):
                break
    except Exception:
        return None
    finally:
        _safe_close(writer)

    text = raw.decode("latin-1", "replace")
    head, _, body = text.partition("\r\n\r\n")
    if " 200 " not in head.split("\r\n", 1)[0]:
        return None
    start = body.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(body)):
        if body[i] == "{":
            depth += 1
        elif body[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(body[start:i + 1])
                except json.JSONDecodeError:
                    return None
                return data if isinstance(data, dict) else None
    return None


async def _detect_relay_legs(ips: list[str], port: int, hostname: str,
                             timeout: float = 3.0) -> dict | None:
    """并发问前几个候选，取第一个拿到能力自述的。取不到返回 None（按旧行为继续）。"""
    cands = list(ips)[:4]
    if not cands:
        return None
    tasks = {asyncio.create_task(_fetch_worker_card(ip, port, hostname, timeout=timeout)): ip
             for ip in cands}
    try:
        while tasks:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                tasks.pop(t, None)
                try:
                    card = t.result()
                except Exception:
                    card = None
                if card:
                    return card
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return None


# ---- v1.19.0：直连建连统一走双栈赛跑（happy eyeballs）----
# 实测案例：speed.cloudflare.com 解析出 2 个 AAAA + 2 个 A，两个 IPv6 地址
# SYN 3 秒无响应（黑洞），两个 IPv4 地址 178ms 就通。而 getaddrinfo 把 AAAA
# 排在 A 前面，asyncio.open_connection 顺序建连时会先撞 IPv6 —— 表现为
# **"浏览器打不开、curl 却正常"**（curl 自带 happy eyeballs）。
# 中国网络环境下 IPv6 黑洞极常见，所以这不是个别站点问题。
# 0.25s 间隔起跑：IPv4 最迟在 0.25s 后被尝试，其自身 178ms 完成，
# 总耗时约 0.4s；而在 IPv6 可用的网络里仍优先走 IPv6。
_HE_DELAY = 0.25


# v1.19.0 的初版直接开了 `happy_eyeballs_delay`，把赛跑交给标准库
# `asyncio.staggered.staggered_race`。**这条路径在 CPython 3.12.8 上有缺陷**：
# 外层 `wait_for` 超时取消时，落败任务在收尾处执行 `exceptions[this_index] = e`，
# 而那时闭包单元已经被清空 → `NameError: cannot access free variable 'exceptions'`，
# 再叠加 "Task exception was never retrieved"，被取消的建连没人收尾（socket 可能漏）。
# 最小复现：`wait_for(staggered_race([slow, slow], 0.25), 0.6)`。
# 生产日志累计 52 次——凡是带超时的探测都会踩到，等于每条探测都在漏一个任务。
#
# 所以改为自己起任务：IPv4 先跑，0.25s 后其余地址跟上，先成者胜，
# 落败的全部 cancel + gather(return_exceptions=True) 收干净。
# 语义与 happy eyeballs 一致，但不依赖那段有缺陷的标准库代码。
def _ssl_kw(ssl_ctx, server_hostname) -> dict:
    """TLS 参数只在真的需要时传，避免明文路径误带 server_hostname。"""
    if ssl_ctx is None:
        return {}
    return {"ssl": ssl_ctx, "server_hostname": server_hostname}


async def _resolve_addrs(host: str, port: int) -> list[tuple[int, tuple]]:
    """解析并按"IPv4 优先"排序；同族去重。

    为什么把 IPv4 排在前面：本产品的目标网络里，境外 IPv6 常有 SYN 黑洞
    （实测 speed.cloudflare.com 的两个 AAAA 各 3s 无响应，两个 A 178ms 通）。
    即便 IPv6 其实可用，先起的 IPv4 也能通，只是没有"优先用 v6"的好处——
    对一个以连通性为目标的代理来说，这个取舍是对的。
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addrs: list[tuple[int, tuple]] = []
    seen: set[tuple[int, str]] = set()
    for fam, _type, _proto, _cn, sa in infos:
        if fam not in (socket.AF_INET, socket.AF_INET6):
            continue
        key = (fam, sa[0])
        if key in seen:
            continue
        seen.add(key)
        addrs.append((fam, sa))
    addrs.sort(key=lambda it: 0 if it[0] == socket.AF_INET else 1)
    return addrs


async def _open_dual(host: str, port: int, ssl_ctx=None, server_hostname=None):
    """错峰并发建连，先成功者胜；只有一个地址时退回原生建连。"""
    addrs = await _resolve_addrs(host, port)
    kw = _ssl_kw(ssl_ctx, server_hostname)
    if len(addrs) <= 1:
        return await asyncio.open_connection(host, port, **kw)

    async def attempt(sa: tuple) -> tuple:
        # 传 IP 字面量给 open_connection：它不会再解析一次，SNI 由 server_hostname 给
        return await asyncio.open_connection(sa[0], sa[1], **kw)

    pending: set[asyncio.Task] = set()
    errors: list[BaseException] = []
    try:
        for idx, (_fam, sa) in enumerate(addrs):
            pending.add(asyncio.create_task(attempt(sa)))
            # 还有后续候选：只给现任 _HE_DELAY 秒证明自己；最后一个候选不限时
            budget = _HE_DELAY if idx + 1 < len(addrs) else None
            while pending:
                done, pending = await asyncio.wait(
                    pending, timeout=budget, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break                       # 没人成功 -> 起下一个候选
                for d in done:
                    if d.cancelled():
                        continue
                    exc = d.exception()
                    if exc is None:
                        return d.result()       # 先到先得
                    errors.append(exc)
                budget = None                   # 已有后续在跑，之后只等事件
        while pending:                           # 候选已全部起完，等最后一批
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED)
            for d in done:
                if d.cancelled():
                    continue
                exc = d.exception()
                if exc is None:
                    return d.result()
                errors.append(exc)
    finally:
        # 落败任务必须取消并把结果取出来。少了 gather 就会冒
        # "Task exception was never retrieved"——标准库正是在这一步出的问题。
        losers = [t for t in pending if not t.done()]
        for t in losers:
            t.cancel()
        if losers:
            await asyncio.gather(*losers, return_exceptions=True)
        for t in pending:
            if t.done() and not t.cancelled():
                t.exception()                   # 取走异常，避免告警

    real = [e for e in errors if not isinstance(e, asyncio.CancelledError)]
    raise (real[-1] if real else OSError(f"{host}:{port} 无可用地址"))


async def _open_target(host: str, port: int, timeout: float | None = None,
                       ssl_ctx=None, server_hostname=None):
    """按域名建连：双栈并发赛跑，避免被 IPv6 黑洞拖死。

    timeout 为 None 时与原生 open_connection 行为一致（不额外设限）。
    """
    coro = _open_dual(host, port, ssl_ctx, server_hostname)
    if timeout is None:
        return await coro
    return await asyncio.wait_for(coro, timeout=timeout)


async def _probe_tcp_ms(ip: str, port: int, timeout: float = 1.5) -> float | None:
    """只测 TCP 建连耗时（秒）。用于 colo 信息缺失时按延迟指纹判"是否同一机房"。

    为什么不用完整 WS 握手：指纹比对需要覆盖全部候选，而握手成本高一个量级。
    同机房的 IP 之间 TCP RTT 通常相差 < 30ms，跨机房则是数十到数百毫秒。
    """
    t0 = time.monotonic()
    ctx = _tls_ctx_for(port)
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(ip, port, ssl=ctx),
                                       timeout=timeout)
    except Exception:
        return None
    try:
        return time.monotonic() - t0
    finally:
        _safe_close(w)


async def _probe_ip_metric(ip: str, port: int, hostname: str, path: str,
                           timeout: float = None, repeats: int = None) -> dict | None:
    """对一个候选做 N 次握手测量，返回 ip_score.summarize() 的评分字典。

    三个约束：
      1) 单次超时默认取 `_EDGE_PROBE_TIMEOUT`；
      2) 整体受 `_IP_SCORE_BUDGET` 约束，超预算就用已有样本收敛（不无限拖启动）；
      3) 连续两次失败即提前放弃——坏 IP 再测也没意义，省下的时间给好候选。
    """
    n = max(1, int(repeats or _IP_SCORE_REPEATS))
    single = float(timeout if timeout is not None else _EDGE_PROBE_TIMEOUT)
    deadline = time.monotonic() + _IP_SCORE_BUDGET
    samples: list = []
    streak = 0
    for i in range(n):
        left = deadline - time.monotonic()
        if left <= 0.2 and samples:
            break
        lat = await _probe_ip_latency(ip, port, hostname, path,
                                      timeout=min(single, max(0.5, left)))
        samples.append(lat)
        if lat is None:
            streak += 1
            if streak >= 2 and i < n - 1:
                samples.extend([None] * (n - i - 1))   # 补齐为失败，提前收敛
                break
        else:
            streak = 0
        if i < n - 1:
            await asyncio.sleep(_IP_SCORE_GAP)
    return ip_score.summarize(samples)


async def _probe_ip_burst(ip: str, port: int, hostname: str, path: str,
                          timeout: float = None, samples: int = None) -> dict | None:
    """启动期专用：N 次握手**同时**发起，再汇总成评分（v1.19.9.5）。

    与 `_probe_ip_metric` 的唯一区别是采样方式，动机是墙钟：
      - `_probe_ip_metric` 串行采样 + `_IP_SCORE_GAP` 间隔，适合衡量抖动
        （p90 只有在样本错开时才代表抖动），全池复核与换边都用它；
      - 这里并发发起，因为端口就绪前唯一硬指标是"多久能用"。
        两次串行握手 ≈ 2×RTT + 0.2s 间隔 = 实测 2.26s；并发后 1.04–1.16s。
        两次采样仍能排除"一次走运"（两条独立 TCP 连接，失败也独立发生）。

    代价：并发采样会低估抖动（两个样本落在同一时刻）。启动出口只是临时决定，
    抖动由后台 `_startup_score`（串行 5 次采样、全池）复核，故代价可接受。
    别把这里换成串行——那就退回 2.2s 的启动评分。
    """
    n = max(1, int(samples or _BOOTSTRAP_REPEATS))
    tmo = float(timeout if timeout is not None else _EDGE_PROBE_TIMEOUT)
    got = await asyncio.gather(
        *[_probe_ip_latency(ip, port, hostname, path, timeout=tmo) for _ in range(n)],
        return_exceptions=True)
    return ip_score.summarize([g if isinstance(g, float) else None for g in got])


async def pick_ip(
    hostname: str,
    port: int,
    path: str,
    candidates: list[str],
    prefer: list[str] | None = None,
    exclude: set[str] | None = None,
    prefer_colo: list[str] | None = None,
) -> tuple[str | None, dict | None]:
    """两阶段优选：先并发读 colo 拿地区，按偏好排序后再做 WS 握手验证

    prefer      国家偏好（COLO_COUNTRY 的值，如 ["US", "JP"]），靠前的优先
    prefer_colo 机房偏好（colo 代码，如 ["SEA", "SFO", "LAX"]），靠前的优先。
                为 None 时退回模块级 PREFER_COLO（默认洛杉矶优先）。
    返回 (ip, info)；全部失败返回 (None, None)
    """
    if not candidates:
        return None, None

    infos = await asyncio.gather(
        *[asyncio.create_task(_probe_info(ip, port, hostname)) for ip in candidates],
        return_exceptions=True,
    )
    # v1.19.2：colo 是「软信号」，不是准入门槛。
    # 旧实现把 info 失败的候选直接剔除——可 /cdn-cgi/trace 会被 CF 限流（429）
    # 或超时，于是"trace 没成功"被当成"这个 IP 不可用"，而它可能正是最快的那个。
    # 现在保留全部候选：没有 colo 的只是排在有 colo 的后面（sort_key / colo_key
    # 对空 colo 天然沉底），机房惩罚对它不生效，其余照常参与评分。
    # 只有全员都拿不到 colo 时才回落到 TCP 指纹分组——那比"完全没有机房信息"更有用。
    reachable = [(ip, info if isinstance(info, dict) else {})
                 for ip, info in zip(candidates, infos)]
    if not any(info for _, info in reachable):
        # /cdn-cgi/trace 被拦、超时或限流，并不代表 WS 隧道不通。
        # 早期直接返回 None 会让切换逻辑误报「没有可用边缘 IP」，
        # 即使候选 IP 握手正常也全部放弃——实测会直接导致请求大面积超时。
        #
        # v1.19.0（P1-1）：这里不再"按原始顺序逐个握手"（那等于抽签，且顺序
        # 与机房无关）。改为先用 TCP 延迟做指纹分组：同机房的 IP 之间 RTT
        # 通常相差 < 30ms，跨机房是数十到数百毫秒。只在最快那一档里挑，
        # 拿不到 colo 也不会挑到异地机房。
        lats = await asyncio.gather(*[_probe_tcp_ms(ip, port, timeout=1.2)
                                      for ip in candidates])
        pairs = [(lat, ip) for ip, lat in zip(candidates, lats)
                 if isinstance(lat, (int, float))]
        if not pairs:
            # TCP 指纹也全失败。不能就此判"无可用 IP"——宁可逐个握手再试一遍，
            # 也不误报（这条兜底本身是 v1.13 的教训：一次误报会让整片请求超时）。
            for ip in candidates:
                if await _probe_ip(ip, port, hostname, path):
                    return ip, {}
            return None, None
        pairs.sort(key=lambda x: x[0])
        best_lat = pairs[0][0]
        same = [ip for lat, ip in pairs if lat - best_lat <= _COLO_FINGER_S]
        for ip in (same or [p[1] for p in pairs])[:4]:
            if await _probe_ip(ip, port, hostname, path):
                return ip, {"_finger": True}
        return None, None

    # 按国家排序：prefer 列表靠前的优先，其次其余可达的
    def country_of(info: dict) -> str:
        return COLO_COUNTRY.get(str(info.get("colo", "")).upper(), "")

    # 排序键一次算好：国家优先级 > 机房优先级 > 原始顺序
    # 被 exclude 的国家直接沉底（但不丢弃，万一全被排除还要能用）
    def sort_key(item: tuple[str, dict]) -> tuple[int, int]:
        c = country_of(item[1])
        if exclude and c in exclude:
            return (10_000, 0)
        if prefer and c in prefer:
            return (prefer.index(c), 0)
        return (len(prefer) if prefer else 0, 0)

    def colo_key(item: tuple[str, dict]) -> int:
        colo = str(item[1].get("colo", "")).upper()
        order = prefer_colo if prefer_colo is not None else PREFER_COLO
        return order.index(colo) if colo in order else len(order)

    ordered = sorted(reachable, key=lambda it: (sort_key(it)[0], colo_key(it)))

    # 只在「国家优先级最高」这一档里比快慢。
    # 跨档比较会让 --prefer-country 失效（用户指定日本却给了美国最快的节点），
    # 因此先按国家档位切出同档集合，再在档内按实测握手耗时排序。
    best_rank = sort_key(ordered[0])[0]
    tier = [it for it in ordered if sort_key(it)[0] == best_rank]
    head = tier[:_EDGE_PROBE_K]
    # 参考机房 = 该档内最优机房。其它机房的候选要背惩罚，见下。
    # v1.19.2：必须取**第一个真的有 colo 的**候选。旧实现取 tier[0]，一旦它恰好
    # 是"trace 被限流、没拿到 colo"的那个（colo_key 会把它沉底，但同一档内
    # 仍可能排首位），ref_colo 就变成空串 → 惩罚整体失效，或 worse：以某个
    # 异地机房为参考，把真正的近机房候选判成"跨机房"。实测出现过因此选中 LAX。
    ref_colo = ""
    for _ip, _info in tier:
        _c = str(_info.get("colo", "")).upper()
        if _c:
            ref_colo = _c
            break
    info_of = {ip: info for ip, info in tier}

    async def _measure(items: list) -> list[tuple[str, dict]]:
        """对一组候选并发评分；跨机房者加惩罚分（软约束，不是硬过滤）。"""
        got = await asyncio.gather(
            *[_probe_ip_metric(ip, port, hostname, path) for ip, _ in items])
        out: list[tuple[str, dict]] = []
        for (ip, _info), m in zip(items, got):
            if isinstance(m, dict):
                colo = str(info_of.get(ip, {}).get("colo", "")).upper()
                if ref_colo and colo and colo != ref_colo:
                    m = dict(m)
                    m["score"] = round(m["score"] + _COLO_PENALTY_MS, 1)
                    m["colo_pen"] = colo
                out.append((ip, m))
        return out

    # ---- v1.19.0（P0-1）：多指标评分替代"单次最快" ----
    # 依据：同一 IP 连续握手的方差比候选之间的真实差距大一个量级，
    # 单次取最小等于抽签（见 ip_score.py 顶部说明）。
    metrics = await _measure(head)
    if metrics and ip_score.need_expand(metrics) and len(tier) > len(head):
        # 冠亚军差距还在噪声内 -> 扩样到下一批候选再判一次
        metrics.extend(await _measure(tier[len(head):_IP_SCORE_MAX_CAND]))
    best = ip_score.pick_best(metrics)
    if best is not None:
        ip, m = best
        info = dict(info_of.get(ip) or {})
        # 留证：完整评分进日志，便于回答"为什么选了它"
        info["_probe_ms"] = m["p50"]
        info["_probe_n"] = len(metrics)
        info["_score"] = m["score"]
        info["_p50"] = m["p50"]
        info["_p90"] = m["p90"]
        info["_loss"] = m["loss"]
        info["_repeats"] = m["n"]
        return ip, info

    # 评分全部失败（多为边缘整体抖动）：退回逐个握手，给较宽松的上限
    for ip, info in ordered:
        if await _probe_ip(ip, port, hostname, path):
            return ip, info
    return None, None


async def pick_ip_fast(hostname: str, port: int, path: str,
                       candidates: list[str], timeout: float = 4.0,
                       info_timeout: float | None = None,
                       repeats: int = 1):
    """故障切换专用：小候选集并发握手，最多等 timeout 秒。

    启动优选可以慢慢比较机房与延迟；运行期换边不行——它持有换边锁，
    逐个探测 20+ 候选会把所有请求一起堵死。这里只回答"现在谁能用"，
    不做机房信息与延迟排序，信息探测失败也不影响结果。

    info_timeout 独立于 timeout（v1.13.5）：信息探测只用于打印落地机房，
    却和"能不能用"共用 4 秒预算。看门狗换边时用户已经在等，这 4 秒是白等的
    ——实测一次换边叠加探测后整页可达 22 秒。调用方可把它压到 1 秒。

    repeats（v1.19.0）：默认 1 = 保持"单次最快"（运行期换边要快）；
    启动路径传 2，让"两个固定 IP 里挑一个"也有基本的抗噪能力——
    2 次测量足以排除"一次走运"，而成本只多一个握手。
    """
    if not candidates:
        return None, None
    if repeats and repeats > 1:
        got = await asyncio.gather(
            *[_probe_ip_metric(ip, port, hostname, path, timeout=timeout,
                               repeats=repeats) for ip in candidates])
        metrics = [(ip, m) for ip, m in zip(candidates, got) if isinstance(m, dict)]
        best = ip_score.pick_best(metrics)
        if best is None:
            return None, None
        ip, m = best
        try:
            # 评分路径已经花了多个握手，info 探测再压到 1s 会大概率领不到 colo，
            # 而 colo 是跨机房约束（P1-1）的输入——宁可多等 1.5s 也要拿到。
            info = await asyncio.wait_for(
                _probe_info(ip, port, hostname),
                timeout=max(2.5, info_timeout or 0.0))
        except Exception:
            info = None
        info = dict(info or {})
        info["_probe_ms"] = m["p50"]
        info["_probe_n"] = len(metrics)
        info["_score"] = m["score"]
        info["_p50"] = m["p50"]
        info["_p90"] = m["p90"]
        info["_loss"] = m["loss"]
        info["_repeats"] = m["n"]
        return ip, info
    lats = await asyncio.gather(
        *[_probe_ip_latency(ip, port, hostname, path, timeout=timeout)
          for ip in candidates],
        return_exceptions=True,
    )
    ok = [(lat, ip) for ip, lat in zip(candidates, lats)
          if isinstance(lat, (int, float))]
    if not ok:
        return None, None
    ok.sort(key=lambda item: item[0])
    lat, ip = ok[0]
    try:
        info = await asyncio.wait_for(_probe_info(ip, port, hostname),
                                      timeout=timeout if info_timeout is None else info_timeout)
    except Exception:
        info = None
    info = dict(info or {})
    info["_probe_ms"] = round(lat * 1000, 1)
    info["_probe_n"] = len(ok)
    return ip, info


def _save_config(cfg: dict) -> None:
    """写回 config.json（保留中文、缩进 2）"""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[tunnel] 写入配置失败：{e}", flush=True)


def _safe_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


async def cmd_list_exits(candidates: list[str], hostname: str, port: int, path: str) -> list[tuple]:
    """探测全部候选边缘 IP，列出「出口机房 / 出口国家 / 握手结果 / 延迟」

    返回按延迟升序的行，供上层打印或让用户挑选。
    """
    async def probe_one(ip: str):
        t0 = time.time()
        info = await _probe_info(ip, port, hostname)
        rtt = time.time() - t0
        if not info:
            return (ip, "", "", False, rtt)
        ok = await _probe_ip(ip, port, hostname, path)
        colo = str(info.get("colo", "")).upper()
        return (ip, colo, COLO_COUNTRY.get(colo, "?"), ok, rtt)

    rows = await asyncio.gather(*[probe_one(ip) for ip in candidates], return_exceptions=False)
    rows = [r for r in rows if isinstance(r, tuple)]
    rows.sort(key=lambda r: (not r[3], r[4]))
    return rows


def _pad(text: str, width: int) -> str:
    """按“显示宽度”补空格：中文算 2 列，避免表格错行"""
    w = sum(2 if ord(c) > 0x2E80 else 1 for c in text)
    return text + " " * max(0, width - w)


def print_exits(rows: list[tuple]) -> None:
    print()
    print("  " + _pad("序号", 6) + _pad("边缘 IP", 17) + _pad("机房", 7)
          + _pad("出口国家", 10) + _pad("握手", 6) + "延迟")
    print("  " + "-" * 56)
    for i, (ip, colo, country, ok, rtt) in enumerate(rows, 1):
        print("  " + _pad(str(i), 6) + _pad(ip, 17) + _pad(colo or "-", 7)
              + _pad(country or "-", 10) + _pad("通" if ok else "断", 6)
              + f"{int(rtt * 1000):>5} ms")
    print("  " + "-" * 56)
    print("  提示：「通」= 已完成 WebSocket 握手，可直接作为出口；「断」= 该 IP 当前不可用。")
    print()


def seal(data: bytes) -> bytes:
    """加密（CIPHER 为空时原样返回，即明文模式）"""
    return CIPHER.seal(data) if CIPHER is not None else data

def unseal(data: bytes) -> bytes:
    """解密并校验完整性；失败抛 ValueError"""
    return CIPHER.unseal(data) if CIPHER is not None else data


_TCP_BUF_KB = 0        # 0 = 不改动系统默认（回滚只需把它置 0）


def _tune_socket(writer) -> None:
    """放大上游连接的收发缓冲。

    为什么需要：这条链路是「境内 -> Cloudflare 边缘」的高 RTT 长途，
    实测 RTT 200-300ms。系统默认接收窗口在丢包时会迅速塌缩，
    吞吐被压到 10-40 KB/s，而握手只要 1-3 秒——慢的不是建连，是持续传输。
    加大缓冲能让窗口恢复到可用的量级，是这条链路上代价最小的一处调优。
    """
    if _TCP_BUF_KB <= 0:
        return
    try:
        sock = writer.get_extra_info("socket")
        if sock is None:
            return
        n = int(_TCP_BUF_KB) * 1024
        for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            sock.setsockopt(socket.SOL_SOCKET, opt, n)
    except Exception:
        pass


async def open_ws(upstream: str, ip: str | None = None):
    """只建立 TCP + WebSocket，不绑定目标；失败时负责释放已打开的 socket。

    v1.18：新增 ip 参数，供「双路竞速」在同一条请求上并行拨两个边缘。
    不传时沿用全局 ACTIVE_IP（原有行为一字未改）。
    """
    u = urlsplit(upstream)
    secure = u.scheme == "wss"
    hostname = u.hostname or ""
    p = u.port or (443 if secure else 80)
    ctx = ssl.create_default_context() if secure else None
    writer = None
    try:
        # 有优选 IP 就直连 IP，绕开被污染的 DNS；Host 头仍用真实域名供 CF 路由
        target = ip or ACTIVE_IP or hostname
        via_ip = bool(ip or ACTIVE_IP)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                target, p, ssl=ctx, server_hostname=hostname if secure else None
            ),
            timeout=_WS_CONNECT_TIMEOUT,
        )
        _tune_socket(writer)
        # 用 IP 连接时 Host 不能带端口，否则 CF 按 IP:port 匹配不到 Worker 路由
        host_header = hostname if via_ip else f"{hostname}:{p}"
        # query 必须带上：/direct?mux=1 的 mux 标记就靠它区分单流与多路复用。
        # （第一版只传了 u.path，于是 mux 请求落进了单流分支，报 "invalid target"）
        path = u.path or "/tunnel2"
        if u.query:
            path = f"{path}?{u.query}"
        await asyncio.wait_for(
            ws.client_handshake(reader, writer, host_header, path),
            timeout=_WS_HANDSHAKE_TIMEOUT,
        )
        return reader, writer
    except BaseException:
        # 包含任务取消：预热池在边缘切换时会取消正在进行的建连。
        _safe_close(writer)
        raise


async def bind_tunnel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      token: str, host: str, port: int) -> None:
    """在一条尚未使用的 WS 上发送 conn 指令并等待 ok。"""
    # 加密模式下不再把令牌放进报文——持有正确密钥本身即是鉴权
    payload = {"t": "conn", "host": host, "port": port}
    if CIPHER is None:
        payload["token"] = token
    hello = json.dumps(payload).encode()
    opcode = ws.OP_BIN if CIPHER is not None else ws.OP_TEXT
    writer.write(ws.encode_frame(seal(hello), opcode, mask=True))
    await writer.drain()

    try:
        opcode, raw = await asyncio.wait_for(ws.read_frame(reader), timeout=22.0)
    except asyncio.TimeoutError:
        # 无外层 wait_for 的调用点（如 handle 主路径直接 open_tunnel）必须
        # 自己兜底：Worker 收下 WS 却迟迟不回 ack 时不能把连接无限挂住。
        raise RuntimeError("隧道握手超时：Worker/落点 22 秒内未返回 ack") from None
    except asyncio.IncompleteReadError:
        # v1.13.5：令牌不匹配时落点会在解不开 hello 的那一刻直接关闭连接，
        # 原实现把这里冒出的 IncompleteReadError 原样打印成
        # "0 bytes read on a total of 1 expected bytes"，对定位毫无帮助。
        # 这两个原因是这条链路 99% 的失败来源，直接写清楚。
        raise TargetRejected(
            "落点在握手阶段关闭了连接：令牌与落点不一致，"
            "或落点未启用加密模式（路径应为 /tunnel2）") from None
    if opcode in (ws.OP_TEXT, ws.OP_BIN):
        try:
            payload_b = unseal(raw)
        except ValueError:
            # v1.15.0：中继改成透明转发后，落点在「拿到令牌之前」就失败的两种情况
            # （未配置 TUNNEL_TOKEN、请求路径不是 /tunnel2）会回一个**明文** JSON。
            # 加密模式下这一帧本来就解不开，但它是配置错误的唯一线索：
            # 直接抛出去，用户只会看到一句「认证失败」，然后去怀疑令牌。
            try:
                plain = json.loads(raw.decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise
            msg = plain.get("msg") if isinstance(plain, dict) else ""
            raise TargetRejected(
                f"落点拒绝了连接（明文提示，通常是落点侧配置问题）：{msg or plain}") from None
    else:
        payload_b = raw
    try:
        ack = json.loads(payload_b.decode() or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        ack = {}
    if ack.get("t") != "ok":
        raise TargetRejected(ack.get("msg") or "落点拒绝了连接")
    # 只有 /direct 被 Worker 改走公用反代时，ack 里才带 proxy —— 那台反代
    # 的地址是 Worker 的内置表里选的，客户端本来永远看不到；既然它主动报了，
    # 就记下来给总览显示（"到底借用了哪台服务器"）。
    _via = str(ack.get("proxy") or "").strip()
    if _via:
        _LEG_NODE[host] = _via


_STATUS_SEEN: dict[str, float] = {}
_STATUS_MIN_GAP = 0.6        # 同一个「站点+腿+结果」0.6 秒内只报一次：既防刷屏，又让总览实时信息跟上每次访问


def _landing_idx_of(host: str) -> int:
    """本次连接用的是落点池里的第几个（0 基）。

    多落点时入口 URL 带 `?lp=N`，N 就是 Worker 该去取的 LANDING_URLS[N]；
    只有一个落点时不带参数，那就是当前活动落点。
    """
    url = _LEG_URL.get(host, "")
    if url:
        for kv in (urlsplit(url).query or "").split("&"):
            k, _, v = kv.partition("=")
            if k == "lp":
                try:
                    return int(v)
                except ValueError:
                    break
    return _active_landing()


def _landing_success(host: str) -> None:
    """真实走落点的请求拿到首字节：该落点健康，清零连续失败并解除冷却。"""
    global LANDING_COOL_UNTIL
    idx = _landing_idx_of(host)
    _LANDING_OK[idx] = True
    _LANDING_FAILS.pop(idx, None)
    if LANDING_COOL_UNTIL and all(_LANDING_OK.get(i, True)
                                  for i in range(len(LANDINGS))):
        LANDING_COOL_UNTIL = 0.0
        print("[tunnel] 真实请求经落点成功，解除冷却，CF 站点回到落点", flush=True)


def _landing_failure(host: str, exc: BaseException) -> None:
    """真实走落点的隧道建连失败才降级；目标侧拒绝（TargetRejected）不算。

    只有传输层失败（WS 握手 502/503、连接被关闭、超时）连续达到
    `_LANDING_FAIL_TRIES` 次，才判该落点不可用：多落点切下一个，整池全部
    不可用才冷却 `_LANDING_COOL_SEC` 秒、期间 CF 站点改走公用反代；成功一次即清零。
    """
    global LANDING_COOL_UNTIL
    if isinstance(exc, TargetRejected):
        return
    idx = _landing_idx_of(host)
    now = time.monotonic()
    # 冷却到期后的第一次复探：该落点上一轮已被判不可用（_LANDING_OK=False），
    # 一次真实失败就立刻重新冷却。旧逻辑要求再连撞 3 次，于是每 180s 到期后
    # 又要有 3 个用户请求先吃 502 才再次降级，日志里表现为冷却反复被撞开。
    was_bad = _LANDING_OK.get(idx, True) is False
    fails = [t for t in _LANDING_FAILS.get(idx, [])
             if now - t <= _LANDING_FAIL_WINDOW]
    fails.append(now)
    if len(fails) < _LANDING_FAIL_TRIES and not was_bad:
        _LANDING_FAILS[idx] = fails
        return
    _LANDING_FAILS.pop(idx, None)
    _LANDING_OK[idx] = False
    total = len(LANDINGS)
    if total and all(not _LANDING_OK.get(i, True) for i in range(total)):
        if not _landing_cooling():
            LANDING_COOL_UNTIL = now + _LANDING_COOL_SEC
            print(f"[tunnel] 落点 {total} 个真实建连均连续失败"
                  f"（Worker→落点不可达或落点异常）→ {int(_LANDING_COOL_SEC)}s 内 CF 站点"
                  f"改走公用反代", flush=True)
    else:
        print(f"[tunnel] 落点 #{idx + 1} 连续 {_LANDING_FAIL_TRIES} 次真实建连失败，"
              f"切换到落点 #{_active_landing() + 1}", flush=True)


def _node_label(host: str, kind: str, ip: str = "") -> str:
    """这次连接实际落在哪个节点上 —— 总览「实时信息」里括号中的那一段。

    三种腿的"节点"含义不同，不能一律写成 IP：
      · landing : 落点池下标 → 用户给它起的名字 + 落点主机名。落点真实地址
                  只有 Worker 侧知道，客户端手里是 LANDINGS 里的 /health 主机，
                  取它的域名已经足够区分"是哪一个"。
      · proxy   : 反代地址表内置在 Worker 里，客户端看不到 —— 但 Worker 在 ack
                  的 `proxy` 字段里回了**实际改用的那台**，照抄即可。
      · edge    : 本机连的是哪个 Cloudflare 边缘 IP（优选 IP / 竞速胜者）。
      · direct  : 没经过软件，没有"节点"可言，留空。

    返回值里不允许出现 `|`：它是状态行的分隔符，混进去会把后面几段全部错位。
    """
    if kind == "landing":
        i = _landing_idx_of(host)
        lab = LANDING_LABELS[i] if 0 <= i < len(LANDING_LABELS) else ""
        dom = urlsplit(LANDINGS[i]).hostname if 0 <= i < len(LANDINGS) else ""
        return " · ".join(x for x in ((lab or f"落点 {i + 1}"), dom or "") if x)
    if kind == "proxy":
        return _LEG_NODE.get(host, "")
    if kind == "edge":
        return ip or ACTIVE_IP or ""
    return ""


# 每条连接对应的客户端进程（出站程序名 + exe 完整路径），只给总览「实时信息」用。
# handle() 在入口把 (peer, listen_port) 放进 ContextVar；真正要发 [status] 时
# 才反查 PID / exe（懒解析 + 每条连接内缓存），被节流掉的重复请求零额外开销。
_STATUS_PEER: contextvars.ContextVar = contextvars.ContextVar(
    "edgecat_status_peer", default=None)
_STATUS_CLIENT: contextvars.ContextVar = contextvars.ContextVar(
    "edgecat_status_client", default=None)


def _status_client_info() -> tuple[str, str]:
    cached = _STATUS_CLIENT.get()
    if cached is not None:
        return cached
    proc, path = "", ""
    peer = _STATUS_PEER.get()
    if peer:
        try:
            _pid, exe = proxy_acl.client_peer_info(peer[0], peer[1])
            if exe:
                proc, path = os.path.basename(exe), exe
        except Exception:
            pass
    out = (proc, path)
    _STATUS_CLIENT.set(out)
    return out


def _emit_status(host: str, kind: str, ok: bool, ms: float = 0.0,
                 note: str = "", node: str = "",
                 min_gap: float | None = None) -> None:
    """给总览「实时信息」发一条结构化事件。

    为什么单独打一行而不是让 GUI 去解析中文日志：日志文案会因版本改动，
    而这一行是契约。格式固定
    `[status] host|kind|ok|ms|note|node|proc|path`，
    GUI 只认这种行，其余一律丢弃。proc/path 是 v1.0.3 追加的第 7/8 段
    （出站程序名与完整路径）：旧 GUI 只读前 6 段不受影响；新 GUI 遇旧客户端
    的 6 段时自动当作空。所有字段都不允许出现 `|` 或换行，防止错列。

    `min_gap` 给直连用：隧道连接天然稀疏（一次导航几十条），0.6 秒节流够用；
    直连的一屏网页能有上百条，用 0.6 秒会让日志被直连淹没，隧道记录反而被
    挤出 GUI 的读取窗口。直连传更长的间隔（见 _log_direct）。
    """
    # 每个字段都可能来自外部输入（host 取自请求头，note 是异常类名/说明）：
    # 统一清掉 `|` 与换行再做定长截断，既防错列也防伪造整行日志。
    def _clean(s: str, limit: int) -> str:
        return (str(s or "").replace("|", "/")
                .replace("\r", " ").replace("\n", " ")[:limit])

    host = _clean(host, 120)
    kind = _clean(kind, 20)
    note = _clean(note, 80)
    node = (node or "").replace("|", "/")[:60]
    key = f"{host}|{kind}|{ok}|{note}|{node}"
    now = time.time()
    gap = _STATUS_MIN_GAP if min_gap is None else float(min_gap)
    if now - _STATUS_SEEN.get(key, 0.0) < gap:
        return
    if len(_STATUS_SEEN) > 400:
        _STATUS_SEEN.clear()
    _STATUS_SEEN[key] = now
    proc, exe_path = _status_client_info()
    proc = _clean(proc, 40)
    exe_path = _clean(exe_path, 240)
    print(f"[status] {host}|{kind}|{1 if ok else 0}|{int(ms)}|{note}|{node}"
          f"|{proc}|{exe_path}", flush=True)


def _note_leg_time(kind: str, dt: float) -> None:
    """记录该条腿的建连耗时 EWMA（auto 模式下非 AI 站点据此择优）。"""
    if kind not in _LEG_EWMA or dt <= 0:
        return
    _LEG_SAMPLES[kind] += 1
    if _LEG_SAMPLES[kind] == 1:
        _LEG_EWMA[kind] = dt
    else:
        _LEG_EWMA[kind] = ((1 - _EWMA_ALPHA) * _LEG_EWMA[kind]
                           + _EWMA_ALPHA * dt)


async def open_tunnel(upstream: str, token: str, host: str, port: int,
                      ip: str | None = None):
    """与落点建立隧道：WS 握手 -> 发送 conn 指令 -> 等待 ok。

    v1.18：ip 透传给 open_ws，支持双路竞速；不传时行为与旧版一致。
    v5：顺手记下这条腿的建连耗时（EWMA）并给总览发一条实时信息。
    """
    kind = _LEG_KIND.get(host, "landing")
    t0 = time.monotonic()
    reader, writer = await open_ws(upstream, ip=ip)
    try:
        await bind_tunnel(reader, writer, token, host, port)
    except BaseException as exc:
        _safe_close(writer)
        _emit_status(host, kind, False, (time.monotonic() - t0) * 1000,
                     type(exc).__name__, _node_label(host, kind, ip or ""))
        raise
    dt = time.monotonic() - t0
    _note_leg_time(kind, dt)
    _emit_status(host, kind, True, dt * 1000, node=_node_label(host, kind, ip or ""))
    return reader, writer


class WarmTunnelPool:
    """复用已完成 WS 握手、但尚未发送 conn 的连接。

    池中的连接没有目标语义，因此借出后可以安全绑定任意 host/port，既兼容现有
    Worker 协议，也不会引入跨目标数据串流或 POST 重放。借出和边缘切换都会触发
    补建；坏连接与长时间空闲连接只在借出前剔除，不影响已承载业务的连接。
    """

    def __init__(self, size: int, connector, idle_ttl: float = 50.0,
                 adaptive: bool = True):
        self.size = max(0, int(size))
        self.connector = connector
        # v1.15.0：Worker 改成透明中继后，池里的连接在**建好的那一刻**就已经在落点上
        # 挂着了（旧 Worker 要等客户端发 hello 才去连落点，池里躺着的只是一条到 CF 的
        # 空 WS）。落点等首帧只等 20s，所以空闲上限必须压在它以内，
        # 否则借出去的是落点早就关掉的死连接，表现为「池里明明有连接却报令牌错误」。
        self.idle_ttl = min(float(idle_ttl), 12.0)
        self._idle: list[tuple[float, asyncio.StreamReader, asyncio.StreamWriter]] = []
        self._tasks: set[asyncio.Task] = set()
        self._started = False
        self._closed = False
        self._generation = 0
        # 预热失败必须退避：否则每次借出/失败都立刻补 4 条握手，
        # 在边缘抖动时会持续放大请求量并触发 CF 侧限流，反而拖垮正常业务。
        self._fill_fail_until = 0.0
        self._fail_streak = 0
        # ---- 自适应扩容（v1.15.0）----
        # 常驻池在稀疏访问下是净亏损：idle_ttl 只有 12s（落点等首帧只等 20s，
        # 超出会被对端关掉），所以哪怕每分钟只有 1 个请求，4 条连接也会每
        # 12 秒重建一次 = 每分钟 20 次 WS 升级，每次都是一次 Worker 请求配额。
        # 现在池大小跟住「最近 10s 的真实请求数」，30s 无请求直接停止预热；
        # 有请求时自动回升——密集访问仍有池，稀疏访问不再白建。
        # adaptive=False 保留旧语义（常驻 size 条），供回归测试与排障时对照。
        self.adaptive = bool(adaptive)
        self._target = (1 if self.size > 0 else 0) if self.adaptive else max(0, self.size)
        self._recent: list[float] = []
        self._shrink_task: "asyncio.Task[None] | None" = None

    _ADAPT_WINDOW = 10.0     # 用这个窗口内的请求数估算并发压力
    # v1.19.9.1：30s → 300s。一个页面就有 48 个资源、6 个域名，每条隧道建连
    # 1.3–2.4s；30s 就把池清空，等于「翻页/连点第二下」又要付一遍完整建连。
    # 300s 的代价只是空闲时多挂 1 条 WS（Render/Worker 侧无额外成本）。
    _ADAPT_IDLE = 300.0      # 无请求超过这个时长就停止预热、清空空闲连接
    _SHRINK_TICK = 5.0       # 空闲检查周期

    @property
    def idle_count(self) -> int:
        return len(self._idle)

    def start(self) -> None:
        if self.size <= 0:
            return
        self._started = True
        self._closed = False
        self._fill()
        if self.adaptive:
            self._shrink_task = asyncio.create_task(self._shrink_loop())

    def _mark_activity(self) -> None:
        """记录一次借出压力，据此调整池目标。"""
        if not self.adaptive or self.size <= 0:
            return
        now = time.monotonic()
        self._recent = [t for t in self._recent if now - t < self._ADAPT_WINDOW]
        self._recent.append(now)
        # 池大小跟住最近的并发压力：至少 1 条（保住首访加速），至多用户配置值
        want = min(self.size, max(1, len(self._recent)))
        if want != self._target:
            self._target = want

    async def _shrink_loop(self) -> None:
        """空闲收缩：长时间没有请求就停止预热，把 WS 升级次数降到 0。"""
        while not self._closed:
            await asyncio.sleep(self._SHRINK_TICK)
            if self._closed:
                return
            last = self._recent[-1] if self._recent else 0.0
            if time.monotonic() - last < self._ADAPT_IDLE or self._target == 0:
                continue
            self._target = 0
            dropped = 0
            while self._idle:
                _, _, writer = self._idle.pop()
                _safe_close(writer)
                dropped += 1
            if dropped:
                print(f"[tunnel] 连接池空闲 {self._ADAPT_IDLE:g}s，停止预热并关闭 "
                      f"{dropped} 条（有请求时自动恢复）", flush=True)

    def _fill(self) -> None:
        if not self._started or self._closed:
            return
        if time.monotonic() < self._fill_fail_until:
            return
        want = min(self.size, max(0, self._target))
        active = sum(1 for task in self._tasks if not task.done())
        for _ in range(max(0, want - len(self._idle) - active)):
            task = asyncio.create_task(self._warm(self._generation))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _warm(self, generation: int) -> None:
        conn = None
        try:
            conn = await self.connector()
            if self._closed or generation != self._generation:
                _safe_close(conn[1])
                return
            self._idle.append((time.monotonic(), conn[0], conn[1]))
            self._fail_streak = 0
            self._fill_fail_until = 0.0
        except asyncio.CancelledError:
            if conn is not None:
                _safe_close(conn[1])
            raise
        except Exception as exc:
            if conn is not None:
                _safe_close(conn[1])
            if generation == self._generation and not self._closed:
                self._fail_streak += 1
                delay = min(30.0, 2.0 ** min(self._fail_streak, 5))
                self._fill_fail_until = time.monotonic() + delay
                if self._fail_streak == 1:
                    print(f"[tunnel] 连接池预热失败 -> {type(exc).__name__}: {exc}"
                          f"（退避 {delay:g}s，正常请求不受影响）", flush=True)
                elif self._fail_streak in (4, 8, 16):
                    print(f"[tunnel] 连接池预热连续失败 {self._fail_streak} 次，"
                          f"退避 {delay:g}s", flush=True)

    async def acquire(self):
        """取一条可用空闲连接；池空返回 None，由调用方走原有建连路径。"""
        self._mark_activity()
        self._fill()
        while self._idle:
            born, reader, writer = self._idle.pop(0)
            expired = time.monotonic() - born >= self.idle_ttl
            if expired or writer.is_closing() or reader.at_eof():
                _safe_close(writer)
                continue
            self._fill()
            return reader, writer
        # 队列里可能全是坏连接；剔除后也要立即补建，而非等下一次请求。
        self._fill()
        return None

    def reset(self) -> None:
        """边缘切换后作废旧连接，避免把不同边缘的连接混进池中。"""
        self._generation += 1
        # 换边缘后立刻允许为新边缘预热，不受旧边缘的退避窗口影响
        self._fill_fail_until = 0.0
        self._fail_streak = 0
        while self._idle:
            _, _, writer = self._idle.pop()
            _safe_close(writer)
        for task in list(self._tasks):
            task.cancel()
        if self._started and not self._closed:
            asyncio.get_running_loop().call_soon(self._fill)

    async def close(self) -> None:
        self._closed = True
        self._started = False
        if self._shrink_task is not None:
            self._shrink_task.cancel()
            await asyncio.gather(self._shrink_task, return_exceptions=True)
            self._shrink_task = None
        self.reset()
        tasks = list(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


# ---- L2 自连（Worker 自己出站到目标，不经落点）----
# 入口是 Worker 的 /direct：Worker 用 cloudflare:sockets 的 connect() 直接连目标。
# 好处是不占落点带宽/并发，也不把目标告诉落点；代价有三条，都是平台硬限制：
#   · 连不了 Cloudflare 自己的 IP 段 -> 托管在 CF 的站（chatgpt.com/claude.ai/...）
#     必然失败，会回一条 err，这里自动降级到 L3 落点；
#   · 目标域名对 Cloudflare 可见（中继模式下不可见），所以只对白名单站点启用；
#   · 一请求一连接，Worker 不能跨请求复用（官方：TCP socket 不能在全局作用域创建）。
# 因此**默认关闭**，只按列表启用（--l2-host 或 config 的 l2_hosts），
# 且必须先探测到 /direct 真的存在（旧 Worker 没有这个入口）。
# 任何失败都降级回 L3 落点，不改变"能打开"这个底线目标。
#
# 历史教训（v1.15.0 为什么把开关写死 False）：
#   线上旧 Worker 的 /tunnel 确实活着，但它是**明文协议入口**，不是自连开关——
#   加密帧被回 1008 bad hello；明文 hello 能通，但响应里 route=landing，仍转落点；
#   追加 route/direct/mode 字段全被忽略，路由由 Worker 单方决定。
#   v1.16.0 因此在 Worker 侧新增独立入口 /direct，而不是给中继加参数。
UPSTREAM_L2 = ""
L2_HOSTS: list[str] = []
L2_DENY: list[str] = []   # 手工排除：即使不是 CF 站，也不走 /direct（目标反爬严格时用）
L2_SUPPORTED = False   # 启动时由 _l2_probe_and_report() 探测 /direct 后置位
_L2_SEEN: set[str] = set()


def _derive_l2_upstream(upstream: str, proxy: bool | None = None,
                        us: bool = False) -> str:
    """把落点入口换成 Worker 自连入口：/tunnel2 -> /direct。

    只认 /tunnel2 与 /tunnel 两种上游；其它路径（自建落点等）不推导，
    避免把"落点根本不是 Worker"的场景误接到一个不存在的路径上。

    v1.21：公用反代开关打开时再带上 proxy=1。放在这里而不是每次建连时拼，
    是因为单流、竞速、预热池等几路都从 UPSTREAM_L2 取地址，
    改一处就全覆盖，不会漏掉某条支线。

    v5：proxy 改成可显式传入 —— 三策略下「同一次运行里有的站走反代、有的不走」，
    全局开关已经不够用了。传 None 时沿用旧的全局 PROXYIP_ON 行为。
    `us=1` 只对 AI 目标加，让 Worker 把美国反代排到候选首位：反代节点地区不可控，
    香港节点会被 OpenAI 当 VPN 直接 403（实测 6/6）。
    """
    u = urlsplit(upstream)
    path = (u.path or "").rstrip("/")
    if path not in ("/tunnel2", "/tunnel"):
        return ""
    want_proxy = PROXYIP_ON if proxy is None else bool(proxy)
    q = [x for x in (u.query or "").split("&") if x]
    have = {x.split("=")[0] for x in q}
    if want_proxy and "proxy=1" not in q:
        q.append("proxy=1")
    if want_proxy and us and "us=1" not in q:
        q.append("us=1")
    query = f"?{'&'.join(q)}" if q else ""
    return f"{u.scheme}://{u.netloc}/direct{query}"


def _l2_url(host: str, proxy: bool = False, us: bool = False) -> str:
    """该目标走 /direct 时的入口 URL（必要时带 proxy=1 / us=1）。"""
    return _derive_l2_upstream(UPSTREAM, proxy=proxy, us=us) or UPSTREAM_L2


def _proxy_leg_allowed(host: str, port: int) -> bool:
    """自建落点不可用时，本次能否改走公用反代（/direct?proxy=1）。

    限制：
      · LANDING_OFF（明确跳过落点/反代）与 PROXYIP_ON（本来就是反代直走）不走这里；
      · 端口必须 443：公用反代靠 TLS SNI 路由，其它端口送过去也接不上
        （Worker 的 direct() 同样只对 443 启用反代兜底）；
      · Worker 必须支持 /direct（L2_SUPPORTED / UPSTREAM_L2）。
    """
    if LANDING_OFF or PROXYIP_ON or port != 443:
        return False
    return bool(L2_SUPPORTED and UPSTREAM_L2)


def _proxy_leg_url(host: str) -> str:
    """公用反代入口：AI 站带 us=1，让 Worker 优先挑美国节点（香港节点会被判 VPN）。"""
    return _l2_url(host, proxy=True, us=_is_ai_host(host))


def _use_l2(host: str) -> bool:
    """该目标是否走 Worker 自连。只按显式白名单判定，不做 IP 归属猜测。"""
    if not L2_SUPPORTED or not UPSTREAM_L2 or not L2_HOSTS:
        return False
    h = host.lower()
    for x in L2_HOSTS:
        if h == x or h.endswith("." + x):
            return True
    return False


def _log_l2(host: str, port: int) -> None:
    """L2 命中日志去重：一个页面会对同一站并发几十条连接。"""
    key = f"{host}:{port}"
    if key in _L2_SEEN:
        return
    if len(_L2_SEEN) > 200:
        _L2_SEEN.clear()
    _L2_SEEN.add(key)
    print(f"[tunnel] L2 自连 {key}（Worker 出站直连，未经过落点）", flush=True)


# v1.18：白名单 tunnel 的「进程内」降级。白名单不允许写学习表（设计意图优先），
# 但如果某个 /direct 真的长期不通（例如目标搬到了 CF 上），每次都白撞一个 RTT。
# 用一个 5 分钟的进程内惩罚代替持久学习：连续 3 次失败走落点，窗口过后自动重试。
_L2_PENALTY: dict[str, list] = {}     # host -> [连续失败数, 解禁时间]
_L2_PENALTY_HITS = 3
_L2_PENALTY_SEC = 300.0


def _l2_penalized(host: str) -> bool:
    it = _L2_PENALTY.get(host)
    return bool(it and it[1] > time.monotonic())


def _l2_penalize(host: str) -> None:
    now = time.monotonic()
    it = _L2_PENALTY.get(host)
    if not it or it[1] <= now:
        it = [0, 0.0]
    it[0] += 1
    if it[0] >= _L2_PENALTY_HITS:
        it[1] = now + _L2_PENALTY_SEC
        it[0] = 0
        if len(_L2_PENALTY) > 300:
            _L2_PENALTY.clear()
        print(f"[route] {host} 连续 {_L2_PENALTY_HITS} 次 /direct 失败，"
              f"{_L2_PENALTY_SEC:.0f}s 内改走落点（进程内，不写学习表）", flush=True)
    _L2_PENALTY[host] = it


def _direct_flip_allowed(host: str) -> bool:
    """direct 表里的结论是否允许翻转为「需走隧道」。

    为什么要门槛：direct 表是历史观测结论，一次探测失败不足以推翻它。
    浏览器首屏会并发拉起几十个请求，同一个站此刻出现一次「记录可直连但本次
    不通」（边缘抖动 / DNS 瞬时污染 / 目标侧 RST）很常见；一次失败就翻转，
    会让整站被钉进隧道——之后每个请求都白跑一次 1.8s 直连探测。
    改为：同一主域 60 秒内连续 2 次失败才翻转；成功一次即清零。
    """
    key = route_policy.suffix(host)
    now = time.monotonic()
    if len(_DIRECT_FLIP_AT) > 512:
        _DIRECT_FLIP_AT.clear()
    rec = _DIRECT_FLIP_AT.get(key)
    if rec is None or now - rec[1] > _DIRECT_FLIP_WINDOW:
        _DIRECT_FLIP_AT[key] = [1, now]
        return _DIRECT_FLIP_NEED <= 1
    rec[0] += 1
    if rec[0] >= _DIRECT_FLIP_NEED:
        _DIRECT_FLIP_AT.pop(key, None)
        return True
    return False


# ---- 隧道内部选路：/direct（Worker 出站）还是落点（经 Render） ----
# 为什么不能只靠手工白名单：白名单外的站哪怕本可以走 /direct，也一律绕落点，
# 白多一跳新加坡。而落点存在**只有一个理由**——Worker 受平台限制连不了 CF 自有
# IP 段，凡目标托管在 CF 上就必须借落点出站。所以判据应该是「目标是不是 CF」，
# 而不是一张人来维护的域名表。
#
# 判定失败的方向性很重要：宁可漏判（多试一次 /direct，付一个 RTT），
# 也不可误判（永久走落点，且永远不会自愈）。
_CF_CACHE: dict[str, tuple[bool, float]] = {}
_CF_TTL = 900.0
_CF_LOGGED: set[str] = set()


async def _target_is_cf(host: str, port: int) -> bool:
    """目标是否落在 Cloudflare 自有 IP 段。解析失败一律按「非 CF」处理。"""
    now = time.monotonic()
    hit = _CF_CACHE.get(host)
    if hit and now - hit[1] < _CF_TTL:
        return hit[0]
    ips: list[str] = []
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=_DNS_TIMEOUT)
        ips = [i[4][0] for i in infos if i and i[4]]
    except Exception:
        ips = []
    flag = cf_ranges.any_cf(ips)
    if len(_CF_CACHE) > 512:
        _CF_CACHE.clear()
    _CF_CACHE[host] = (flag, now)
    return flag


# Worker 的 connect() 被平台拒绝时，CF 运行时返回的错误特征。
# 命中说明目标是 CF 自有地址（自指回环），换单流 /direct 一样会失败——
# 直接学习成 landing，别再多花一个 RTT。错误文本比 IP 段可靠：
# 官方 ips-v4 只是「给客户配防火墙」的边缘段，不等于 CF 全部地址空间
# （例如 Render dashboard 前置的 216.24.57.0/24 就不在里面）。
_CF_SELF_HINTS = (
    "http-based service",                       # "...consider using fetch instead"
    "cannot connect to the specified address",
    "tcp loop detected",
    "proxy request failed",
)


def _is_cf_self_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(h in low for h in _CF_SELF_HINTS)


async def _decide_edge_route(host: str, port: int, force_landing: bool = False) -> bool:
    """v5：在既有判据之上套「落点策略」，并把选中的入口 URL 记进 _LEG_URL。

    返回值语义没变：True = 走 /direct（数据面裸字节），False = 走落点。
    但「走 /direct」现在有两种成色：
      · edge  —— Worker 自己出站连目标（非 CF 目标，正常情况下）
      · proxy —— Worker 连不上时改走公用反代（CF 托管目标，或 mode=proxyip）
    两者入口 URL 不同（后者带 proxy=1），所以必须在这里就把 URL 定下来。
    """
    base = await _decide_edge_route_base(host, port, force_landing)
    if len(_LEG_URL) > 400:           # 浏览器一天会碰上千个域名，做个手动水位
        _LEG_URL.clear()
        _LEG_KIND.clear()
        _LEG_NODE.clear()             # 与上面两张表同生共死：它按 host 记反代节点
    if not L2_SUPPORTED or not UPSTREAM_L2:
        _LEG_KIND[host] = "landing"
        _LEG_URL[host] = _landing_url(host)
        return False
    if base:
        # proxyip 策略下所有 /direct 入口都带 proxy=1，但那只是**兜底**：
        # 非 AI 目标 Worker 一般能直连成功，真实走的是它自己出站。
        # 标签按目标类型打，别把"带了兜底参数"说成"走了反代"——总览上那句话
        # 用户是当结论看的。
        want_proxy = (LANDING_MODE == "proxyip")
        ai = _is_ai_host(host)
        url = _l2_url(host, proxy=want_proxy, us=(want_proxy and ai))
        _LEG_KIND[host] = "proxy" if (want_proxy and ai) else "edge"
        _LEG_URL[host] = url
        return True
    kind, url = _cf_leg(host)
    _LEG_KIND[host] = kind
    _LEG_URL[host] = url
    # 反代也是 /direct 入口（只是带 proxy=1），数据面同样是裸字节
    return kind == "proxy"


async def _decide_edge_route_base(host: str, port: int,
                                  force_landing: bool = False) -> bool:
    """已确定要走隧道时：True = 走 /direct，False = 走落点。

    判据优先级（自上而下，命中即返回）：
      0. 白名单 static_policy（v1.18，优先级最高，见 static_policy.py）：
         landing -> 落点，edge -> /direct，tunnel -> 跳过全部手工/学习表，
         仅按「目标是否 CF」择优
      1. L2 不可用（旧 Worker / 未配上游）        -> 落点
      2. 手工白名单 l2_hosts                      -> /direct（用户显式指定）
      3. 手工排除 l2_deny                         -> 落点
      4. 学习表 landing（试过、失败了）           -> 落点
      5. 学习表 edge（试过、成了）                -> /direct
      6. force_landing（策略上强制走隧道）        -> 落点
      7. 目标 IP 属 CF 段                         -> 落点（/direct 必被平台拦下）
      8. 其余                                     -> 先试 /direct，失败由调用方降级

    force_landing 的意义：这类目标（境外大模型、探活站）本机 DNS 往往不可用或被污染，
    「查 IP 判 CF」拿不到真话，于是每个站都要白撞一次 /direct 才学会。
    它们实测全部托管在 CF 上，直接走落点即可；**学习表优先于这一条**，
    将来某站搬离 CF、/direct 真的通了，学到 edge 之后就会自动改走自连。
    """
    if not L2_SUPPORTED or not UPSTREAM_L2:
        return False
    # v1.20.2：无落点模式先于一切判据 —— 白名单写着 landing、学习表记着 landing、
    # 目标在 CF 段，最终都只能落到 /direct，否则就是去拨一条不存在的隧道。
    if LANDING_OFF or PROXYIP_ON:
        return True
    # ---- v1.18：白名单优先于一切手工表与学习表 ----
    # 注意顺序：只要白名单给出明确结论（direct / landing），就不该再受
    # 「L2 是否可用」影响——那是通道能力，不是路由意图。tunnel / edge
    # 需要 /direct 通道，因此放在 L2 门之后判断。
    act = ""
    if POLICY is not None and POLICY.enabled:
        act = POLICY.static_action(host)
    if act in ("direct", "landing"):
        return False
    if not L2_SUPPORTED or not UPSTREAM_L2:
        return False
    if act in ("edge", "tunnel"):
        if act == "tunnel" and _l2_penalized(host):
            return False
        # 白名单 tunnel：设计意图是「走隧道且优先自连」，不参考历史结论。
        # 这里**不再查目标是否 CF**：那次 DNS 查询在污染环境下要等到 2s 超时，
        # 而 YouTube / Google 实测都不在 CF 段。真被平台拦下时，
        # /direct 会立刻返回 CF 特有的错误文案，调用方在同一请求内降级落点。
        return True
    if _use_l2(host):
        return True
    if L2_DENY and _in_hostlist(host, L2_DENY):
        return False
    # v1.0.2（修复）：进程内惩罚对"默认先试 /direct"的普通目标也要生效。
    # 旧实现只在白名单 act == "tunnel" 时查 _l2_penalized，普通站连续 3 次
    # /direct 失败后仍每次先撞一遍失败路径，惩罚形同虚设。
    if _l2_penalized(host):
        return False
    if POLICY is not None and POLICY.enabled:
        # v1.20：学习表两段 = landing（二跳落点）/ tunnel（Worker 自连）。
        # landing 优先判定；tunnel 段学到的自连结论要能覆盖 force_landing，
        # 这是站搬离 CF 后自动回到自连的自愈入口。
        learned = POLICY.tunnel_route(host)
        if learned == "landing":
            return False
        if learned == "edge":
            return True
    if force_landing:
        return False
    # v1.19.0（P1-3）：该主域的落点刚刚慢建连过（多半是 Render 实例唤醒），
    # 60s 内改走 /direct。放在白名单与学习表之后是刻意的——用户显式意图
    # 和"试过确实该走落点"的结论，都不该被一次冷启动推翻。
    if _landing_cold(host):
        return True
    if await _target_is_cf(host, port):
        if host not in _CF_LOGGED:
            if len(_CF_LOGGED) > 300:
                _CF_LOGGED.clear()
            _CF_LOGGED.add(host)
            print(f"[route] {host} 在 Cloudflare 网段（/direct 必被平台拦），改走落点",
                  flush=True)
        if POLICY is not None and POLICY.enabled:
            POLICY.note_landing(host)
        return False
    return True


def _in_hostlist(host: str, table) -> bool:
    h = (host or "").lower().rstrip(".")
    for x in table:
        if h == x or h.endswith("." + x):
            return True
    return False


# ---- 边缘 mux：v1.0.1 起停用（Worker 已移除 /direct?mux=1） ----
# 以下代码只为兼容旧配置/旧脚本保留，MUX_ENABLED 固定 False，不会实际建立连接。
# 连续失败 3 次就在本次运行内彻底关掉，退回单流，不让一个实验性路径拖垮可用性。
UPSTREAM_MUX = ""
MUX_ENABLED = False
# 多连接（v1.17.2）：一条 WS 内挂的流数上限由 Worker 的 MUX_MAX_STREAMS=64 决定。
# 单条时，一条 WS 抖动或被边缘关掉会让**所有**在途流一起断；拆成 2 条后影响面减半，
# 且两条的 bufferedAmount 互不干扰（队头阻塞只在条内）。
# 代价只有：多一次 TCP+WS+hello（启动时一次性）和多一次 Worker invoke（固定量）。
# 设 1 即回到 v1.17.1 行为，可随时回滚。
MUX_CONNS = 2
_MUXES: list = []          # list[edge_mux.EdgeMux | None]，长度恒等于 MUX_CONNS
_MUX_LOCKS: dict = {}      # slot -> asyncio.Lock，per-slot 避免一条慢拖另一条
_MUX_FAILS = 0
_MUX_MAX_FAILS = 3
# ⚠ 两个不同维度的上限，别混用：
#   · Worker 免费版**每个 invocation 的子请求上限 = 50**（Paid 1000，Free 不可调），
#     而 `connect()` **计入**子请求，且是**累计**——一条 mux WS 从建立到关闭，
#     开过的流总数不能超过 50，流关掉也不退还。
#   · Worker 的 MUX_MAX_STREAMS=64 是**在途**流上限。
# 因此客户端必须按「累计流数」换连接，留 10 条余量（40），而不是按在途数判断——
# 按在途判断会一路吃到 50 才炸，表现为跑一会儿之后所有新流全部
# 「Too many subrequests by single Worker invocation」。
_MUX_STREAM_LIMIT = 40     # 单条 mux 累计开流上限（Worker 子请求 50，留余量）
_MUX_INFLIGHT_LIMIT = 60   # 单条 mux 在途流上限（Worker MUX_MAX_STREAMS 64，留余量）


def _derive_mux_upstream(upstream: str) -> str:
    """把落点入口换成 mux 入口：/tunnel2 -> /direct?mux=1。

    只认 Worker 的三种入口；自建落点不推导（它没有 /direct）。
    """
    u = urlsplit(upstream)
    if (u.path or "").rstrip("/") not in ("/tunnel2", "/tunnel", "/direct"):
        return ""
    query = f"{u.query}&mux=1" if u.query else "mux=1"
    if PROXYIP_ON and "proxy=1" not in query:
        query += "&proxy=1"
    return f"{u.scheme}://{u.netloc}/direct?{query}"


def _mux_slot(host: str) -> int:
    """域名 -> 槽位。

    用 CRC32 而不是内置 hash()：内置 hash 受 PYTHONHASHSEED 影响，同一次运行内
    稳定、跨重启会变；这里希望「同一域名总是同一条 WS」，让该站点的多条连接
    复用同一条管道。CRC32 跨进程也稳定，便于复现问题。
    """
    if MUX_CONNS <= 1:
        return 0
    return zlib.crc32((host or "").encode("utf-8")) % MUX_CONNS


def _mux_at(slot: int):
    if 0 <= slot < len(_MUXES):
        return _MUXES[slot]
    return None


def _mux_usable(m) -> bool:
    """还能接新流吗：活着、累计没到子请求水位、在途没到 Worker 流上限。"""
    return (m is not None and m.alive()
            and m.streams_opened < _MUX_STREAM_LIMIT
            and len(m.streams) < _MUX_INFLIGHT_LIMIT)


async def _retire_mux(m, wait: float = 90.0) -> None:
    """退役一条旧 mux：不再接新流，等它的在途流自然结束再关。

    直接 close 会打断用户正在传输的请求；而子请求额度是按连接累计的，
    这条连接已经用掉大半，留着也不能再开几条，所以退役是唯一合理选择。
    """
    t0 = time.monotonic()
    while m.streams and time.monotonic() - t0 < wait:
        await asyncio.sleep(0.5)
    left = len(m.streams)
    try:
        await m.close()
    except Exception:
        pass
    if left:
        print(f"[tunnel] mux 退役连接等满 {wait:.0f}s 仍有 {left} 条流，已强制关闭",
              flush=True)


async def _get_mux_for(host: str):
    """按域名取一条 mux 连接；返回 None 表示本次走单流 /direct。

    为什么按域名哈希而不是轮询：一个页面通常对同一域名开 6 条连接（HTTP/1.1）
    或 1 条（HTTP/2）。哈希能保证这些连接落在同一条 WS 上，才谈得上复用；
    轮询会把它们拆到两条 WS，既不复用又多占一条的槽位。

    懒建：只有某个槽被域名命中时才建立该槽，没被命中就一直不建——
    省掉启动时的握手，也避免为用不到的连接付 Worker invoke。
    """
    global _MUX_FAILS
    if not MUX_ENABLED or not UPSTREAM_MUX:
        return None
    if _MUX_FAILS >= _MUX_MAX_FAILS:
        return None

    # 槽位数组按配置长度补齐（None = 尚未建立）
    while len(_MUXES) < MUX_CONNS:
        _MUXES.append(None)

    slot = _mux_slot(host)
    cur = _mux_at(slot)
    if _mux_usable(cur):
        return cur
    # 走到这里只有三种情形，处理方式都是「重建这一槽」：
    #   · cur is None        -> 懒建
    #   · not cur.alive()    -> 断了，重建
    #   · 累计到子请求水位    -> Worker 侧额度已耗尽，必须换新连接才能继续开流
    lock = _MUX_LOCKS.get(slot)
    if lock is None:
        lock = asyncio.Lock()
        _MUX_LOCKS[slot] = lock
    async with lock:
        # 双检：等锁期间可能已被别人建好
        cur = _mux_at(slot)
        if _mux_usable(cur):
            return cur
        try:
            conn = await edge_mux.connect_mux(UPSTREAM_MUX, TOKEN, open_ws)
        except Exception as exc:
            _MUX_FAILS += 1
            if _MUX_FAILS >= _MUX_MAX_FAILS:
                print(f"[tunnel] mux 连续 {_MUX_FAILS} 次建立失败，本次运行不再尝试，"
                      f"降级为单流 /direct -> {type(exc).__name__}: {exc}", flush=True)
            else:
                print(f"[tunnel] mux 建立失败（第 {_MUX_FAILS} 次，槽 {slot}），"
                      f"本次改走单流 -> {type(exc).__name__}: {exc}", flush=True)
            return None
        _MUX_FAILS = 0
        while len(_MUXES) <= slot:
            _MUXES.append(None)
        _MUXES[slot] = conn
        if cur is not None:
            if cur.alive():
                # 额度耗尽或到达水位：退役而不是立即关，避免打断在途流
                asyncio.create_task(_retire_mux(cur))
                print(f"[tunnel] mux 槽 {slot} 已开 {cur.streams_opened} 条流"
                      f"（Worker 子请求上限 50），换新连接；旧连接等在途流结束后关闭",
                      flush=True)
            else:
                asyncio.create_task(cur.close())
        alive_n = sum(1 for x in _MUXES if x is not None and x.alive())
        print(f"[tunnel] mux 已建立（槽 {slot}，{alive_n}/{MUX_CONNS} 条）："
              f"一条 WS 承载多条流 -> {UPSTREAM_MUX}", flush=True)
        return conn


async def mux_pump_up(tcp_reader: asyncio.StreamReader, stream,
                      cap: dict | None = None) -> None:
    """浏览器 -> 流。对端断开时静默结束。"""
    try:
        while True:
            data = await tcp_reader.read(CHUNK)
            if not data:
                break
            stream.write(data)
            if cap is not None and cap["on"]:
                cap["buf"] += data
            await stream.drain()
    except Exception:
        pass
    finally:
        try:
            stream.finish()
        except Exception:
            pass


async def mux_pump_down(stream, tcp_writer: asyncio.StreamWriter,
                        first_timeout: float = 0.0,
                        on_first_byte=None) -> str:
    """流 -> 浏览器。返回值语义与 ws_to_tcp 一致：'stall' / 'eof'。"""
    got = False
    while True:
        try:
            if not got and first_timeout > 0:
                data = await asyncio.wait_for(stream.read(), timeout=first_timeout)
            else:
                data = await stream.read()
        except asyncio.TimeoutError:
            return "stall"
        except Exception:
            return "eof"
        if not data:
            return "eof"
        if not got:
            got = True
            if on_first_byte is not None:
                try:
                    on_first_byte()
                except Exception:
                    pass
        try:
            tcp_writer.write(data)
            await tcp_writer.drain()
        except Exception:
            return "eof"


def _direct_probe_target(upstream: str):
    """把 Worker 上游换算成 /direct 的探测三元组 (secure, host, port)。

    既接受 UPSTREAM_L2（已是 /direct），也接受 UPSTREAM（/tunnel2）——
    探测函数不该依赖调用顺序。
    """
    u = urlsplit(upstream)
    if (u.path or "").rstrip("/") not in ("/direct", "/tunnel2", "/tunnel"):
        return None
    host = u.hostname or ""
    if not host:
        return None
    secure = u.scheme == "wss"
    return secure, host, (u.port or (443 if secure else 80))


async def _probe_l2_capability(timeout: float = 6.0) -> bool:
    """GET /direct，确认 Worker 真的提供自连入口。

    必须实测而不是「配了 l2_hosts 就当支持」：旧版 Worker 没有 /direct，
    未探测就开会变成每条白名单连接先白试一次再降级——多付一个 WS 升级和一个
    RTT，这正是 v1.15.0 把 L2_SUPPORTED 写死 False 的原因。
    探测到不支持就整体关掉，代价只有启动时一次 GET。
    """
    target = _direct_probe_target(UPSTREAM_L2)
    if target is None:
        return False
    secure, hostname, port = target
    # v1.23.1：单点探测不可靠。实测同一个 Worker，同一台机器，前后两次启动
    # 一次 0.3s 成功、一次 6s 超时（边缘数据面瞬时抖动）。而「无落点」配置下
    # /direct 是唯一出口，一次超时就把整场会话判死 —— 所以这里按候选挨个重试，
    # 只有全部失败才返回 False。
    cands: list[str] = []
    for ip in ([ACTIVE_IP] if ACTIVE_IP else []) + list(CANDIDATES)[:4]:
        if ip and ip not in cands:
            cands.append(ip)
    if not cands:
        cands = [hostname]
    for conn_host in cands:
        ok, data = await _probe_l2_on(conn_host, hostname, port, secure, timeout)
        if ok:
            # 只认显式的布尔 true：旧 Worker 会把 /direct 当普通请求回服务信息页，
            # 那里有 ok:true 但没有 direct 字段，不能把 ok 当成支持。
            # v1.21：顺手确认 Worker 认不认 ?proxy=1，缺失即旧版（< v1.18.0）。
            global PROXYIP_SUPPORTED
            PROXYIP_SUPPORTED = data.get("proxyip") is True
            return data.get("direct") is True
    return False


async def _probe_l2_on(conn_host: str, hostname: str, port: int,
                       secure: bool, timeout: float) -> tuple[bool, dict]:
    """对单个边缘地址做一次 GET /direct，返回 (是否 HTTP 200, JSON)。"""
    ctx = ssl.create_default_context() if secure else None
    host_header = hostname if conn_host != hostname else f"{hostname}:{port}"
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(conn_host, port, ssl=ctx,
                                    server_hostname=hostname if secure else None),
            timeout=timeout)
        writer.write(
            (f"GET /direct HTTP/1.1\r\nHost: {host_header}\r\n"
             f"User-Agent: EdgeCat-probe/1.0\r\n"
             f"Accept: application/json\r\nConnection: close\r\n\r\n").encode())
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(8192), timeout=timeout)
    except Exception as exc:
        print(f"[tunnel] L2 能力探测 {conn_host} 未完成 -> {type(exc).__name__}: {exc}",
              flush=True)
        return False, {}
    finally:
        _safe_close(writer)

    text = raw.decode("latin-1", "replace")
    if " 200 " not in text.split("\r\n", 1)[0]:
        return False, {}
    try:
        data = json.loads(text.split("\r\n\r\n", 1)[1])
    except (IndexError, json.JSONDecodeError):
        return False, {}
    return True, data if isinstance(data, dict) else {}


async def _l2_probe_and_report() -> None:
    """后台探测 + 一次性回显。不阻塞端口监听：开机时浏览器已经在等，不能为了
    一个可选优化把首屏拖到 6 秒后。L2_SUPPORTED 只是个布尔读，运行中翻转安全。"""
    global L2_SUPPORTED
    ok = await _probe_l2_capability()
    L2_SUPPORTED = ok
    if ok:
        forced = f"，强制自连 {len(L2_HOSTS)} 个域名" if L2_HOSTS else ""
        deny = f"，排除 {len(L2_DENY)} 个" if L2_DENY else ""
        # v5：把三策略在启动日志里说清楚 —— 用户最常问的就是"我这个站到底走的哪条腿"。
        mode_cn = {"landing": "CF 站点全走自建落点",
                   "proxyip": "CF 站点全走公用反代（AI 站点优先美国节点）",
                   "auto": "自动分配（AI 站点走自建落点，其余按实测择优）"
                   }.get(LANDING_MODE, LANDING_MODE)
        if LANDING_MODE == "proxyip":
            print(f"[tunnel] 落点策略：{mode_cn}；/direct 自连已启用{forced}{deny}",
                  flush=True)
            if not PROXYIP_SUPPORTED:
                print("[tunnel] 注意：Worker 尚未声明支持公用反代（需 v1.18.0 以上），"
                      "这个策略当前不会生效 —— 请重新部署 Worker", flush=True)
        else:
            print(f"[tunnel] 落点策略：{mode_cn}（落点 {len(LANDINGS)} 个，"
                  f"首选 #{LANDING_PRIMARY + 1}）；/direct 自连已启用：非 CF 目标"
                  f"由 Worker 直接出站{forced}{deny}", flush=True)
        if PROXYIP_IGNORED:
            print("[tunnel] 配置里还有旧的 proxy_ip 开关，已按「落点优先」忽略；"
                  "要改用策略请到设置页的「落点设置」", flush=True)
    elif UPSTREAM_L2:
        print(f"[tunnel] /direct 不可用：Worker 未提供该入口（需 v1.16.0 以上），"
              f"全部流量仍走落点", flush=True)
        # 这一支最容易让人卡死：选了「跳过落点」但 Worker 是旧脚本时，既没有落点、
        # 也没有 /direct，整条链路等于没有出口，而旧文案只说"仍走落点"，用户会
        # 以为落点在后台默默工作。把两个缺失同时点出来，并给出唯一解。
        if not LANDINGS:
            print("[tunnel] ⚠ 当前配置没有落点（向导选了「跳过」），Worker 又不支持 "
                  "/direct —— 境外站点此时没有任何可用出口，ChatGPT/Claude 会全部超时。",
                  flush=True)
            print("[tunnel]   正在后台自动重试（每 8s 起）；若一直不恢复，"
                  "请到「设置 → 落点设置」重新上传 Worker 脚本（v1.18.0 以上）",
                  flush=True)


async def _l2_recover_loop() -> None:
    """无落点配置专属：/direct 探测没通过时后台自愈。

    为什么必须有：这种配置下 /direct 是唯一出口。启动时一次 6 秒超时
    （边缘数据面瞬时抖动，实测同一台机器前后两次启动结果就不同）会把整场会话
    判死，用户只能重启软件。这里改成后台重试，探通即恢复，不需要用户干预。
    """
    global L2_SUPPORTED
    delay = 8.0
    for _ in range(9):
        await asyncio.sleep(delay)
        if L2_SUPPORTED:
            return
        if await _probe_l2_capability(timeout=5.0):
            L2_SUPPORTED = True
            print("[tunnel] /direct 探测已恢复（后台重试成功），境外站点恢复可用",
                  flush=True)
            return
        delay = min(delay * 1.5, 30.0)


def _pool_upstream() -> str:
    """预热池该拨哪条入口。

    没有（或不用）自建落点时，落点入口拨过去只会拿到 503 —— 预热必然连续失败，
    日志里表现为「连接池预热连续失败 N 次」，而用户看到的是"软件没准备好"。
    这种配置下唯一存在的腿是 /direct，预热就拨它。
    """
    if (LANDING_OFF or PROXYIP_ON or not LANDINGS) and UPSTREAM_L2:
        return _l2_url("", proxy=PROXYIP_ON)
    return UPSTREAM


async def _open_once(host: str, port: int, allow_pool: bool = True,
                     url: str | None = None):
    """优先借预热连接；池空时无缝退回原有一次性建连。

    v5：入口 URL 按 host 取（_LEG_URL）。预热池里的连接是**对着默认落点**
    预握手好的，因此只有「本次用的就是默认落点入口」时才能借池；
    指定了别的落点（?lp=N）时必须自己拨，否则会把请求发到错的落点上。

    v1.0.2（修复）：url 显式指定入口，供「降级落点」用——_LEG_URL[host] 在
    决策为 /direct 时存的是 /direct 的 URL，降级路径若仍按它取入口，等于
    把同一条坏路线再拨一遍（同一请求内根本没有降到落点）。
    """
    up = url or _LEG_URL.get(host) or UPSTREAM
    if allow_pool and _POOL is not None and up == _pool_upstream():
        conn = await _POOL.acquire()
        if conn is not None:
            reader, writer = conn
            kind = _LEG_KIND.get(host, "landing")
            t0 = time.monotonic()
            try:
                await bind_tunnel(reader, writer, TOKEN, host, port)
            except BaseException as exc:
                _safe_close(writer)
                _emit_status(host, kind, False, (time.monotonic() - t0) * 1000,
                             type(exc).__name__, _node_label(host, kind))
                raise
            dt = time.monotonic() - t0
            _note_leg_time(kind, dt)
            _emit_status(host, kind, True, dt * 1000, node=_node_label(host, kind))
            return reader, writer
    return await open_tunnel(up, TOKEN, host, port)


def _reset_tunnel_pool() -> None:
    if _POOL is not None:
        _POOL.reset()


def _note_edge_failure(ip: str) -> bool:
    """记录一次边缘失败；返回 True 表示该 IP 已达到退役阈值。"""
    now = time.time()
    fails = [t for t in _EDGE_FAILS.get(ip, []) if now - t < _EDGE_FAIL_WINDOW]
    fails.append(now)
    _EDGE_FAILS[ip] = fails
    return len(fails) >= _EDGE_FAIL_THRESHOLD


def _edge_candidates(exclude: str) -> list[str]:
    """返回未冷却的候选；全部在冷却时清空冷却，避免并发失败把池子永久锁死。"""
    now = time.time()
    rest = [ip for ip in CANDIDATES
            if ip != exclude and FAILED_UNTIL.get(ip, 0) < now]
    if not rest:
        FAILED_UNTIL.clear()
        _EDGE_FAILS.clear()
        rest = [ip for ip in CANDIDATES if ip != exclude] or list(CANDIDATES)
    return rest


# ==================== v1.19.0：落点冷启动感知（P1-3） ====================
def _mark_landing_cold(host: str) -> None:
    """标记该主域的落点刚发生过慢建连（多半是 Render 实例被唤醒）。

    实测 claude.ai 单次 11.3s——这是 Render 免费实例从休眠到就绪的真实代价。
    一次踩中之后若继续走落点，同页面的后续连接会连着重付这笔钱。
    """
    _LANDING_COLD[route_policy.suffix(host)] = time.time()
    if len(_LANDING_COLD) > 128:
        now = time.time()
        for k in [k for k, t in _LANDING_COLD.items()
                  if now - t > _LANDING_COLD_TTL]:
            _LANDING_COLD.pop(k, None)


def _landing_cold(host: str) -> bool:
    ts = _LANDING_COLD.get(route_policy.suffix(host))
    if not ts:
        return False
    if time.time() - ts > _LANDING_COLD_TTL:
        _LANDING_COLD.pop(route_policy.suffix(host), None)
        return False
    return True


def _hedge_after_for(host: str) -> float:
    """按路径给首字节对冲阈值（v1.19.9.1）。

    走落点的目标建连天然慢（1.3–2.4s），2.5s 阈值会把正常请求误判成卡死。
    判据只用内存里的 `_CF_CACHE`（由 `_target_is_cf` 在路由判定时写入），
    这里不发 DNS、不加延迟；缓存没有时退回默认阈值，宁可少对冲一次。

    配置写 `hedge_after: 0` 时仍然全局关闭（两个档位都返回 0）。
    """
    if HEDGE_AFTER <= 0:
        return 0.0
    hit = _CF_CACHE.get(host)
    if hit and hit[0]:
        return HEDGE_AFTER_SLOW
    if _landing_cold(host):
        return HEDGE_AFTER_SLOW
    # 白名单 landing（static_policy 里 37 条）不会去调 _target_is_cf，
    # 所以缓存里没记录，必须另外问一次学习/白名单结论。
    if POLICY is not None and POLICY.enabled:
        try:
            if POLICY.tunnel_route(host) == "landing":
                return HEDGE_AFTER_SLOW
        except Exception:
            pass
    return HEDGE_AFTER


# ---- v1.19.9.1：落点保活（对抗 Render 免费实例休眠） ----
async def _http_status(url: str, timeout: float = 20.0) -> int:
    """极简 HTTP(S) GET，只取状态码。保活不值得引第三方库。"""
    scheme, _, rest = url.partition("://")
    hostport, _, path = rest.partition("/")
    path = "/" + path if path else "/"
    host, _, port_s = hostport.partition(":")
    use_tls = scheme.lower() == "https"
    port = int(port_s or (443 if use_tls else 80))
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port,
                                ssl=ssl.create_default_context() if use_tls else None,
                                server_hostname=host if use_tls else None), timeout)
    try:
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {hostport}\r\n"
                     "User-Agent: EdgeCat-keepalive\r\nAccept: */*\r\n"
                     "Connection: close\r\n\r\n".encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
        parts = line.split()
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _keepalive_after(pf: dict, ok: bool, backoff: float) -> tuple[float, float]:
    """一次探活之后的退避状态 → (新退避秒数, 距下次探测的秒数)（v1.0.3 纯函数）。

    成功：退避复位到 retry_min，下次按该平台 keepalive 间隔；
    失败：本次等当前退避时间，下一次翻倍（封顶 retry_max）。
    抽成纯函数是为了能在离线测试里直接断言「Render 240s / Cloady 6 小时 /
    Oracle 300s」与退避曲线，不用真跑一轮 5 分钟的网络循环。
    """
    if ok:
        return (float(pf.get("retry_min", _KEEPALIVE_RETRY_MIN)),
                max(1.0, float(pf.get("keepalive", LANDING_KEEPALIVE_S))))
    delay = max(1.0, float(backoff))
    nxt = min(delay * 2.0, float(pf.get("retry_max", _KEEPALIVE_RETRY_MAX)))
    return nxt, delay


async def _landing_keepalive_loop() -> None:
    """按落点各自平台的策略打 /health：该唤醒的唤醒、该提示的提示（v1.0.3）。

    不变式：探活成功/失败都**不写 `_LANDING_OK`、不改冷却**，只按各家策略
    唤醒与退避；落点是否可用只由真实请求的隧道结果决定（`_landing_success` /
    `_landing_failure`）。否则 /health 200 会把仍走不通的落点重新标成健康。

    v1.0.3 起不再是「全池同一个 240s」：
      · 每个落点按自己的间隔（`LANDING_PROFILES[i]["keepalive"]`）调度：
        Render 240s（15 分钟无流量休眠）、Cloady 6 小时（7 天无流量才暂停）、
        ClawCloud 15 分钟、Oracle ARM / VPS 5 分钟；
      · 每个落点有各自的探活超时：Render 唤醒要 20–40s 给 45s，其余 15–20s；
      · 失败退避逐家不同：`retry_min` 起逐次翻倍，封顶 `retry_max`；
      · 连续失败到 `warn_after` 次时，按平台的 `wake` 打一条「你该去哪里点
        什么」的操作提示（Cloady 去面板按 Start、ClawCloud 看额度、Oracle
        查实例），同一段连续失败只提示一次，恢复后再失败会重新提示。
    启动后先等 5s 再立即跑首轮（与旧版一致：落点可能正在睡，首条请求不该等满周期）。
    """
    global _LAST_KEEPALIVE_OK
    if not LANDINGS:
        return
    n = len(LANDINGS)
    if len(LANDING_PROFILES) != n:
        _build_landing_profiles()
    profs = list(LANDING_PROFILES)
    # 每个落点一套状态：下次探测时刻 / 当前退避 / 连续失败次数 / 本轮是否已提示
    backoff = [float(p.get("retry_min", _KEEPALIVE_RETRY_MIN)) for p in profs]
    fails = [0] * n
    hinted = [False] * n
    pool_warned = False

    async def _probe(i: int) -> tuple[int, int, str]:
        """探一次 /health -> (下标, HTTP 状态码, 错误类名)。"""
        pf = profs[i]
        timeout = float(pf.get("timeout", _KEEPALIVE_TIMEOUT))
        code, err = 0, ""
        try:
            # 外层是兜底，内层才是实际生效的那个（见 _KEEPALIVE_TIMEOUT 注释）。
            code = await asyncio.wait_for(_http_status(LANDINGS[i], timeout), timeout + 5)
        except Exception as exc:
            err = exc.__class__.__name__
        return i, code, err

    # 只等 5s：启动时落点很可能已经在睡，等满一个周期等于把这 20s 又留给首条请求。
    await asyncio.sleep(5.0)
    due = [time.monotonic()] * n        # 首轮立即执行，不等满周期
    while True:
        now = time.monotonic()
        todo = [i for i in range(n) if due[i] <= now]
        if not todo:
            nxt = min(due)
            await asyncio.sleep(max(0.05, min(nxt - now, _KEEPALIVE_POLL)))
            continue
        alive = 0
        # 并发探测：一个落点超时（Render 最长 45 秒）不会拖住其它落点
        results = await asyncio.gather(*(_probe(i) for i in todo))
        for i, code, err in results:
            pf = profs[i]
            label = ((LANDING_LABELS[i] if i < len(LANDING_LABELS) else "")
                     or pf.get("short") or f"落点 #{i + 1}")
            now = time.monotonic()
            if code == 200:
                if fails[i]:
                    print(f"[tunnel] 落点 #{i + 1}（{label}）保活恢复（/health 200）",
                          flush=True)
                # 注意：/health 200 只说明「这台机器醒着、本机能访问到 /health」，
                # 不代表「本机 → Worker → 落点」这条真实隧道可用（Render 带宽耗尽
                # 或 Worker→落点被拦时 /health 照样 200，隧道却是 502）。落点
                # 健康只由真实隧道结果写 _LANDING_OK / 冷却，这里绝不改写——
                # 旧实现每次 /health 成功都会把整池冷却清零，导致 180s 冷却被
                # 反复提前解除，CF/AI 站又立刻撞回 502。
                alive += 1
                fails[i] = 0
                hinted[i] = False
                backoff[i], _delay = _keepalive_after(pf, True, backoff[i])
                due[i] = now + _delay
                continue
            # ---- 失败：只退避重试，不写 _LANDING_OK、不触发冷却 ----
            fails[i] += 1
            if fails[i] == 1:
                why = err or f"HTTP {code}"
                print(f"[tunnel] 落点 #{i + 1}（{label}）保活探测失败：{why}"
                      f"（仅本机直连 /health 不可达，不改变落点判定，稍后重试）",
                      flush=True)
            warn_after = int(pf.get("warn_after", 0) or 0)
            if warn_after and fails[i] >= warn_after and not hinted[i]:
                hinted[i] = True
                wake = str(pf.get("wake") or "none")
                hint = (landing_providers.WAKE_HINTS.get(wake)
                        or landing_providers.WAKE_HINTS["none"])
                extra = landing_providers.KIND_TROUBLE.get(pf.get("kind", ""), "")
                print(f"[tunnel] 落点 #{i + 1}（{label}）已连续 {fails[i]} 次保活失败。"
                      f"{hint}{extra}", flush=True)
            backoff[i], _delay = _keepalive_after(pf, False, backoff[i])
            due[i] = now + _delay
            pool_warned = True
        if alive:
            _LAST_KEEPALIVE_OK = time.time()
            if pool_warned and all(f == 0 for f in fails):
                # 全部恢复才喊一次；其它落点还在失败时先不重复刷屏
                pool_warned = False
                print(f"[tunnel] 落点保活恢复（{alive}/{n} 健康，仅表示实例已醒；"
                      f"真实隧道恢复以请求成功为准）", flush=True)


# ---- v1.19.9（A）：首字节预算分档 ----
def _note_host_ok(host: str) -> None:
    """记下"这个主域真的回过字节"。唯一的证据来源是首字节回调。"""
    _HOST_OK[route_policy.suffix(host)] = time.time()
    if len(_HOST_OK) > 512:
        now = time.time()
        for k in [k for k, t in _HOST_OK.items() if now - t > _HOST_OK_TTL]:
            _HOST_OK.pop(k, None)


def _host_known_ok(host: str) -> bool:
    ts = _HOST_OK.get(route_policy.suffix(host))
    if not ts:
        return False
    if time.time() - ts > _HOST_OK_TTL:
        _HOST_OK.pop(route_policy.suffix(host), None)
        return False
    return True


def _first_byte_budget(host: str) -> float:
    """单条连接的首字节总预算（v1.19.9 A）。

    三档：
      1) 落点冷启动窗口内 → 满额（FIRST_BYTE_TIMEOUT，当前配置 12s）。
         刚唤醒的 Render 实例首字节就是 20s 级，卡死它等于把能通的站判死；
         但那段窗口里该主域已被 `_landing_cold` 推去自连，所以满额主要是兜底。
      2) 近 6h 有回程字节的主域 → 8s（_stall_timeout 再切 5.2s / 2.8s）。
      3) 从未成功过 → 满额，给首次访问的大站留余地（api.github.com 实测 3–4s）。
         这一档原来是 22s，实测代价不可接受：_stall_timeout 只给首次 65%（14.3s），
         重试再拿 35%（9.7s），一个从没访问过的 Google 子域要等 **24s** 才报错
         （2026-12-07 实测 25.3s 整页墙钟）。12s 让最坏等待减半，重试仍有一次机会。
    """
    total = FIRST_BYTE_TIMEOUT
    if total <= 0:
        return 0.0                       # 看门狗关闭：沿用 0 = 不限
    if _landing_cold(host):
        return total
    if _host_known_ok(host):
        return min(total, _HOST_BUDGET_FAST)
    return total


def _replayable(method: str, prelude: bytes | None, cap: dict, head: bytes) -> bool:
    """零回程超时后，这次的已发字节能否安全重放（v1.19.9 A）。

    TLS（prelude is None）：必须仍在握手期——只有 handshake/CCS 记录，
    重放 ClientHello 不会让服务器执行任何请求。
    明文 HTTP：只有幂等方法、且浏览器没有追加任何字节（buf == head，即无请求体）时
    才允许重放；否则同一个 POST 可能在目标侧被执行两次。
    """
    if cap.get("overflow"):
        return False
    buf = bytes(cap["buf"])
    if len(buf) > STALL_RETRY_CAP:
        return False
    if prelude is None:
        return _tls_handshake_only(buf)
    if method.upper() not in _REPLAY_METHODS:
        return False
    return buf == head


async def _hedge_first_byte(host: str, port: int, method: str,
                            prelude: bytes | None, head: bytes | None,
                            cap: dict, cipher, after: float, wait: float,
                            is_l2: bool = False):
    """首字节对冲（v1.19.9 B）。

    睡 `after` 秒后检查主链路是否仍零回程；是则换一条边缘把**当前已发字节**
    重放过去，谁先回字节用谁。返回 ("hedge", reader, writer, 首包明文) 或 None。

    为什么要"并行"而不是"超时后再重试"：主链路真正卡住时，等到看门狗（5.2s）
    再换边，用户已经多等了 5.2s；而第二条连接的第 1 个字节通常在 0.3–1s 内到达。

    安全边界：
      - 只在 cap["on"]（零回程）且 `_replayable()` 通过时开火，Post 类请求不会对冲；
      - 快照取开火时刻的 cap["buf"]，而不是循环开始时的 head——CONNECT 拿不到
        early data 时，ClientHello 是 up 泵后来才发出去的，必须用最新快照；
      - 抢到首字节后由调用方接管为正式链路，本函数不写本地 socket。
    """
    try:
        await asyncio.sleep(after)
    except asyncio.CancelledError:
        return None
    if not cap.get("on") or not _replayable(method, prelude, cap, head):
        return None
    snap = bytes(cap["buf"])
    if not snap:
        return None                   # 浏览器还没发出任何东西，无可重放
    try:
        r, w = await _open_alt_route(host, port, is_l2)
    except Exception:
        return None
    try:
        c = _pick_cipher(cipher)
        w.write(ws.encode_frame(c.seal(snap) if c is not None else snap,
                                ws.OP_BIN, mask=True))
        await w.drain()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            opcode, payload = await asyncio.wait_for(
                ws.read_frame(r, expect_masked=False), timeout=remaining)
            if opcode == ws.OP_CLOSE:
                raise ConnectionResetError("对冲连接被关闭")
            if opcode == ws.OP_PING:
                w.write(ws.encode_frame(payload, ws.OP_PONG, mask=True))
                await w.drain()
                continue
            if opcode in (ws.OP_TEXT, ws.OP_BIN):
                if not payload:
                    continue
                payload = c.unseal(payload) if c is not None else payload
                if not payload:
                    continue
                print(f"[tunnel] {host}:{port} 对冲连接 {after:g}s 抢到首字节"
                      f"（主链路仍零回程），改用对冲链路", flush=True)
                return ("hedge", r, w, payload, len(snap))
    except Exception:
        pass
    _safe_close(w)
    return None


# ==================== v1.19.9.3：跨边缘对冲（保持路径，只换边缘） ====================
async def _open_alt_route(host: str, port: int, is_l2: bool):
    """按**与主链路相同的路径**、换一条边缘重新建连，专供首字节对冲抢跑。

    为什么不再沿用 `_open_with_failover(force_new_edge=True)`：
    它固定回到落点（`open_tunnel(UPSTREAM)`），于是自连卡住的请求被对冲推去一条
    **更慢**的路线——落点基线建连 1.3–3.6s（Render 免费实例），比自连慢 1s 以上，
    拿它抢首字节等于放弃。实测 www.google.com 卡死 5.2s 后对冲仍失败，串行重试
    累计 14.3s，就是这条路径错配造成的。

    改成「同路径换边缘」的理由：边缘 IP 决定请求落进哪个 CF colo，Worker 也随该
    colo 调度，egress 池随之改变。所以换边缘**才可能绕开**"某个出口到目标偶发零
    回程"，而不必承担落点那一跳的固定成本。
    """
    upstream = UPSTREAM_L2 if is_l2 else UPSTREAM
    if is_l2 and not (L2_SUPPORTED and UPSTREAM_L2):
        upstream = UPSTREAM if UPSTREAM else ""      # /direct 不可用就退回落点
    if not upstream:
        raise RuntimeError("对冲无可用上游")
    last: Exception | None = None
    # 候选池为空（固定 --connect-ip 或优选未启用）时退回"同一条边缘再开一条"：
    # 至少能绕过单条 WS 卡死的连接，代价是没有换机房。
    cands: list = list(_edge_candidates(ACTIVE_IP)[:2]) or [None]
    for ip in cands:
        try:
            r, w = await asyncio.wait_for(
                open_tunnel(upstream, TOKEN, host, port, ip=ip), timeout=8.0)
            print(f"[tunnel] {host}:{port} 对冲换边缘 {ip} 重试"
                  f"（同路径{'自连' if is_l2 else '落点'}，原 {ACTIVE_IP}）", flush=True)
            return r, w
        except Exception as exc:              # noqa: BLE001
            last = exc
            continue
    raise last or RuntimeError("对冲无可选边缘")


# ==================== v1.19.0：路线级竞速（P1-2） ====================
def _route_race_ok(host: str) -> bool:
    """本次是否值得把 /direct 与落点**两条路线**并行拨。

    与 `_race_decision` 的分工：
      _race_decision -> 在落点路线内部换边缘 IP（本机→边缘这一段）
      _route_race_ok -> 在 /direct 与落点之间选（边缘→目标这一段）

    为什么只在「决策要走 /direct」时竞速：
      真实痛点是 /direct **慢或失败**——"101 成功但无首字节"要等满 8s 看门狗，
      CF 段误判也要等一次超时。这时并行开一条落点，落点先回就用落点，能把这
      8s 压成一次正常的建连时间。反过来（决策是落点）没有收益：CF 托管目标
      开 /direct 必被平台拒绝，纯浪费一次 invocation。

    只在三个条件同时成立时启用：
      1) 该主域没有学习结论 —— 有结论就照做，不必花双倍配额；
      2) 非白名单域名 —— 白名单是用户显式意图，不能用竞速去覆盖；
      3) 并发未超上限（1）+ 同主域 5 分钟一次 —— 首屏 30 条并发不会一起翻倍。
    """
    global _ROUTE_RACE_INFLIGHT
    if not AUTO_MODE or not ACTIVE_IP or not UPSTREAM_L2 or not L2_SUPPORTED:
        return False
    # 无落点：没有第二条腿可竞速，竞速代码会去拨一条空地址。
    if LANDING_OFF or PROXYIP_ON:
        return False
    # v5：本次已经决定走公用反代时，另一条腿是"落点"，但两者成本差很远，
    # 竞速只对「edge ↔ 落点」有意义；proxy 路径交给 Worker 自己的降级逻辑。
    if _LEG_KIND.get(host) == "proxy":
        return False
    if _ROUTE_RACE_INFLIGHT >= _ROUTE_RACE_MAX:
        return False
    if POLICY is None or not POLICY.enabled:
        return False
    if POLICY.static_action(host):
        return False                       # 白名单：意图明确，不竞速
    if POLICY.tunnel_route(host):
        return False                       # 学习表已有结论：照它走
    key = route_policy.suffix(host)
    ts = _ROUTE_RACE_SEEN.get(key)
    if ts and time.time() - ts < 300.0:
        return False                       # 5 分钟内同一主域只竞一次
    return True


async def _open_route_race(host: str, port: int, timeout: float = None):
    """并行开 /direct 与落点，先回 ok 的胜。

    返回 (reader, writer, used_edge) 或 None。used_edge=True 表示赢的是 /direct，
    此时调用方必须把数据面切成裸字节（link_cipher=None），否则会把 AES 帧
    发给一个只认明文的目标。

    为什么胜者判据是 "open_tunnel 返回" 而不是首字节：open_tunnel 内部要等
    Worker/落点回 ack，ack 到达意味着"对端已经连上目标"，这已经是路线可用性
    的证据；再等首字节会把竞速窗口拉长到与应用等待重叠，失去意义。
    """
    global _ROUTE_RACE_INFLIGHT
    if not UPSTREAM_L2:
        return None
    limit = _ROUTE_RACE_TIMEOUT if timeout is None else timeout

    async def _dial_edge():
        return await open_tunnel(_leg_url(host, UPSTREAM_L2), TOKEN, host, port)

    async def _dial_landing():
        return await open_tunnel(_landing_url(host), TOKEN, host, port)

    _ROUTE_RACE_INFLIGHT += 1
    tasks: dict[asyncio.Task, bool] = {
        asyncio.create_task(_dial_edge()): True,
        asyncio.create_task(_dial_landing()): False,
    }
    winner = None
    pending = set(tasks)
    deadline = time.monotonic() + limit
    try:
        while pending and winner is None:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED, timeout=left)
            if not done:
                break
            for t in done:
                try:
                    conn = t.result()
                except Exception:
                    continue
                if winner is None:
                    winner = (conn, tasks[t])
                else:
                    _safe_close(conn[1])
    finally:
        for t in pending:
            t.cancel()
        if pending:
            for r in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(r, tuple) and len(r) == 2:
                    try:
                        if winner is None or r[1] is not winner[0][1]:
                            _safe_close(r[1])
                    except Exception:
                        pass
        _ROUTE_RACE_INFLIGHT -= 1

    key = route_policy.suffix(host)
    _ROUTE_RACE_SEEN[key] = time.time()
    if len(_ROUTE_RACE_SEEN) > _ROUTE_RACE_SEEN_MAX:
        _ROUTE_RACE_SEEN.clear()

    if winner is None:
        return None
    (rr, ww), used_edge = winner[0], winner[1]
    if used_edge:
        print(f"[route] 竞速：{host}:{port} 由 /direct 自连先通"
              f"（落点尚未返回，本条沿用自连）", flush=True)
    else:
        # 落点赢：说明 /direct 慢或不通。此处**不写学习表**——一次竞速胜负
        # 不足以定性（可能是瞬时抖动），写错会把整站钉进落点。留给首字节
        # 回调按正常语义学习，另加 5 分钟限流避免反复竞速。
        print(f"[route] 竞速：{host}:{port} 由落点先通"
              f"（/direct 尚未返回，本条沿用落点）", flush=True)
    return rr, ww, used_edge


# ==================== v1.19.0：空闲后台复测（P0-2） ====================
# 最近一次复测的实测值，供换边评级做"值不值得换"的对照。
# 为什么不把 p50 从 _ip_health_check 的返回值带出来：它是布尔判据，调用点只有
# 一处，但测试与被复用时的语义会变；单独一个字典更不容易被误用。
_HEALTH_LAST: dict = {}


async def _ip_health_check() -> bool:
    """对当前边缘做 N 次握手，判断是否已明显劣化。返回 True 表示需要重新优选。

    v1.20.1（修复 C3）：增加绝对慢档判据，且**置于比值判据之前**。
    旧实现只有「相对基线劣化 40%」一条，两种情况下永不触发：
      1) 首次复测把一条 1.9s 的出口存成基线，之后 ratio 恒 < 1.4；
      2) 启动时全池都慢，选中一条 1.9s 的，基线天然就是 1.9s。
    绝对阈值（1300ms）覆盖这两种"一上来就慢"，比值判据负责"用着变慢"。
    """
    global ACTIVE_IP
    if not ACTIVE_IP:
        return False
    m = await _probe_ip_metric(ACTIVE_IP, UPSTREAM_PORT, UPSTREAM_HOST,
                               UPSTREAM_PATH, repeats=_IP_RECHECK_SAMPLES)
    if not isinstance(m, dict):
        print(f"[tunnel] 复测：当前边缘 {ACTIVE_IP} 握手全部失败", flush=True)
        _HEALTH_LAST.clear()
        return True
    _HEALTH_LAST.update({"ip": ACTIVE_IP, "p50": m["p50"],
                         "score": m["score"], "loss": m["loss"]})
    # 绝对慢判据必须在前：放在 ratio 之后，首次复测已经把慢值存成基线，
    # ratio 恒 < _IP_DEGRADE_RATIO，这个分支永远走不到（顺序就是正确性）。
    if m["p50"] >= _SLOW_EDGE_P50:
        print(f"[tunnel] 复测：{ACTIVE_IP} 建连 p50 {m['p50']:.0f}ms 已达慢档"
              f"（阈值 {_SLOW_EDGE_P50:.0f}ms），触发重新优选", flush=True)
        _IP_BASE_P50[ACTIVE_IP] = m["p50"]
        return True
    base = _IP_BASE_P50.get(ACTIVE_IP)
    if base is None:                      # 首次复测：以本次为基线
        _IP_BASE_P50[ACTIVE_IP] = m["p50"]
        return False
    ratio = m["p50"] / base if base > 0 else 1.0
    if ratio >= _IP_DEGRADE_RATIO:
        print(f"[tunnel] 复测：{ACTIVE_IP} 建连 p50 由 {base:.0f}ms 升至 "
              f"{m['p50']:.0f}ms（×{ratio:.2f}），触发重新优选", flush=True)
        _IP_BASE_P50[ACTIVE_IP] = m["p50"]
        return True
    # 变好了也要更新基线，否则一次偶然的低值会让之后持续误判
    _IP_BASE_P50[ACTIVE_IP] = m["p50"]
    return False


async def _bootstrap_probe(ips: list[str], port: int, hostname: str,
                           path: str, timeout: float = 3.0) -> str | None:
    """「先起服务、后评分」用的临时出口：并发试前几个候选，返回最先握手成功的。

    只做一次握手，不做 5 次采样——它的唯一职责是让端口尽快可用。
    真正的择优交给后台 `_startup_score`，完成后热切换。
    用 FIRST_COMPLETED 而不是 gather：某个候选吃满 3s 超时，不该拖住已经通了的那条。
    """
    cands = list(ips)[:3]
    if not cands:
        return None
    tasks = {asyncio.create_task(
        _probe_ip(ip, port, hostname, path, timeout=timeout)): ip for ip in cands}
    try:
        while tasks:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                ip = tasks.pop(t)
                if not t.cancelled() and t.exception() is None and t.result():
                    return ip
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return None


def _colo_penalty_for(colo: str, order: list[str] | None = None) -> float:
    """机房档位惩罚（毫秒）。跨大洲的候选要背这份分，否则「握手快一点」就能赢。

    为什么不做硬过滤：机房信息经常拿不到（`/cdn-cgi/trace` 会 429、超时），
    而且别处全坏时远机房是唯一出路。惩罚只改排序，不排除候选。

    档位（口径见 `_COLO_FAR_PENALTY` 的注释）：
      · 偏好列表内：按序 0 / 30 / 60 …（尊重 --prefer-colo 的顺序）
      · 亚洲近邻：120（比美西慢一个 RTT 量级，仍可用）
      · 其它（欧洲/中东/南美）：400（跨大洲；实测伦敦 p50 能"看着快"，传数据却很糟）
      · 拿不到机房：0（不能因为探测失败就判它远）
    """
    c = (colo or "").strip().upper()
    if not c:
        return 0.0
    pref = order if order is not None else (CFG_PREFER_COLO or PREFER_COLO)
    if c in pref:
        return _COLO_TIER_MS * float(pref.index(c))
    if c in _COLO_NEAR_ASIA:
        return _COLO_NEAR_ASIA_PENALTY
    return _COLO_FAR_PENALTY


def _spread_sample(cands: list[str], n: int) -> list[str]:
    """等间隔抽样：让启动期快速评分覆盖不同网段/机房，而不是只取清单开头。

    为什么不能取 cands[:n]：DEFAULT_IPS 的前 8 条实测全落在 104.16.0.0/13
    同一段（2026-12-07 核对），只测开头等于"在一个机房里挑最快"，
    跨机房的比较（P1-1 惩罚项）就完全失效了。
    """
    m = len(cands)
    if n <= 0 or m == 0:
        return []
    if m <= n:
        return list(cands)
    out: list[str] = []
    for i in range(n):
        # n>1 时均匀铺满 [0, m-1]，首尾必取；n==1 时退化为第一条（调用方不会这样用）
        idx = int(round(i * (m - 1) / (n - 1))) if n > 1 else 0
        ip = cands[idx]
        if ip not in out:
            out.append(ip)
    return out


async def _bootstrap_score(candidates: list[str], port: int, hostname: str,
                           path: str, seed: str = ""):
    """启动期「快速评分」选临时出口（v1.19.8，v1.19.9.5 压缩墙钟）。

    与 `_bootstrap_probe` 的分工：后者只做一次握手、谁先通用谁，实测等价于
    「把清单第一条当成钦定 IP」——而 DEFAULT_IPS 的顺序是历史样本排序，不是当下最优。
    这里改为「等间隔抽样 + 每候选 N 次采样 + ip_score.pick_best」，
    所以端口就绪时用的出口一定带评分依据，而不是抽签结果。

    seed：上次评分结果（时段缓存）。它**不直接采用**，而是作为额外候选加入本次
    快速评分——TTL 只说明分数还算新，不说明它现在仍是抽样里最快的。这样既保留了
    缓存的信息，又保证"启动出口完全由评分决定"，且日志不会永远显示同一个 IP。

    墙钟（v1.19.9.5）：三处串行改成并发/软截止，实测 2.64s → 1.04–1.16s。
      1) 每候选的 N 次采样并发发起（`_probe_ip_burst`），不再"握手 + 0.2s 间隔 + 握手"；
      2) colo 探测与握手评分**同时发起**，排序前只等 `_BOOTSTRAP_COLO_GRACE`。
         旧写法是"握手全部返回 → 再单独探中选项的 colo"，两段相加（0.38s 白等）；
         更早那版是"先探完 colo 再握手"，实测把启动推到 11s——别退回去；
      3) 等样本用软截止 `_BOOTSTRAP_SOFT_S`：卡住的候选不再拖住端口，
         但有效样本不足 `_BOOTSTRAP_KEEP_MIN` 时补一次 `_BOOTSTRAP_STRAGGLER_S`。

    完整池（默认 50 条 / 受限 88 条 × 5 次采样）交给后台 `_startup_score`，
    它按"跨档 / 快 25% / 总分低 15%"三种理由复核，见 `_switch_verdict`。

    返回 (ip, info)；抽样全失败时返回 (None, None)，由调用方退回顺序握手兜底。
    """
    sampled = _spread_sample(candidates, _BOOTSTRAP_SAMPLE)
    pool = list(sampled)
    if seed and seed not in pool:
        pool.insert(0, seed)             # 缓存候选与抽样同台比较，不做特殊优待
    if not pool:
        return None, None

    # v1.19.9.2：先摘掉远机房先验，再评分。
    # 不能再用「纯 pick_ip_fast」——它的定位是「故障切换只回答谁能用、不做机房排序」，
    # 拿它选启动出口等于让伦敦和西雅图同台比 p50：实测选中 162.159.129.1（LHR 860ms）
    # 而非 104.16.61.108（SEA 922ms），整台机器绕大洲，google 首字节 5.2s 才被动换边。
    # 摘除后不足 KEEP_MIN 条说明抽样里没有近机房，此时回退全池（远机房仍是唯一出路）。
    keep = [ip for ip in pool if ip not in _FAR_EDGE_HINTS]
    dropped = len(pool) - len(keep)
    if len(keep) < _BOOTSTRAP_KEEP_MIN:
        keep, dropped = list(pool), 0

    metric_tasks = {asyncio.create_task(
        _probe_ip_burst(ip, port, hostname, path,
                        timeout=_EDGE_PROBE_TIMEOUT, samples=_BOOTSTRAP_REPEATS)):
        ip for ip in keep}
    info_tasks = {asyncio.create_task(
        _probe_info(ip, port, hostname, timeout=_BOOTSTRAP_COLO_TIMEOUT)): ip
        for ip in keep}

    metrics: list[tuple[str, dict]] = []
    try:
        done, pending = await asyncio.wait(set(metric_tasks), timeout=_BOOTSTRAP_SOFT_S)
        for t in done:
            if not t.cancelled() and not t.exception() and isinstance(t.result(), dict):
                metrics.append((metric_tasks[t], t.result()))
        if len(metrics) < _BOOTSTRAP_KEEP_MIN and pending:
            more, pending = await asyncio.wait(pending, timeout=_BOOTSTRAP_STRAGGLER_S)
            for t in more:
                if not t.cancelled() and not t.exception() and isinstance(t.result(), dict):
                    metrics.append((metric_tasks[t], t.result()))
    finally:
        for t in metric_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*metric_tasks, return_exceptions=True)
    if not metrics:
        for t in info_tasks:                      # 未用到的 colo 探测一并收掉
            t.cancel()
        await asyncio.gather(*info_tasks, return_exceptions=True)
        return None, None

    # colo 只用于"同档重排"，通常在握手完成前就回来了（实测 8/8 有 colo、收尾 0.00s）
    colo_of: dict[str, str] = {}
    try:
        idone, _ipending = await asyncio.wait(set(info_tasks),
                                             timeout=_BOOTSTRAP_COLO_GRACE)
        for t in idone:
            if t.cancelled() or t.exception():
                continue
            d = t.result()
            colo_of[info_tasks[t]] = str((d or {}).get("colo", "")).upper()
    finally:
        for t in info_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*info_tasks, return_exceptions=True)

    ranked: list[tuple[str, dict, str]] = []
    for ip, m in metrics:
        # 同一洲内仍按偏好序加档（LAX 0 / SJC 30 / SEA 60…），避免"离得近但更慢"
        pen = _colo_penalty_for(colo_of.get(ip, ""))
        adj = dict(m)
        if pen > 0:
            adj["score"] = round(adj["score"] + pen, 1)
            adj["colo_pen"] = colo_of.get(ip) or "?"
        ranked.append((ip, adj, colo_of.get(ip, "")))
    ranked.sort(key=lambda t: (t[1]["score"], t[0]))
    ip, m, colo = ranked[0]

    info: dict = {"colo": colo} if colo else {}
    info.update({
        "_probe_ms": m["p50"], "_probe_n": len(metrics), "_score": m["score"],
        "_p50": m["p50"], "_p90": m["p90"], "_loss": m["loss"], "_repeats": m["n"],
    })
    tail = " + 上次评分结果" if seed and seed not in sampled else ""
    note = f"，剔除 {dropped} 条远机房候选" if dropped else ""
    print(f"[tunnel] 启动快速评分：等间隔抽样 {len(sampled)} 条{tail}"
          f"（每项 {_BOOTSTRAP_REPEATS} 次并发采样）选出 {ip}"
          f"（p50 {m['p50']:.0f}ms，{colo or '?'}{note}）", flush=True)
    return ip, info


async def _startup_score() -> None:
    """启动期后台评分（v1.19.2）。

    为什么需要它：完整评分（colo 探测 + 每候选 5 次握手）实测 9–16s，
    旧流程把它放在 start_server **之前**——这段时间端口根本没在监听，
    用户体感是"代理起不来"，而不是"起来了但慢"。

    为什么必须等空闲：第一版是"端口一起来就评分"，结果评分与首批请求抢握手，
    实测首条 204 从 0.8s 劣化到 **16.8s**，且测量本身被污染（选到 LAX p50 922ms）。
    这与 `_ip_recheck_loop` 的第一条约束是同一件事：有活跃请求时扫描＝自己制造拥塞。
    现在等一个 1s 的真空闲窗口（最多 45s）；等不到就降级为"轻量确认"——
    只比较当前出口与一个备选，各 2 次采样，干扰小得多。

    与 `_ip_recheck_loop` 的差别：不等满 2 小时，且完成后必须写缓存
    （否则下次冷启动又得重评）。
    """
    global ACTIVE_IP, ACTIVE_COLO
    try:
        # --- 等真空闲 ---
        deadline = time.monotonic() + _STARTUP_SCORE_WAIT
        while time.monotonic() < deadline:
            if _ACTIVE_REQ == 0:
                await asyncio.sleep(1.0)
                if _ACTIVE_REQ == 0:
                    break
            await asyncio.sleep(0.5)
        light = _ACTIVE_REQ > 0

        old = ACTIVE_IP
        if light:
            # 轻量确认：只比"当前出口"与一个备选。宁可少测，也不在用户已经在
            # 用链路的时候打 30 次并发握手。
            pool = [p for p in (_edge_candidates(old or "")) if p != old][:1]
            cands = ([old] if old else []) + pool
            if not cands:
                return
            new_ip, info = await pick_ip(
                UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH, cands,
                CFG_PREFER, CFG_EXCLUDE, CFG_PREFER_COLO)
            print("[tunnel] 启动后一直有请求，改为轻量确认（只比当前出口 + 1 个备选）",
                  flush=True)
        else:
            new_ip, info = await pick_ip(
                UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH,
                _edge_candidates(old or ""), CFG_PREFER, CFG_EXCLUDE, CFG_PREFER_COLO)
        if not new_ip:
            print("[tunnel] 后台评分未找到可用边缘，保持当前出口", flush=True)
            return
        colo = str((info or {}).get("colo", "")).upper()
        # v1.19.9.3：没有有效延迟就是"没评分"，不是"评了 0 毫秒"。
        # 实测踩到：边缘整体抖动时 pick_ip 走"逐个握手"兜底，返回的 info 只带
        # colo、不带 _p50；这里用 `or 0` 把它读成 0ms，于是"0ms 比当前 953ms
        # 快得多"——按档位规则直接换边，还把这个空评分写进缓存，下次启动又因
        # "没有质量数据"作废，白跑一次完整评分。0ms 物理上也不可能。
        _raw_p50 = (info or {}).get("_p50")
        if not _raw_p50:
            print("[tunnel] 后台评分未取得有效延迟（多为边缘整体抖动），"
                  "保持当前出口且不覆盖缓存", flush=True)
            return
        p50 = float(_raw_p50)
        p90 = (info or {}).get("_p90") or 0
        loss = round(((info or {}).get("_loss") or 0) * 100)
        if _ip_quality_bad(info):
            print(f"[tunnel] 后台评分质量不达标（p50 {p50:.0f}ms / 丢包 {loss}%）："
                  f"不切换、不写缓存", flush=True)
            return
        # 换边前同口径复核一次。启动期的测量最容易被打扰（首批请求、系统代理
        # 握手中），用一次评分推翻"已经在服务"的出口没有说服力——实测出现过
        # HKG(p50≈450ms) 被换成 LAX(p50=937ms)。规则：新候选必须比当前出口
        # 快 25% 以上才换，否则保持，并把当前出口的实测分数写进缓存。
        #
        # v1.19.9.2：机房档位优先于「快 25%」。实测回归（2026-12-07）——当前出口
        # 被启动快速评分选成 LHR（握手 860ms），后台完整评分给出 SEA（922ms）时
        # 「快 25%」把它挡了回去，于是整台机器一直绕伦敦，直到 google 首字节
        # 5.2s 超时才被动换边。跨大洲多付的 200–300ms 不在握手 p50 里体现，
        # 却压在每条请求上。所以「换到更近的机房」只要求不慢过 1.8 倍。
        if new_ip != old and old:
            m_old = await _probe_ip_metric(old, UPSTREAM_PORT, UPSTREAM_HOST, UPSTREAM_PATH)
            old_ok = isinstance(m_old, dict) and bool((m_old or {}).get("p50"))
            # v1.19.9.4：复核不可信（探测失败/质量判坏）时**不换边、不写缓存**。
            # 实测（00:05）：当前出口 SEA 的复核样本被判坏，代码就无条件换到
            # LAX 104.18.229.151；而同一时刻复测那台 LAX 是 score 3167 / 丢包 33%。
            # 用坏样本做对比，换过去只是换一台同样抖的机器。真坏了由请求路径的
            # 首字节看门狗（12s 换边）负责，不靠这里。
            old_bad = (not old_ok) or _ip_quality_bad(m_old)
            p50_old = (m_old or {}).get("p50") or 0
            old_pen = _colo_penalty_for(ACTIVE_COLO)
            new_pen = _colo_penalty_for(colo)
            sc_new = (info or {}).get("_score")
            sc_old = (m_old or {}).get("score")
            verdict = _switch_verdict(p50, p50_old, sc_new, sc_old,
                                      old_pen, new_pen, old_bad=old_bad)
            if not verdict:
                if old_bad:
                    print(f"[tunnel] 后台评分给出 {new_ip}（p50 {p50:.0f}ms，{colo or '?'}），"
                          f"但当前出口 {old} 的复核不可信（探测失败或质量不达标），"
                          f"证据不足不换边、不覆盖缓存", flush=True)
                    return
                _save_cached_ip(old, {
                    "colo": ACTIVE_COLO,
                    "_score": m_old.get("score"), "_p50": m_old.get("p50"),
                    "_p90": m_old.get("p90"), "_loss": m_old.get("loss"),
                }, CFG_PREFER, UPSTREAM_HOST)
                print(f"[tunnel] 后台评分给出 {new_ip}（p50 {p50:.0f}ms，{colo or '?'}），"
                      f"未明显优于当前出口 {old}（p50 {p50_old:.0f}ms，"
                      f"{ACTIVE_COLO or '?'}），保持不切换", flush=True)
                return
            if verdict == "tier":
                tier_gap = (old_pen or 0.0) - (new_pen or 0.0)
                print(f"[tunnel] 后台评分给出 {new_ip}（p50 {p50:.0f}ms，{colo or '?'}）"
                      f"机房档位优于当前 {old}（{ACTIVE_COLO or '?'}，"
                      f"档位差 {tier_gap:.0f}ms），跨档换边（不要求快 25%）", flush=True)
            elif verdict == "score":
                print(f"[tunnel] 后台评分给出 {new_ip}（p50 {p50:.0f}ms，{colo or '?'}）"
                      f"p50 未快 25%，但总分 {float(sc_new):.0f} 明显优于当前 {old}"
                      f"（{float(sc_old):.0f}），按尾延迟换边", flush=True)
        _save_cached_ip(new_ip, info, CFG_PREFER, UPSTREAM_HOST)
        if p50:
            _IP_BASE_P50[new_ip] = float(p50)
        if new_ip != old:
            ACTIVE_IP = new_ip
            if colo:
                ACTIVE_COLO = colo
            # 必须重置预热池：池里还是旧 IP 的连接，不重置等于新出口不生效
            _reset_tunnel_pool()
            print(f"[tunnel] 后台评分完成：{old} -> {new_ip}"
                  f"（{colo or '?'}，p50 {p50:.0f}ms），新连接使用新边缘", flush=True)
        else:
            print(f"[tunnel] 后台评分确认 {new_ip} 最优（{colo or '?'}，"
                  f"p50 {p50:.0f}ms p90 {p90:.0f}ms 丢包 {loss}%），已写入缓存", flush=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[tunnel] 后台评分异常 -> {type(exc).__name__}: {exc}", flush=True)


# ==================== v1.20.1：换边评级（C1/C2）与低干扰窗口（B） ====================
def _switch_pool(dead: str, limit: int = _SWITCH_CANDIDATES) -> list[str]:
    """换边评级用的候选池：置顶 2 条 + 其余等间隔抽样。

    C1 重做：为什么不直接 `[:limit]`——`edges.txt` 是按**上次**评分排的，几小时后
    置顶项可能整体失效，只取前缀等于把"上次的结论"当成"现在的结论"（1177 仓库
    的 `edges.txt` 是空的，回落到内置清单的历史顺序，才会出现"换到全池倒数第 12"
    的现象）。等间隔抽样在同样的探测次数内覆盖全池，同时保留置顶项——它们大概率
    仍是最好的，把 100% 的探测预算花在"重新验证旧结论"上不划算。
    """
    pool = list(_edge_candidates(dead))
    if len(pool) <= limit:
        return pool
    head = pool[:2]
    need = limit - len(head)
    if need <= 0:
        return head[:limit]
    tail = [ip for ip in pool[2:] if ip not in head]
    return head + _spread_sample(tail, need)


def _switch_worthwhile(cur_p50: float, cur_score: float,
                       new_p50: float | None, new_score: float | None) -> bool:
    """复测换边前问一句：新候选真的值得换吗。

    没有这道门槛，整池都慢时每轮都会换到"同样慢的邻居"——只增加抖动与连接池
    重建成本，不会更快。两条并列判据（任一成立即可）：
      · p50 至少快 20%（串行口径的常态差距是 30–80ms，20% 是一定能感知的量级）；
      · 总分至少低 150ms（覆盖"p50 只快一点、p90 好一半"的候选）。
    任一缺失时按不换处理：宁可不动，等下一轮。
    """
    if cur_p50 and new_p50 and new_p50 <= cur_p50 / _SWITCH_RATIO:
        return True
    if cur_score and new_score and new_score <= cur_score - _SWITCH_SCORE_GAIN:
        return True
    return False


async def _rate_candidates(dead: str, limit: int = _SWITCH_CANDIDATES,
                           budget: float = _SWITCH_QUALITY_BUDGET,
                           samples: int = _SWITCH_REPEATS) -> list[tuple[str, dict, str]]:
    """换边专用评级：并发采样 + 机房档位加工厂分，返回按总分升序的清单。

    C2 重做：与 `pick_ip_fast` 的分工（两者都保留，不是替换关系）
      · `pick_ip_fast` 回答「谁现在能用」——单次握手，用于数据面故障切换的兜底；
      · 本函数回答「谁接下来半小时好用」——3 次采样才看得见 p90 与丢包。
    为什么并发：换边发生在用户已经在卡的时刻，6 条 × 3 次串行要 2s+，并发约 1s。
    为什么有 budget：故障切换在数据面热路径上且持换边锁，评级不能把用户拖住；
    到点就用已有样本排序，凑不出结论时由调用方退回快速探测。
    结果**不写缓存**：并发采样低估抖动，写进去会让下次启动把替补当首选、
    绕过质量闸门；缓存的唯一写入方仍是带串行 p50/丢包的评分路径。
    """
    rest = _switch_pool(dead, limit)
    if not rest:
        return []
    metric_tasks = {asyncio.create_task(_probe_ip_burst(
        ip, UPSTREAM_PORT, UPSTREAM_HOST, UPSTREAM_PATH,
        timeout=_EDGE_PROBE_TIMEOUT, samples=samples)): ip for ip in rest}
    info_tasks = {asyncio.create_task(_probe_info(
        ip, UPSTREAM_PORT, UPSTREAM_HOST, timeout=_BOOTSTRAP_COLO_TIMEOUT)): ip
        for ip in rest}
    all_tasks = list(metric_tasks) + list(info_tasks)
    try:
        done, pending = await asyncio.wait(all_tasks, timeout=budget)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    except asyncio.CancelledError:
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        raise

    metrics: dict[str, dict] = {}
    for t, ip in metric_tasks.items():
        if t.cancelled() or t.exception() is not None:
            continue
        r = t.result()
        if isinstance(r, dict) and r.get("p50"):
            metrics[ip] = r
    colos: dict[str, str] = {}
    for t, ip in info_tasks.items():
        if t.cancelled() or t.exception() is not None:
            continue
        d = t.result()
        if isinstance(d, dict):
            colos[ip] = str(d.get("colo", "") or "").upper()

    ranked: list[tuple[str, dict, str]] = []
    for ip, m in metrics.items():
        # 已判坏的候选不参与排序：换过去只是继续卡（换边不是"随便找个活的"）
        if _ip_quality_bad({"_score": m.get("score"), "_loss": m.get("loss")}):
            continue
        colo = colos.get(ip, "")
        pen = _colo_penalty_for(colo)      # colo 是软信号：拿不到就按不罚处理
        adj = dict(m)
        if pen > 0:
            adj["score"] = round(float(adj["score"]) + pen, 1)
            adj["colo_pen"] = colo or "?"
        ranked.append((ip, adj, colo))
    ranked.sort(key=lambda t: (t[1]["score"], t[0]))
    return ranked


def _commit_edge(new_ip: str, colo: str) -> None:
    """把选中的边缘落到全局状态：换 IP、记机房、重置预热池。

    必须重置预热池：池里还是旧 IP 的连接，不重置等于新出口不生效。
    换边与复测两条路径共用这里，避免"换了 IP 忘了重置池"这类分叉。
    """
    global ACTIVE_IP, ACTIVE_COLO
    ACTIVE_IP = new_ip
    if colo and colo != "?":
        ACTIVE_COLO = colo
    _reset_tunnel_pool()


async def _quality_switch() -> bool:
    """按评级结果换边（由复测触发）。返回是否真的换了。

    与 `_switch_edge` 的分工：
      · `_switch_edge` 是"当前出口坏了，先找个能用的"——速度优先，快速探测；
      · 本函数是"当前出口能用但慢"——质量优先，多采样评级 + 值得换的判据。
    评级放在锁外做，只在提交时持锁并复核 `ACTIVE_IP` 没被故障切换改过：
    否则"用户正在卡"的故障切换会被一次 3s 的质量评级堵住。
    """
    global ACTIVE_IP, _FAILOVER_LOCK
    old = ACTIVE_IP
    if not old:
        return False
    if _HEALTH_LAST and _HEALTH_LAST.get("ip") != old:
        # 对照值属于别的出口（期间发生过换边）：本轮不动，等下一次复测
        print("[tunnel] 复测换边：缺当前出口的实测对照值，本轮不换", flush=True)
        return False
    # 空字典 = 刚才的健康检查连一次握手都没成——这不是"没有更优候选"，
    # 而是"当前出口已经不可用"，此时只要有可用候选就该换，不能再等值得换的判据。
    dead_edge = not _HEALTH_LAST
    ranked = await _rate_candidates(old)
    if not ranked:
        print("[tunnel] 复测换边：候选全部不可用或已判坏，保持当前边缘", flush=True)
        return False
    if _ACTIVE_REQ > _QUIET_MAX_ACTIVE * 2:
        # 评级期间来了大批请求（用户开始下载/翻页）：这批样本已被污染，放弃
        print(f"[tunnel] 复测换边：评级期间并发升至 {_ACTIVE_REQ}，本轮放弃"
              f"（测量已被污染）", flush=True)
        return False
    # 同机房优先：跨机房只在同机房没有可用候选时放行（跨机房会让之后每条连接
    # 都多付一个跨洲往返，而 p50 的这点优势抵不过它）
    pool = ranked
    if ACTIVE_COLO:
        same = [t for t in ranked if t[2] == ACTIVE_COLO]
        if same:
            pool = same
        else:
            print(f"[tunnel] 复测换边：同机房 {ACTIVE_COLO} 已无可用候选，"
                  f"本次放行异地切换保可用", flush=True)
    new_ip, m, new_colo = pool[0]
    cur_p50 = float(_HEALTH_LAST.get("p50") or 0.0)
    cur_score = float(_HEALTH_LAST.get("score") or 0.0)
    if not dead_edge and not _switch_worthwhile(cur_p50, cur_score,
                                                m.get("p50"), m.get("score")):
        print(f"[tunnel] 复测换边：最优候选 {new_ip}"
              f"（p50 {float(m.get('p50') or 0):.0f}ms）未明显优于当前 {old}"
              f"（p50 {cur_p50:.0f}ms），保持不换", flush=True)
        return False
    if _FAILOVER_LOCK is None:
        _FAILOVER_LOCK = asyncio.Lock()
    async with _FAILOVER_LOCK:
        if ACTIVE_IP != old:               # 评级期间被故障切换改过：以它为准
            print("[tunnel] 复测换边：评级期间出口已被故障切换更新，放弃本轮", flush=True)
            return False
        _commit_edge(new_ip, new_colo)
    # 这里**不写缓存、不写基线**：并发采样低估抖动，用它覆盖缓存会让下次启动
    # 把"替补"当首选。新出口的基线由下一轮复测的串行采样建立。
    print(f"[tunnel] 复测换边 {old} -> {new_ip}"
          f"（{new_colo or '?'}，p50 {float(m.get('p50') or 0):.0f}ms/"
          f"{float(m.get('p90') or 0):.0f}ms，评级 {len(ranked)} 条"
          f"{'，当前出口握手全失败' if dead_edge else ''}），"
          f"新连接使用新边缘", flush=True)
    return True


async def _wait_quiet_window(max_active: int = _QUIET_MAX_ACTIVE,
                             total: float = _QUIET_WAIT_S) -> bool:
    """等一个"低干扰"窗口：并发不高于阈值，且连续 1s 仍不高于阈值。

    为什么是"低水位"而不是"归零"：浏览器不是"用到才连"的客户端，keep-alive /
    SSE / 扩展轮询会让 `_ACTIVE_REQ` 长期停在 5–10，要求归零等于永远等不到——
    这正是原 bug。连续两次采样才认，是为了避开"恰好擦阈值"的抖动。
    """
    waited = 0.0
    while waited < total:
        if _ACTIVE_REQ <= max_active:
            await asyncio.sleep(1.0)
            if _ACTIVE_REQ <= max_active:
                return True
            waited += 1.0
        await asyncio.sleep(2.0)
        waited += 2.0
    return False


async def _ip_recheck_loop() -> None:
    """低频后台复测：判据轻、动作重，两者分开处理。

    三条约束（v1.20.1 重写）：
      1) **判据不判空闲**：只对当前出口串行 3 次握手（约 1.5s）。这点噪声不值得
         用"等空闲"去换——旧实现要求 `_ACTIVE_REQ == 0`，于是它一次都没跑过；
      2) **动作才等低干扰窗口**：评级要打 6×3 次握手，必须避开用户正在传大文件；
      3) **换不动就退避**：整池都慢时每 20 分钟换一次"同样慢的邻居"只会更抖，
         所以"没有明显更优候选"时把间隔翻倍，上限 2h。
    """
    global ACTIVE_IP, ACTIVE_COLO
    interval = _IP_RECHECK_INTERVAL
    while True:
        await asyncio.sleep(interval)
        try:
            if not AUTO_MODE or not ACTIVE_IP:
                continue
            if not await _ip_health_check():          # 轻量判据：不判空闲
                interval = _IP_RECHECK_INTERVAL
                continue
            if not await _wait_quiet_window():        # 重活：等低干扰窗口
                print(f"[tunnel] 复测：{_QUIET_WAIT_S:g}s 内等不到低干扰窗口"
                      f"（并发 >{_QUIET_MAX_ACTIVE}），本轮不换边", flush=True)
                continue
            if await _quality_switch():
                interval = _IP_RECHECK_INTERVAL
            else:
                interval = min(interval * 2, _IP_RECHECK_MAX)
                print(f"[tunnel] 复测：本轮未换边，下一次间隔放宽到 {interval:g}s",
                      flush=True)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f"[tunnel] 复测异常 -> {type(exc).__name__}: {exc}", flush=True)


async def _edge_reselect_loop(start_interval: float = 20.0,
                             max_interval: float = 120.0) -> None:
    """无可用边缘时的自愈重选（v1.19.9.6）。

    触发条件：启动期优选零结果（ACTIVE_IP is None）。此前的行为是打印
    「全部候选 IP 失败，回退系统 DNS」后一路照旧跑——而该网络下 workers.dev
    被污染，回退 DNS 等于把每条隧道请求都送进黑洞，且没有任何路径会把状态改回来，
    只能人工重启。2026-12-09 02:24 就是这样整机无隧道跑了 1 小时。

    本循环从 CANDIDATES（热重载会更新）重跑 pick_ip，成功即接管：
    写 ACTIVE_IP/ACTIVE_COLO + 重置预热池，新连接立刻走新边缘；失败按
    20s→40s→80s→120s 退避，不设上限——只要进程活着就一直试。

    只在 ACTIVE_IP 为空时工作：已有可用出口时重选属于 _startup_score /
    _ip_recheck_loop 的职责，两者混在一起会互相覆盖。
    """
    global ACTIVE_IP, ACTIVE_COLO
    interval = start_interval
    attempt = 0
    while True:
        await asyncio.sleep(interval)
        if ACTIVE_IP:                     # 别处已恢复（换边/后台评分），退出
            return
        attempt += 1
        try:
            pool = _edge_candidates("") or list(CANDIDATES)
            ip, info = await pick_ip(
                UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH,
                pool, CFG_PREFER, CFG_EXCLUDE, CFG_PREFER_COLO)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ip, info = None, None
            print(f"[tunnel] 边缘重选第 {attempt} 次异常 -> {type(exc).__name__}: {exc}",
                  flush=True)
        if ip:
            colo = str((info or {}).get("colo", "")).upper()
            ACTIVE_IP = ip
            if colo:
                ACTIVE_COLO = colo
            _reset_tunnel_pool()           # 池里若还是旧 IP，新出口不会生效
            _save_cached_ip(ip, info, CFG_PREFER, UPSTREAM_HOST)
            p50 = (info or {}).get("_p50")
            extra = f"，p50 {p50:.0f}ms" if p50 else ""
            print(f"[tunnel] 边缘重选成功（第 {attempt} 次）：启用 {ip}"
                  f"（{colo or '?'} / {COLO_COUNTRY.get(colo, '?')}{extra}），"
                  f"新连接立即使用该边缘", flush=True)
            return
        interval = min(interval * 2, max_interval)
        print(f"[tunnel] 边缘重选第 {attempt} 次仍无可用候选（{len(pool)} 个），"
              f"{interval:g}s 后重试", flush=True)


async def _open_with_failover(host: str, port: int, force_new_edge: bool = False,
                             url: str | None = None):
    """建立隧道；当前边缘 IP 握手失败时自动换一个 IP 再试（v1.3.1）

    只在「连接层失败」时换 IP：落点明确拒绝转发目标（TargetRejected）属于
    目标侧问题，换边缘 IP 无意义，直接上报给浏览器。
    force_new_edge=True 用于「首字节超时换边重试」：握手本身是成功的，
    但该边缘的数据面不返回字节，所以直接把它拉黑换下一个。
    """
    global ACTIVE_IP, _FAILOVER_LOCK

    if force_new_edge and AUTO_MODE and ACTIVE_IP:
        # v1.18：首字节超时**不再立即换边缘 IP**，但也不能永不退役。
        #
        # 原逻辑：stall -> 拉黑当前 IP（45s 冷却）-> 探测候选 -> 换成"握手最快"的那个
        # -> 持久化到 .ip_cache。问题是 CF 的 anycast 候选横跨 HKG / LHR / SJC，
        # "握手最快"并不等于"离用户最近"——一次 YouTube stall 就把 ACTIVE_IP
        # 换到了伦敦，之后**所有**请求都要多付一个跨洲往返（实测 ×2）。
        # 但反过来「永不换边」会让「握手能通、数据面完全不通」的坏边缘永久占据
        # ACTIVE_IP，该站每次连接都吃满看门狗（22s × 0.65 = 14.3s）。
        # 折中：stall 计入失败票（超时按 2 票），达到退役阈值才换边；
        # 换边时仍受「同机房」约束（见下面的 ACTIVE_COLO 判断）。
        stalled = 0
        for _ in range(2):                 # stall 算两票，与连接层超时一致
            if _note_edge_failure(ACTIVE_IP):
                stalled = 1
        if not stalled:
            return await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=20)
        # 已达到退役阈值：允许跨机房（"还在不在"优先于"快不快"），再走落点重试
        _EDGE_FAILS.pop(ACTIVE_IP, None)
        if await _switch_edge(allow_cross_colo=True):
            return await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=20)
        print("[tunnel] stall 达阈值但换边未成功，保留当前边缘继续重试", flush=True)
        return await asyncio.wait_for(
            _open_once(host, port, allow_pool=False, url=url), timeout=20)

    try:
        conn = await asyncio.wait_for(_open_once(host, port, url=url), timeout=20)
        _EDGE_FAILS.pop(ACTIVE_IP, None)
        return conn
    except TargetRejected as rej:
        # 换边缘 IP 对「目标侧拒绝」确实没用，但落点那一跳本身也会抖：
        # 免费落点刚被唤醒、边缘到落点的建连瞬时失败，都会表现成 TargetRejected。
        # 同边缘重试一次的成本只有约 0.3 秒，比让浏览器整页 502 划算得多。
        msg_low = str(rej).lower()
        # 落点唤醒窗口的特殊重试：Render 免费实例 15 分钟无流量即休眠，
        # 唤醒需 3–20 秒；唤醒的头几秒落点侧 DNS 服务尚未就绪，会把目标解析
        # 报成「DNS resolution failed」（来自落点 target_policy.resolve_public）。
        # 这种失败不是目标问题，而是落点还没醒透——0.3 秒后重试几乎必然再失败。
        # 这里识别该特征，把重试间隔拉长到覆盖唤醒窗口，给落点 DNS 留出就绪时间。
        # 代价：单个此类请求多等约 3 秒；收益：YouTube 视频流（googlevideo 节点
        # 落在 CF 段、只能走落点）在唤醒窗口内不再直接 502。
        dns_wake = "dns resolution failed" in msg_low
        await asyncio.sleep(3.0 if dns_wake else 0.3)
        try:
            conn = await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=15)
            _EDGE_FAILS.pop(ACTIVE_IP, None)
            return conn
        except TargetRejected:
            raise
        except Exception:
            raise rej
    except Exception as first:
        # 瞬时抖动先在同一 IP 上重试一次：浏览器一条关键子资源失败就会整页超时，
        # 把单次握手超时直接抛成 502 太贵。重试仍失败才进入退役/换边逻辑。
        await asyncio.sleep(0.25)
        retry_err: Exception | None = None
        try:
            conn = await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=15)
            _EDGE_FAILS.pop(ACTIVE_IP, None)
            return conn
        except Exception as e:
            retry_err = e

        if not AUTO_MODE or not ACTIVE_IP:
            raise

        dead = ACTIVE_IP
        # 单次失败只记录、不换边。浏览器并发 8–30 条连接时，
        # 一次抖动就给整个边缘判死刑会迅速把所有候选打进冷却。
        # 但「SYN 被吞（超时）」和「连接被拒」不是一回事：前者说明这个 IP
        # 此刻整条路有去无回，后者往往只是对端瞬时拒绝。所以超时按两票计——
        # 一次请求内的两次超时就够退役阈值，当场换边并在同一请求内重试，
        # 而不是让用户先吃一个 502。
        strikes = sum(
            2 if isinstance(e, asyncio.TimeoutError) else 1
            for e in (first, retry_err) if e is not None
        )
        retired = False
        for _ in range(strikes):
            retired = _note_edge_failure(dead) or retired
        if not retired:
            raise

        # 连接层失败也统一走 _switch_edge，不再内联一套换边逻辑。
        # 内联版本有两个缺陷（perf-auditor P0-1）：
        #   ① 不累加 _CROSS_BLOCKED，所以"连续 3 次拦截后放行异地机房"的
        #      逃生口永远不触发；
        #   ② 拦下跨机房切换后，直接在**同一个已判死的 IP** 上再连 20 秒，
        #      等于该边缘在连接层整体故障（SYN 超时/被拒）时永久不可用。
        # 复用 _switch_edge 后：拦截计数、3 次放行、冷却、落盘、池重置都在一处。
        if ACTIVE_IP != dead:
            # 并发请求已经完成切换，直接沿用新 IP 重试
            conn = await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=20)
            _EDGE_FAILS.pop(ACTIVE_IP, None)
            return conn
        if not await _switch_edge():
            # 换不了边：固定边缘（pinned_ip / 未开自动优选）、或候选全在不同机房
            # 且尚未达到 3 次放行门槛。此时**必须保留原来"同边缘再试一次"的兜底**，
            # 否则等于把一条本该能通的连接直接变成 502（实测 chatgpt 出现 1/8 失败）。
            # 与旧实现的差别只在：这次失败已计入 _CROSS_BLOCKED / _EDGE_FAILS，
            # 连续失败时那条"3 次后放行异地机房"的逃生口终于能触发。
            print(f"[tunnel] 边缘 {dead} 无法换边，同边缘最后重试一次", flush=True)
            conn = await asyncio.wait_for(
                _open_once(host, port, allow_pool=False, url=url), timeout=20)
            _EDGE_FAILS.pop(ACTIVE_IP, None)
            return conn
        conn = await asyncio.wait_for(
            _open_once(host, port, allow_pool=False, url=url), timeout=20)
        _EDGE_FAILS.pop(ACTIVE_IP, None)
        return conn


async def _open_landing_route(host: str, port: int,
                              force_new_edge: bool = False):
    """显式走落点建一条隧道（不看 _LEG_URL，强制用落点入口）。

    v1.0.2（修复）：所有「/direct 失败 → 降级落点」的路径都必须调它。
    _open_once 默认按 _LEG_URL[host] 取入口，而决策为 /direct 的目标该表里
    存的正是 /direct 的 URL —— 旧代码在自连失败后调 _open_with_failover，
    实际又把同一条 /direct 拨了一遍，同一请求内等于没有降级。
    """
    if LANDING_OFF or PROXYIP_ON or not UPSTREAM:
        raise RuntimeError("未配置可用落点（无落点模式/公用反代模式）")
    return await _open_with_failover(host, port, force_new_edge=force_new_edge,
                                     url=_landing_url(host))


async def _switch_edge(allow_cross_colo: bool = False) -> bool:
    """探测候选并切换 ACTIVE_IP；返回是否真的换了。

    allow_cross_colo=True 用于「当前边缘已被判定为坏」的场景：此时"能不能通"
    优先于"快不快"，异地机房也必须接受，否则会永久停在一条死路上。
    """
    # _FAILOVER_LOCK 必须一起声明：下面 `if _FAILOVER_LOCK is None` 读它、再赋值。
    # 漏声明会让 Python 把它当局部变量，读取时抛
    # UnboundLocalError: cannot access local variable '_FAILOVER_LOCK' ——
    # 结果是**换边永远失败**，而且只在真的需要换边时才暴露（生产日志实测）。
    global ACTIVE_IP, ACTIVE_COLO, _CROSS_BLOCKED, _FAILOVER_LOCK
    if not AUTO_MODE or not ACTIVE_IP:
        return False
    if _FAILOVER_LOCK is None:
        _FAILOVER_LOCK = asyncio.Lock()
    async with _FAILOVER_LOCK:
        dead = ACTIVE_IP
        FAILED_UNTIL[dead] = time.time() + _FAILOVER_IP_COOLDOWN
        # C2：不再用"单次握手"决定一条要跑半小时的链路。评级对 6 条候选各做 3 次
        # 并发采样（墙钟约 1s），同时承担 C1（置顶 + 等间隔抽样）与质量闸门
        # （换过去也是坏的就不换）。到预算还凑不出结论时，退回单次握手快速探测——
        # 这条路径在数据面热路径上，宁可"可用但不够快"，也不能"换边失败"。
        ranked = await _rate_candidates(dead, budget=_SWITCH_FAILOVER_BUDGET)
        if ranked:
            pool = ranked
            if not allow_cross_colo and ACTIVE_COLO:
                same = [t for t in ranked if t[2] == ACTIVE_COLO]
                if same:
                    pool = same            # 同机房有可用候选：优先，不罚跨机房
                else:
                    _CROSS_BLOCKED += 1
                    print(f"[tunnel] 评级 {len(ranked)} 条均不在当前机房 {ACTIVE_COLO}，"
                          f"本次放行异地切换保可用（累计 {_CROSS_BLOCKED} 次）",
                          flush=True)
            new_ip, m, new_colo = pool[0]
            # 这里**不写缓存**：换边是"当前出口坏了，先找个能用的"，评级用并发
            # 采样会低估抖动。写进缓存会让下次启动把替补当首选、绕过质量闸门。
            _commit_edge(new_ip, new_colo)
            print(f"[tunnel] 已切换 {new_ip}  ->  落地机房 {new_colo or '?'} / "
                  f"出口地区 {COLO_COUNTRY.get(str(new_colo).upper(), '?')}"
                  f"（p50 {float(m.get('p50') or 0):.0f}ms/"
                  f"{float(m.get('p90') or 0):.0f}ms，评级 {len(ranked)} 条）",
                  flush=True)
            return True

        # 兜底：评级没有结论（全失败或超预算）→ 回到"谁现在能用"的单次握手探测
        rest = _switch_pool(dead)
        new_ip, info = await pick_ip_fast(
            UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH, rest,
            timeout=2.5, info_timeout=1.0)
        if not new_ip:
            return False
        new_colo = str((info or {}).get("colo") or "").upper()
        if not allow_cross_colo and ACTIVE_COLO and new_colo and new_colo != ACTIVE_COLO:
            _CROSS_BLOCKED += 1
            print(f"[tunnel] 候选 {new_ip} 落地 {new_colo or '?'}，与当前 {ACTIVE_COLO} 不同；"
                  f"跨机房会抬高全链路延迟，本次不切换（连续拦截 {_CROSS_BLOCKED} 次）",
                  flush=True)
            if _CROSS_BLOCKED < 3:
                return False
            print("[tunnel] 同机房候选已连续 3 次不可用，放行一次异地切换保可用", flush=True)
            _CROSS_BLOCKED = 0
        _commit_edge(new_ip, new_colo)
        colo = (info or {}).get("colo") or "?"
        _ms = (info or {}).get("_probe_ms")
        print(f"[tunnel] 已切换 {new_ip}  ->  落地机房 {colo} / "
              f"出口地区 {COLO_COUNTRY.get(str(colo).upper(), '?')}"
              f"（评级无结论，用单次握手兜底{f'，握手 {_ms:.0f}ms' if _ms else ''}）",
              flush=True)
        return True


def _race_note(ok: bool) -> None:
    """记录一次建连结果，供自适应竞速判断失败率。"""
    global _RACE_FAILS, _RACE_OKS
    now = time.time()
    if ok:
        _RACE_OKS.append(now)
    else:
        _RACE_FAILS.append(now)
    # 只在超量时才裁剪，避免每次请求都遍历。
    if len(_RACE_FAILS) > 200:
        cut = now - _RACE_WINDOW * 2
        _RACE_FAILS = [t for t in _RACE_FAILS if t > cut]
    if len(_RACE_OKS) > 200:
        cut = now - _RACE_WINDOW * 2
        _RACE_OKS = [t for t in _RACE_OKS if t > cut]


def _race_decision(host: str) -> bool:
    """本次连接是否值得并发拨两路。

    判据（自适应）：首次访问某主域，或最近 60 秒失败率 >= 10%。
    为什么按主机名而不是全局：一个页面会对同一主域开十几条连接，
    只有第一条需要竞速——后面的失败率会立刻被这一轮结果刷新。
    """
    if RACE_DIAL == "off" or not AUTO_MODE or not ACTIVE_IP:
        return False
    if _RACE_INFLIGHT >= _RACE_INFLIGHT_MAX:
        return False
    if RACE_DIAL == "always":
        return True
    key = route_policy.suffix(host)
    if key not in _RACE_SEEN:
        return True                 # 该站第一次进来：最可能踩到坏边缘
    now = time.time()
    fails = sum(1 for t in _RACE_FAILS if now - t < _RACE_WINDOW)
    oks = sum(1 for t in _RACE_OKS if now - t < _RACE_WINDOW)
    total = fails + oks
    if total < _RACE_MIN_SAMPLES:
        return False
    return fails / total >= _RACE_FAIL_RATE


async def _open_race(host: str, port: int, timeout: float = 4.0):
    """双路并发拨号：同时向当前边缘与一个候选边缘建隧道，先通者胜。

    与 edgetunnel 的 TCP_CONCURRENT_DIAL 同思路，但作用在「本机 -> 边缘」这一段
    ——这是弱网（移动 CMI 出境 0.5-0.8% 丢包、P90 1.2s）下最容易卡住的一段，
    而落点那一跳由 Worker 侧负责，客户端改不了。

    返回 ((reader, writer), ip) 或 None。失败的连接在内部关闭，不泄漏。
    """
    global _RACE_INFLIGHT
    alt = _edge_candidates(ACTIVE_IP)[:1]
    if not alt:
        return None
    _RACE_INFLIGHT += 1
    try:
        tasks: dict[asyncio.Task, str] = {}
        # 主路走预热池（_open_once）：池里已有握手完成的连接，
        # 借出只需一次 bind。绕开池去新建会让竞速反而比单路更慢——
        # 这是首轮实测发现的（chatgpt 落点路径 0.38s -> 1.42s 的根因）。
        tasks[asyncio.create_task(_open_once(host, port))] = ACTIVE_IP
        for ip in alt:
            tasks[asyncio.create_task(
                open_tunnel(UPSTREAM, TOKEN, host, port, ip=ip))] = ip
        pending = set(tasks)
        winner = None
        deadline = time.monotonic() + timeout
        try:
            while pending and winner is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED, timeout=left)
                if not done:
                    break
                for t in done:
                    try:
                        conn = t.result()
                    except Exception:
                        continue
                    # 第一个成功的留下，其余成功的一律关掉（两路都通时只留一条）
                    if winner is None:
                        winner = (conn, tasks[t])
                    else:
                        _safe_close(conn[1])
        finally:
            # 取消对「已完成」的任务无效，其返回值（可能是一条打开好的连接）
            # 会在 gather 里被直接丢弃。这里逐个收回来，非 winner 一律关闭。
            for t in pending:
                t.cancel()
            if pending:
                for r in await asyncio.gather(*pending, return_exceptions=True):
                    if isinstance(r, tuple) and len(r) == 2:
                        try:
                            if winner is None or r[1] is not winner[0][1]:
                                _safe_close(r[1])
                        except Exception:
                            pass
        if winner is None:
            _race_note(False)
            return None
        key = route_policy.suffix(host)
        _RACE_SEEN[key] = time.time()
        if len(_RACE_SEEN) > 400:
            _RACE_SEEN.clear()
        _race_note(True)
        if winner[1] != ACTIVE_IP:
            print(f"[tunnel] 竞速：{host}:{port} 由候选边缘 {winner[1]} 先通"
                  f"（当前 {ACTIVE_IP} 落后），本条沿用该连接", flush=True)
        return winner
    finally:
        _RACE_INFLIGHT -= 1


def _valid_target(host: str, port) -> bool:
    """authority 合法性（v1.13.5 / SEC-12）。

    原先没有任何校验：`CONNECT a.test:99999`、`:0`、`a.test:443:444` 会被原样
    带进隧道，落点侧建连失败后才回 502，用户白等十余秒；非法主机名则变成一次
    无意义的 DNS 查询。这些在入口拒掉只需要一次字符串比较。
    """
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    if not (1 <= p <= 65535):
        return False
    if not host or len(host) > 253:
        return False
    if any(c in host for c in "/\\?#@ \t\r\n"):
        return False
    if ":" in host:
        # 冒号只有 IPv6 字面量才合法；"a:443:444" 这类残留必须是非法目标，
        # 否则它会被当成一个主机名送进 DNS，白白等一轮解析。
        try:
            return ipaddress.ip_address(host.strip("[]")).version == 6
        except ValueError:
            return False
    return True


def _parse_connect_target(target: str) -> tuple[str, int]:
    """解析 CONNECT 的 authority。

    必须优先处理 [IPv6]:port —— 之前的实现直接 partition(":")，
    遇到 [2606:a880:...]:443 会切出 host='[2606'、port='a880:800:...]'，
    int() 抛 ValueError，整条 IPv6 连接直接失败。
    """
    t = target.strip()
    if t.startswith("["):                      # IPv6 字面量，形如 [::1]:443
        end = t.find("]")
        if end != -1:
            host = t[1:end]
            rest = t[end + 1:]
            port = 443
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
            return host, port
    if t.count(":") == 1:                      # 常用形态 host:port
        host, _, port_s = t.partition(":")
        return host.strip("[]"), int(port_s) if port_s.isdigit() else 443
    if ":" in t:                               # 裸 IPv6 无端口
        return t.strip("[]"), 443
    return t, 443


def _tls_handshake_only(buf: bytes) -> bool:
    """判断已发往目标的字节是否仍处在 TLS 握手阶段（只有 handshake/ CCS 记录）。

    只有这种情况才允许换边重试：客户端尚未发出任何应用层数据，
    重放握手字节不会让服务器重复执行请求（避免 POST 被提交两次）。
    出现 application_data(0x17) 或记录不完整以外的类型即判否。
    """
    if not buf:
        return True
    i, n = 0, len(buf)
    while i < n:
        if n - i < 5:
            return True                        # 记录头未收全，仍在握手期
        ctype = buf[i]
        if ctype not in (0x16, 0x14):          # 22=handshake, 20=change_cipher_spec
            return False
        ln = int.from_bytes(buf[i + 3:i + 5], "big")
        if n - i - 5 < ln:
            return True                        # 记录体未收全
        i += 5 + ln
    return True


async def tcp_to_ws(tcp_reader: asyncio.StreamReader, ws_writer: asyncio.StreamWriter,
                    cap: dict | None = None, cipher=_AUTO_CIPHER) -> None:
    """本地 -> 落点。对端断开时静默结束，不向上抛异常。

    cap 用于「换边重试」：cap["on"] 为真时把发出的字节另存一份，
    一旦收到对端任何数据就置 cap["on"]=False 停止记录（此后重放已无意义）。

    cipher：默认（哨兵）用全局 CIPHER；显式传 None 表示这条链路的数据面是裸字节
    （/direct 自连）。加密与否必须由调用方按连接决定，不能用"有没有全局 CIPHER"
    推断——否则同一进程里两条不同类型的连接会互相串改用错模式。
    """
    c = _pick_cipher(cipher)
    try:
        while True:
            data = await tcp_reader.read(CHUNK)
            if not data:
                break
            # v1.19.9（B）：先记快照再发送。原实现"发完 drain 后才记"，被取消时
            # 已经读到、正在 drain 的那一段不在 cap 里 —— 对冲接管时补不进增量，
            # TLS 流出现缺口（受控触发实测 www.bbc.com 抢到首字节后仍断连）。
            # 记录在 read 之后同步完成，取消只可能停在 await 上，不存在丢段窗口。
            if cap is not None and cap.get("on"):
                # 重放缓冲必须有上限：只有 ≤STALL_RETRY_CAP 的字节才可能被重放。
                # 超限即永久放弃重放资格（overflow），语义比"截断后重放半个握手"正确。
                if len(cap["buf"]) + len(data) > STALL_RETRY_CAP:
                    cap["on"] = False
                    cap["overflow"] = True
                    cap["buf"] = bytearray()
                else:
                    cap["buf"] += data
            ws_writer.write(ws.encode_frame(c.seal(data) if c is not None else data,
                                           ws.OP_BIN, mask=True))
            await ws_writer.drain()
    except (ConnectionResetError, BrokenPipeError, OSError):
        # 浏览器取消请求、或隧道已被关闭，属正常终止
        return


async def ws_to_tcp(ws_reader: asyncio.StreamReader, tcp_writer: asyncio.StreamWriter,
                    first_timeout: float = 0.0, label: str = "",
                    cap: dict | None = None,
                    on_first_byte=None,
                    ws_writer: asyncio.StreamWriter | None = None,
                    cipher=_AUTO_CIPHER) -> str:
    """落点 -> 本地。Windows 下向已断开的 socket 写入会抛 OSError(121)，同样按正常终止处理。

    first_timeout > 0 时启用「首字节看门狗」：连接建立后若迟迟收不到任何数据帧，
    主动断开而不是静默挂住。Cloudflare 边缘偶发「WS 握手成功但不返回任何字节」，
    浏览器会一直等到自己超时（实测 25–32 秒）才失败，用户体感就是"网页卡死"。

    v1.13.3 三处修正（对应第三方审核 S09 / 问题 8）：
      1) 看门狗改用**绝对截止时间**，不再每读一帧重置。否则对端持续发 Ping
         就能无限续期，永远等不到 stall。
      2) 空业务帧不再解除看门狗、也不触发学习回调（原实现 got_data=True
         与 payload 是否为空无关）。
      3) 收到 Ping 回 Pong（RFC 6455），需要调用方把 ws_writer 传进来。

    on_first_byte：首个有效回程字节到达时回调一次，用于"确认这条链路真的能用"。

    cipher：同 tcp_to_ws——默认用全局 CIPHER，显式 None 表示裸字节（/direct）。

    返回值：'stall' = 看门狗超时（有救，可换边重试）；'eof' = 正常收尾。
    """
    c = _pick_cipher(cipher)
    got_data = False
    first_byte_seen = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + first_timeout if first_timeout > 0 else None
    try:
        while True:
            try:
                if deadline is not None and not got_data:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        print(f"[tunnel] 首字节 {first_timeout:g}s 未到达（{label or 'unknown'}）", flush=True)
                        return "stall"
                    opcode, payload = await asyncio.wait_for(
                        ws.read_frame(ws_reader, expect_masked=False), timeout=remaining)
                else:
                    opcode, payload = await ws.read_frame(ws_reader, expect_masked=False)
            except asyncio.TimeoutError:
                print(f"[tunnel] 首字节 {first_timeout:g}s 未到达（{label or 'unknown'}）", flush=True)
                return "stall"
            if opcode == ws.OP_CLOSE:
                # v1.19.9（C）：落点主动告知"目标静默"（6s 无首字节）时，
                # 按可重试的 stall 处理 —— 换边缘重放握手字节，而不是当正常 EOF
                # 把浏览器连接直接断掉。
                if payload and b"target_silent" in payload:
                    print(f"[tunnel] {label or 'unknown'} 落点报告目标静默"
                          f"（target_silent），按可重试处理", flush=True)
                    return "stall"
                # v1.0.2（修复）：把"Worker 回报目标侧已关闭"（target closed /
                # down-eof）与普通 EOF 区分开 —— 调用方要据此判定 /direct 这条
                # 腿对该目标不可用（记学习表），而不是当成正常收尾直接断开。
                if payload and (b"target closed" in payload or b"down-eof" in payload):
                    return "closed"
                break
            if opcode == ws.OP_PING:
                if ws_writer is not None:
                    try:
                        ws_writer.write(ws.encode_frame(payload, ws.OP_PONG, mask=True))
                        await ws_writer.drain()
                    except (ConnectionResetError, BrokenPipeError, OSError):
                        return "eof"
                continue
            if opcode == ws.OP_PONG:
                continue
            if opcode in (ws.OP_TEXT, ws.OP_BIN):
                if not payload:
                    continue                 # 空帧：不解除看门狗、不触发学习
                payload = c.unseal(payload) if c is not None else payload
                if not payload:
                    continue                 # 解密后为空业务帧，同上
                got_data = True
                if cap is not None:
                    cap["on"] = False        # 已收到回程数据，重放不再安全也无意义
                if not first_byte_seen:
                    first_byte_seen = True
                    if on_first_byte is not None:
                        try:
                            on_first_byte()
                        except Exception:
                            # 回调只做学习记录，任何失败都不该影响数据转发
                            pass
            if payload:
                tcp_writer.write(payload)
                await tcp_writer.drain()
    except (ConnectionResetError, BrokenPipeError, OSError, asyncio.IncompleteReadError):
        return "eof"
    return "eof"


async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter,
                stats: list | None = None, err: list | None = None) -> None:
    """裸 TCP 单向管道（直连模式用），对端断开即静默结束

    stats 为 [累计字节数, 结束原因] 的列表，供调用方判断"直连到底有没有回数据"：
    国内网络下部分境外站能完成 TCP 建连，但 TLS 握手被 RST，直连看起来"成功"、
    实际零回程字节。err 收集网络异常类型，用于区分"上游失败"与"客户端取消"。
    """
    try:
        while True:
            data = await r.read(CHUNK)
            if not data:
                break
            w.write(data)
            await w.drain()
            if stats is not None:
                stats[0] += len(data)
    except (ConnectionResetError, BrokenPipeError, OSError) as exc:
        if err is not None:
            err.append(type(exc).__name__)
        return


def _record_conn(route: str, t_connect: float, t_first_byte: float,
                 ok: bool = True) -> None:
    """记一条质量样本（P0-3）。每满 100 次由 net_metrics 返回一行摘要。"""
    try:
        line = _METRICS.record(route, t_connect, t_first_byte, ok)
        if line:
            print(line, flush=True)
    except Exception:
        pass                        # 统计失败绝不能影响数据通路


def _log_direct(host: str, port: int, why: str = "国内/内网") -> None:
    """直连日志去重：浏览器会并发拉起大量国内请求，逐条打印会刷屏"""
    # v1.19.0（P0-3）：直连也计数，但 t_connect 记 0 —— 直连没有独立的
    # "建连阶段"，若记成实际耗时会与隧道的口径混在一起（net_metrics 会把
    # 0 视为"不适用"，只计 n 与失败数）。
    _record_conn("direct", 0.0, 0.0, True)
    # v9：实时信息要看到"最近谁在直连"。`_DIRECT_SEEN` 是**日志**去重——
    # 同一 host:port 一个进程内只打一次，防刷屏；但总览靠"最近一次出现"
    # 排序，只打一次意味着用户打开微信/QQ 这类全直连的软件后，列表永远
    # 不动（记录早就被后来的隧道行挤出读取窗口）。所以 status 单独按
    # 15 秒节流反复发，日志行数可控（几十个直连域 ≈ 每秒两三条）。
    _emit_status(host, "direct", True, 0.0, why, min_gap=15.0)
    key = f"{host}:{port}"
    if key in _DIRECT_SEEN:
        return
    if len(_DIRECT_SEEN) > 200:
        _DIRECT_SEEN.clear()
    _DIRECT_SEEN.add(key)
    print(f"[tunnel] 直连 {key}（{why}，未经过隧道）", flush=True)


_CF_SELF_SEEN: set = set()


def _log_cf_self(host: str) -> None:
    """CF 自指回环的日志去重：一个页面会对同一站并发几十条连接。"""
    if host in _CF_SELF_SEEN:
        return
    if len(_CF_SELF_SEEN) > 200:
        _CF_SELF_SEEN.clear()
    _CF_SELF_SEEN.add(host)
    print(f"[route] {host} 是 Cloudflare 自有地址，Worker 出站连不了，改走落点",
          flush=True)


async def _probe_cn(host: str, port: int) -> bool:
    """真正做一次归属判定（不含缓存、不含并发合并）。永不抛异常。"""
    is_cn = False
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=_DNS_TIMEOUT)
        # 任一 A 记录落在中国网段即视为国内目标（多线 CDN 常见多地混合，命中即说明有本地节点）
        is_cn = any(cn_ips.is_cn_ip(info[4][0]) for info in infos)
    except Exception:
        is_cn = False
    return is_cn


async def _resolves_to_cn(host: str, port: int) -> bool:
    """目标是否解析到国内网段。

    只做「解析 + 判定」，不建连；结果按 host 缓存 10 分钟，
    因为一个页面会向同一域名拉几十个资源，逐次解析既慢又无意义。
    解析超时/失败一律按未命中处理——宁可走隧道变慢，也不能把能通的站判死。

    v1.15.0：并发合并（singleflight）。原实现只挡「已缓存」不挡「正在解析」，
    浏览器打开一个页面会对同一新域名并发几十个请求，全部落到各自的
    getaddrinfo 上。企业 DNS 对被封域名丢包时，这些解析会一起排队到超时，
    表现为首访整体卡住——这是"首访卡死"除看门狗之外的另一个成因。
    现在同一 host 同时只有一个探测在跑，其余等待它的结果。
    """
    now = time.monotonic()
    hit = _GEO_CACHE.get(host)
    if hit and now - hit[1] < _GEO_TTL:
        return hit[0]

    task = _GEO_INFLIGHT.get(host)
    if task is None:
        task = asyncio.create_task(_probe_cn_and_cache(host, port))
        _GEO_INFLIGHT[host] = task
        # 用完即摘：并发窗口只在探测进行中存在，之后由 _GEO_CACHE 承担
        task.add_done_callback(lambda _t, h=host: _GEO_INFLIGHT.pop(h, None))
    # shield：某个等待者被取消（浏览器关标签页）不应连带取消共享探测，
    # 否则其余等待者会一起收到 CancelledError。
    return await asyncio.shield(task)


async def _probe_cn_and_cache(host: str, port: int) -> bool:
    is_cn = await _probe_cn(host, port)
    now = time.monotonic()
    if len(_GEO_CACHE) > _GEO_MAX:
        _GEO_CACHE.clear()
    _GEO_CACHE[host] = (is_cn, now)
    return is_cn


async def direct_if_cn(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    """目标落在中国网段时，尝试直连并返回可用连接；否则返回 None（调用方走隧道）。

    为什么要真连一次，而不是只看 IP 归属：
      DNS 污染环境下，境外站点可能被应答成一个看起来「像国内」的地址。
      只看归属会把这类站判成直连，结果是打不开；连一次就能证伪——
      连不通立刻回退隧道，代价只是多花 1.5 秒。
    """
    if not GEO_CN:
        return None
    if not await _resolves_to_cn(host, port):
        return None
    try:
        return await _open_target(host, port, timeout=_DIRECT_PROBE_TIMEOUT)
    except Exception:
        return None


async def _policy_direct(host: str, port: int):
    """默认直连策略的建连探测：短超时、失败返回 None（调用方转隧道）。

    为什么不能只看 TCP 建连成功：中间设备、或被墙站点的"半通"状态会让
    TCP 三次握手照常完成，但之后的 TLS 一个字节都不回来。只看 TCP 会把它
    判成"可直连"，然后浏览器在 TLS 阶段干等 30 秒——比走隧道慢一个数量级，
    而且这个结论还会被写进学习表，下次继续错。

    所以 443 端口额外用一次真实 TLS 握手做验证，通过了才认为"直连可用"；
    验证用独立连接，不复用给数据面（浏览器要自己握手，不能被顶掉）。
    代价是每个新域名多一次 TLS 往返（本地/国内站 <100ms），换的是不再误判。
    """
    # v1.18：同一主域并发只探一次。首屏对同一域名会开 30 条连接，
    # 原实现每条都做一次 TLS + 一次 TCP（60 次拨号、60 次 DNS），
    # 既拖慢首屏又把 1.2s 超时放大 30 倍。这里用 per-host 锁 + 结果缓存（2s）。
    key = route_policy.suffix(host)
    hit = _PROBE_SHARE.get(key)
    if hit and time.monotonic() - hit[1] < 2.0:
        if not hit[0]:
            return None
        # 上一次探测通过：仍然为本次请求单独建连（探测连接不能复用给数据面）
        try:
            return await _open_target(host, port, timeout=_POLICY_PROBE_TIMEOUT)
        except Exception:
            return None

    lock = _PROBE_LOCKS.get(key)
    if lock is None:
        # v10：这张表原来是**唯一**没有水位的内存表。锁对象本身很小，但一个
        # 浏览器会话能碰上千个域名，跑一天就是几千个永不回收的 Lock。
        # 整表清空的代价仅在极端情况出现：在途探测会短暂失去"单飞"，
        # 最多多探一次（结果仍写回 2 秒缓存），远小于无限增长的字典。
        if len(_PROBE_LOCKS) > 512:
            _PROBE_LOCKS.clear()
        lock = asyncio.Lock()
        _PROBE_LOCKS[key] = lock
    async with lock:
        hit = _PROBE_SHARE.get(key)
        if hit and time.monotonic() - hit[1] < 2.0:
            return None if not hit[0] else await _open_plain(host, port)
        ok = await _probe_once(host, port)
        if len(_PROBE_SHARE) > 512:
            _PROBE_SHARE.clear()
        _PROBE_SHARE[key] = (ok, time.monotonic())
        return None if not ok else await _open_plain(host, port)


async def _open_plain(host: str, port: int):
    try:
        return await _open_target(host, port, timeout=_POLICY_PROBE_TIMEOUT)
    except Exception:
        return None


async def _probe_once(host: str, port: int) -> bool:
    """做一次完整的可用性验证（443 走真实 TLS），只回答是/否。"""
    if port == 443:
        try:
            ctx = ssl.create_default_context()
            _r, _w = await _open_target(host, port, timeout=_POLICY_PROBE_TIMEOUT,
                                        ssl_ctx=ctx, server_hostname=host)
            _safe_close(_w)
        except Exception:
            return False
    try:
        _r, _w = await _open_target(host, port, timeout=_POLICY_PROBE_TIMEOUT)
        _safe_close(_w)
        return True
    except Exception:
        return False


async def _direct_fallback(host: str, port: int):
    """隧道明确拒绝转发后，尝试由本机直连该目标；成功返回连接，失败返回 None。

    只在「隧道已被拒」时调用：此时隧道对这目标已无用，直连是唯一剩余路径，
    试一次不引入新风险。而且 TLS 证书校验仍由浏览器完成——
    即使 DNS 污染把连接指到错误地址，浏览器也会因证书不匹配而拒绝，
    不会静默返回错误内容。
    """
    try:
        return await _open_target(host, port, timeout=_DIRECT_FALLBACK_TIMEOUT)
    except Exception:
        return None


async def _worker_http(path: str, payload: bytes) -> bytes:
    """向落点发一次普通 HTTPS 请求（不经 WS 隧道），返回响应体。

    复用 open_tunnel 的拨号方式：直连优选 IP + 用真实域名作 SNI 和 Host，
    这样既绕开被污染的 DNS，也走的是那条已验证可达的路径。
    只服务于 /resolve 这类小请求，读完即关，不复用连接。
    """
    u = urlsplit(UPSTREAM)
    secure = u.scheme == "wss"
    hostname = u.hostname or ""
    port = u.port or (443 if secure else 80)
    ctx = ssl.create_default_context() if secure else None
    target = ACTIVE_IP or hostname
    reader, writer = await asyncio.open_connection(
        target, port, ssl=ctx, server_hostname=hostname if secure else None)
    try:
        host_header = hostname if ACTIVE_IP else f"{hostname}:{port}"
        head = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode()
        writer.write(head + payload)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=_REAL_IP_TIMEOUT)
    finally:
        _safe_close(writer)

    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        return b""
    head_b, body = raw[:sep].lower(), raw[sep + 4:]
    if b"chunked" in head_b:            # Worker 通常回 Content-Length，仍做兼容
        out, i = bytearray(), 0
        while i < len(body):
            j = body.find(b"\r\n", i)
            if j < 0:
                break
            try:
                size = int(body[i:j].split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                break
            out += body[j + 2:j + 2 + size]
            i = j + 2 + size + 2
        return bytes(out)
    return body


async def _resolve_real_ips(host: str) -> list[str]:
    """取回落点侧解析的真实 A 记录；失败返回空列表（调用方据此回退旧逻辑）。

    只在「隧道已无法转发该目标」时才会走到这里，因此额外一次往返可以接受。
    """
    global _RESOLVE_ABSENT
    if CIPHER is None:
        # /resolve 靠能解开密文来鉴权，明文模式下没有这层凭据，直接不启用
        return []
    if _RESOLVE_ABSENT:
        # 该落点没有 /resolve（自建 tunnel_server / 第三方 VPS 常见）：
        # 那里 DNS 本来就是干净的，本地系统解析即可，不必每域名白等三次
        return []
    now = time.time()
    hit = _REAL_IP_CACHE.get(host)
    if hit and hit[1] > now:
        return hit[0]

    ips: list[str] = []
    # 试三次。为什么要重试：/resolve 走的是当前边缘 IP，而它刚被隧道拒绝时，
    # 换边流程往往正在跑（ACTIVE_IP 仍指向已失效的旧边缘，要等 pick_ip 落地）。
    # 每次重试都会重新读取 ACTIVE_IP，中间留 1s 让切换完成，而不是死等同一个 IP。
    for attempt in range(3):
        try:
            payload = seal(json.dumps({"h": host}).encode())
            raw = await _worker_http("/resolve", payload)
            try:
                data = json.loads(unseal(raw).decode() or "{}")
            except Exception:
                # 落点回了 200、内容却不是我们的加密协议 —— 这是「没有 /resolve
                # 端点」的确定性信号（自建 tunnel_server 会回 {"ok":true}），
                # 与边缘抖动（会抛 TimeoutError）不同，因此永久停用而非重试。
                _RESOLVE_ABSENT = True
                print("[tunnel] 落点不支持 /resolve，改用本地 DNS（该落点无污染，无需远端解析）", flush=True)
                return []
            ips = [str(x) for x in data.get("ips", []) if x]
        except Exception as exc:
            if attempt == 2:
                print(f"[tunnel] 取回 {host} 的真实 IP 失败 -> {type(exc).__name__}: {exc}", flush=True)
        if ips:
            break
        if attempt < 2:
            await asyncio.sleep(1.0)

    if len(_REAL_IP_CACHE) >= _REAL_IP_MAX:
        _REAL_IP_CACHE.clear()          # 简单兜底，不做 LRU
    _REAL_IP_CACHE[host] = (ips, now + (_REAL_IP_TTL if ips else _REAL_IP_TTL_EMPTY))
    return ips


async def _direct_fallback_real(host: str, port: int):
    """用落点侧解析出的真实 IP 直连目标，返回连接或 None。

    与 _direct_fallback 的差别在于地址来源：后者用系统 DNS，在污染环境下
    会连到假地址；前者用的是落点侧的解析结果，不受本机 DNS 影响。
    TLS 仍由浏览器端到端完成，IP 若有误，浏览器会因证书不匹配而拒绝，
    不会静默读到错误内容。
    """
    for ip in await _resolve_real_ips(host):
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=_DIRECT_FALLBACK_TIMEOUT)
        except Exception:
            continue
    return None


def _remember_prefer_direct(host: str) -> None:
    """记住「隧道不通但直连可用」的 host，避免后续每次请求都白试一遍隧道"""
    if len(_PREFER_DIRECT) >= _PREFER_DIRECT_MAX:
        _PREFER_DIRECT.clear()
    _PREFER_DIRECT.add(host)


# ---------------- 二级出口：本地 SOCKS5 / HTTP 代理 ----------------

def _parse_one_exit(raw: str) -> dict | None:
    """解析单个出口地址，返回 {raw, kind, addr, auth}；不合法返回 None。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "socks5://" + raw
    u = urlsplit(raw)
    scheme = u.scheme.lower()
    if scheme not in ("socks5", "socks5h", "http", "https"):
        print(f"[tunnel] 二级出口协议不支持：{scheme}（可用 socks5 / http）", flush=True)
        return None
    if not u.hostname or not u.port:
        print(f"[tunnel] 二级出口地址不完整：{raw}（需要 host:port）", flush=True)
        return None
    return {
        "raw": raw,
        "kind": "socks5" if scheme.startswith("socks5") else "http",
        "addr": (u.hostname, int(u.port)),
        "auth": (u.username, u.password) if u.username else None,
    }


def parse_exit(raw: str) -> bool:
    """解析二级出口地址，支持逗号/分号/空白分隔的多个出口。

    支持 socks5://user:pass@host:port 与 http://host:port，省略协议按 SOCKS5。
    多出口存在的意义：免费落点存活期短，配一组比配一个更可持续，
    失效时自动换下一个，不必人工改配置。
    """
    global EXIT_URL, _EXITS, _EXIT_KIND, _EXIT_ADDR, _EXIT_AUTH
    items = [x for x in re.split(r"[,;\s]+", (raw or "").strip()) if x]
    entries = [e for e in (_parse_one_exit(x) for x in items) if e]
    if not entries:
        return False
    _EXITS = entries
    # 兼容只认单个出口的旧代码路径：把第一个同步到旧变量上
    first = entries[0]
    _EXIT_KIND, _EXIT_ADDR, _EXIT_AUTH = first["kind"], first["addr"], first["auth"]
    EXIT_URL = first["raw"] if len(entries) == 1 else f"{first['raw']} 等 {len(entries)} 个出口"
    return True


def set_exit_hosts(raw: str) -> None:
    """限定哪些目标走二级出口。空 = 全部境外目标（国内仍走直连）。

    限定范围的实际用途：免费 VPN 有月流量上限，把额度只花在
    chatgpt / claude 这类必须要境外 IP 的站点上。
    """
    global _EXIT_HOSTS
    items = tuple(x.strip().lower() for x in (raw or "").split(",") if x.strip())
    _EXIT_HOSTS = items


def read_exit_file(path: str) -> str:
    """读取出口清单并忽略空行/注释；IO 错误交由调用方处理。"""
    with open(path, encoding="utf-8-sig") as fh:
        picks = [ln.strip() for ln in fh
                 if ln.strip() and not ln.strip().startswith("#")]
    return ",".join(picks)


def reload_exits(path: str) -> bool:
    """热加载出口文件；无效/空清单保留最后一份可用配置。

    返回 True 表示文件仍有效（内容未变化也算），False 表示本次未采用。
    函数内没有 await，替换 _EXITS 对正在运行的建连任务是原子的。
    """
    global _EXIT_FILE_RAW, _EXIT_OK
    try:
        raw = read_exit_file(path)
    except OSError as exc:
        _warn_exit(f"出口清单读取失败，沿用旧配置：{type(exc).__name__}: {exc}")
        return False
    if raw == _EXIT_FILE_RAW:
        return True
    if not raw or not parse_exit(raw):
        _warn_exit("出口清单为空或无有效地址，沿用旧配置")
        return False

    previous = _EXIT_FILE_RAW
    _EXIT_FILE_RAW = raw
    if _EXIT_OK not in {e["raw"] for e in _EXITS}:
        _EXIT_OK = ""
    _EXIT_WARNED.clear()
    _EXIT_LOGGED.clear()
    print(f"[tunnel] 出口池{'热重载' if previous else '加载'}：{len(_EXITS)} 个可用配置"
          f"（{os.path.basename(path)}）", flush=True)
    return True


async def _exit_reload_loop(path: str, interval: float) -> None:
    """轮询文件签名；Windows/macOS/Linux 行为一致，无需依赖 SIGHUP。"""
    try:
        stat = os.stat(path)
        last = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        last = None
    while True:
        await asyncio.sleep(interval)
        try:
            stat = os.stat(path)
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        if signature == last:
            continue
        last = signature
        reload_exits(path)


def _read_ip_file(path: str) -> list[str]:
    """读取候选 IP 文件：一行一个，忽略空行与 # 注释，去重保序。"""
    out: list[str] = []
    seen: set[str] = set()
    with open(path, encoding="utf-8") as f:
        for raw in f:
            ip = raw.strip()
            if not ip or ip.startswith("#") or ip in seen:
                continue
            seen.add(ip)
            out.append(ip)
    return out


async def _edges_reload_loop(path: str, interval: float) -> None:
    """edges.txt 热重载：巡检更新清单后无需重启客户端。

    只替换候选列表，**不动已建立的连接**——正在传输的会话仍绑在旧边缘上，
    等它自然结束或由看门狗换边，避免热重载瞬间打断用户。
    空清单一律忽略：清空候选等于把「换边」能力摘掉，坏边缘时彻底无路可走。
    """
    global CANDIDATES, AUTO_MODE
    try:
        st = os.stat(path)
        last = (st.st_mtime_ns, st.st_size)
    except OSError:
        last = None
    while True:
        await asyncio.sleep(interval)
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            # 巡检脚本可能是「先删后写」，文件短暂消失时保留现有清单
            continue
        if sig == last:
            continue
        last = sig
        try:
            fresh = _read_ip_file(path)
        except Exception as exc:
            print(f"[tunnel] 边缘清单重载失败，保留原清单 -> {type(exc).__name__}: {exc}",
                  flush=True)
            continue
        if not fresh:
            print("[tunnel] 边缘清单为空，已忽略（保留原清单）", flush=True)
            continue
        # 当前在用边缘置顶：否则 pick_ip 可能先挑到未经本次巡检验证的新地址
        if ACTIVE_IP and ACTIVE_IP in fresh:
            fresh = [ACTIVE_IP] + [ip for ip in fresh if ip != ACTIVE_IP]
        # 与 --ip-file 启动语义保持一致：文件只负责置顶，内置池始终兜底，
        # 避免巡检写回后候选池被压缩成文件里的少数几条。
        CANDIDATES = fresh + [ip for ip in DEFAULT_IPS if ip not in fresh]
        AUTO_MODE = len(CANDIDATES) > 1
        print(f"[tunnel] 边缘清单已热重载：{len(fresh)} 条，首选 {fresh[0]}", flush=True)


async def _route_tables_reload_loop(interval: float = 3.0) -> None:
    """「路由表」目录下的白名单.txt / 学习表.txt 热重载。

    用户手动编辑后 3 秒生效，无需重启。只替换内存表，不动已建立的连接。
    白名单重建 StaticPolicy（解析失败时保留旧的，不让一条写错清空整个表）；
    学习表走 POLICY.reload()（同样保留旧表直到解析成功）。
    两个文件各自独立检测，互不影响。
    """
    global POLICY
    if POLICY is None:
        return
    root = os.path.join(HERE, "..", "..", "路由表")
    white = os.path.join(root, "白名单.txt")
    learn = POLICY.path if POLICY._is_txt else os.path.join(root, "学习表.txt")
    last = {}
    for p in (white, learn):
        try:
            st = os.stat(p)
            last[p] = (st.st_mtime_ns, st.st_size)
        except OSError:
            last[p] = None
    while True:
        await asyncio.sleep(interval)
        if POLICY is None:
            return
        # ---- 白名单 ----
        try:
            st = os.stat(white)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig != last.get(white):
            last[white] = sig
            if sig is not None:
                try:
                    fresh = static_policy.load(txt_path=white)
                    if fresh.rules:
                        POLICY.static = fresh
                        print(f"[route] 白名单已热重载：{fresh.total()} 条 "
                              f"（{os.path.basename(fresh.source)}）", flush=True)
                    else:
                        print("[route] 白名单为空，已忽略（保留原表）", flush=True)
                except Exception as exc:
                    print(f"[route] 白名单热重载失败，保留原表："
                          f"{type(exc).__name__}: {exc}", flush=True)
        # ---- 学习表 ----
        try:
            st = os.stat(learn)
            sig2 = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig2 = None
        if sig2 != last.get(learn):
            last[learn] = sig2
            if sig2 is not None:
                # v1.0.2（修复）：内存里有未落盘的学习结论（flush 带 2s 防抖）时，
                # 先强制落盘再考虑重载。旧实现对自身写入的文件直接 reload，
                # 会把防抖窗口内刚学到的条目从内存清掉——表现为"学习结论时有时无"，
                # 下一次请求又重撞同一条失败路线。
                if getattr(POLICY, "_dirty", False):
                    try:
                        POLICY.flush(force=True)
                    except Exception:
                        pass
                    sig2 = None
            if sig2 is not None:
                # 用户可能刚编辑完；程序自己的 flush 也会改 mtime。
                # 用内容签名区分：只有真正的内容变化才重载，避免自己写的回环。
                try:
                    data = open(learn, "rb").read().decode("utf-8", "replace")
                    sig_content = hash(data)
                except Exception:
                    sig_content = None
                if getattr(POLICY, "_last_content_sig", None) != sig_content:
                    POLICY._last_content_sig = sig_content
                    try:
                        POLICY.reload()
                        print("[route] 学习表已热重载："
                              f"落点 {len(POLICY.landing)} / "
                              f"隧道 {len(POLICY.tunnel) - len(route_policy.MUST_TUNNEL_SEED)}",
                              flush=True)
                    except Exception as exc:
                        print(f"[route] 学习表热重载失败，保留原表："
                              f"{type(exc).__name__}: {exc}", flush=True)
        # 程序 flush 后同步内容签名，避免把自身写入当成用户编辑
        try:
            POLICY._last_content_sig = hash(open(learn, "rb").read())
        except Exception:
            pass


def _exit_applies(host: str) -> bool:
    if _EXIT_ADDR is None:
        return False
    if not _EXIT_HOSTS:
        return True
    h = host.lower()
    bare = h[4:] if h.startswith("www.") else (h[2:] if h.startswith("m.") else h)
    label = bare.split(".")[0]
    for x in _EXIT_HOSTS:
        if x in h:
            return True
        # 同主域跨后缀也算命中：claude.ai → claude.com、zoom.us → zoom.com、
        # notion.so → notion.com 这类重定向在实测里全都出现过，
        # 只按子串匹配会让第二跳掉回隧道，等于白配。
        # 限制条件：配置项本身必须是 a.b 两段，且首段不是 www/m/api 这类通用前缀，
        # 否则 "www.example.com" 会把所有 www.* 站都吸进出口。
        parts = x.split(".")
        if len(parts) == 2 and parts[0] not in ("www", "m", "api") and parts[0] == label:
            return True
    return False


def _warn_exit(msg: str) -> None:
    """出口类错误按内容去重，避免每个请求刷一行"""
    if msg in _EXIT_WARNED:
        return
    if len(_EXIT_WARNED) > 100:
        _EXIT_WARNED.clear()
    _EXIT_WARNED.add(msg)
    print(f"[tunnel] {msg}", flush=True)


def _log_exit(host: str, port: int, why: str = "二级出口") -> None:
    key = f"{host}:{port}:{why}"
    if key in _EXIT_LOGGED:
        return
    if len(_EXIT_LOGGED) > 200:
        _EXIT_LOGGED.clear()
    _EXIT_LOGGED.add(key)
    addr = f"{_EXIT_ADDR[0]}:{_EXIT_ADDR[1]}" if _EXIT_ADDR else "?"
    print(f"[tunnel] 经二级出口 {host}:{port}（{_EXIT_KIND} {addr}）· {why}", flush=True)


async def _socks5_negotiate(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                            host: str, port: int,
                            auth: tuple[str, str] | None) -> bool:
    """完成 SOCKS5 握手（含可选用户名密码认证），目标寻址优先用域名。

    为什么用域名而不是先解析：本机 DNS 在污染环境下会给假地址，
    SOCKS5 的 atyp=3 让出口侧解析，正好绕开这一层。
    """
    methods = b"\x00\x02" if auth else b"\x00"     # 0x00 无认证 / 0x02 用户名密码
    writer.write(b"\x05" + bytes([len(methods)]) + methods)
    await writer.drain()

    head = await reader.readexactly(2)
    if head[0] != 0x05:
        return False
    if head[1] == 0x02:
        if not auth:
            return False
        usr = auth[0].encode()
        pwd = (auth[1] or "").encode()
        writer.write(b"\x01" + bytes([len(usr)]) + usr + bytes([len(pwd)]) + pwd)
        await writer.drain()
        rep = await reader.readexactly(2)
        if rep[1] != 0x00:
            return False
    elif head[1] != 0x00:
        return False

    try:
        ip = ipaddress.ip_address(host)
        addr = (b"\x01" + ip.packed) if ip.version == 4 else (b"\x04" + ip.packed)
    except ValueError:
        hb = host.encode("idna")
        if len(hb) > 255:
            return False
        addr = b"\x03" + bytes([len(hb)]) + hb

    writer.write(b"\x05\x01\x00" + addr + int(port).to_bytes(2, "big"))
    await writer.drain()

    rep = await reader.readexactly(4)
    if rep[0] != 0x05 or rep[1] != 0x00:           # 0x00 成功，其余为拒绝/不可达
        return False
    atyp = rep[3]                                   # 吃掉 BND.ADDR / BND.PORT
    if atyp == 0x01:
        await reader.readexactly(4 + 2)
    elif atyp == 0x04:
        await reader.readexactly(16 + 2)
    elif atyp == 0x03:
        n = (await reader.readexactly(1))[0]
        await reader.readexactly(n + 2)
    return True


async def _http_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                        host: str, port: int,
                        auth: tuple[str, str] | None) -> bool:
    """向 HTTP 代理发 CONNECT（部分免费 VPN / Clash 类工具提供的是这种端口）"""
    import base64
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1] or ''}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {token}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    return b" 200" in head.split(b"\r\n")[0]


async def open_via_exit(host: str, port: int):
    """经二级出口连目标，返回 (reader, writer)；全部不可用时返回 None（调用方退回隧道）。

    多出口按序尝试，总耗时受 _EXIT_BUDGET 约束：第一个成功的直接返回，
    并把成功者提到队首（免费节点延迟波动大，刚成功的下次更可能还活着）。
    """
    global _EXIT_OK
    if not _EXITS:
        return None

    # 上次成功的排前面，其余保持配置顺序
    order = sorted(_EXITS, key=lambda e: 0 if e["raw"] == _EXIT_OK else 1)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _EXIT_BUDGET
    last_err = ""

    for idx, e in enumerate(order, 1):
        remain = deadline - loop.time()
        if remain <= 0.5:
            break                                   # 预算耗尽：不再试，交给调用方退回隧道
        budget = min(_EXIT_TIMEOUT, remain)
        addr, auth, kind = e["addr"], e["auth"], e["kind"]
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(*addr), timeout=budget)
        except Exception as exc:
            last_err = f"{addr[0]}:{addr[1]} {type(exc).__name__}"
            continue
        try:
            if kind == "socks5":
                ok = await asyncio.wait_for(_socks5_negotiate(r, w, host, port, auth), timeout=budget)
            else:
                ok = await asyncio.wait_for(_http_connect(r, w, host, port, auth), timeout=budget)
            if not ok:
                last_err = f"{addr[0]}:{addr[1]} 拒绝转发"
                _safe_close(w)
                continue
            _EXIT_OK = e["raw"]                     # 记住可用出口，下次优先
            if len(order) > 1:
                print(f"[tunnel] 出口 #{idx}/{len(order)} 可用（{addr[0]}:{addr[1]}）", flush=True)
            return r, w
        except Exception as exc:
            last_err = f"{addr[0]}:{addr[1]} {type(exc).__name__}"
            _safe_close(w)
            continue

    if last_err:
        _warn_exit(f"二级出口全部不可用（{len(order)} 个，末次 {last_err}）")
    return None


async def relay_direct(tcp_reader: asyncio.StreamReader, tcp_writer: asyncio.StreamWriter,
                       host: str, port: int, prelude: bytes | None,
                       conn: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None,
                       stats: list | None = None) -> int:
    """不经隧道，由本机直接连目标（策略代理的第二层兜底）。

    PAC 已经让浏览器自己分流了，这里防的是「不走 PAC 的程序」：
    只要目标命中国内/内网规则，就地直连，既快也不烧落点配额。

    conn 非空表示调用方已建立并验证过连接（IP 归属探测的产物），
    直接复用可省掉一次握手——否则探测成功后再连一次，等于白跑。
    """
    if stats is None:
        stats = [0]
    if len(stats) < 2:
        stats.append("unknown")
    if conn is not None:
        up_reader, up_writer = conn
    else:
        try:
            # v1.19.0：这里原本没有超时，也没有双栈赛跑。IPv6 黑洞的域名
            # （实测 speed.cloudflare.com）会在这里卡到 curl 自己放弃，
            # 表现为"直连 200、走代理 000"。改用统一的双栈建连。
            up_reader, up_writer = await _open_target(host, port)
        except Exception as exc:
            body = f"直连失败：{type(exc).__name__}: {exc}".encode("utf-8", "replace")
            try:
                tcp_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n" + body)
                await tcp_writer.drain()
            except Exception:
                pass
            stats[1] = "connect_failed"
            return 0

    try:
        if prelude is None:
            tcp_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await tcp_writer.drain()
        else:
            up_writer.write(prelude)      # 明文 HTTP 的首段请求头
            # v1.13.5：必须 drain 到**上游**。原实现只 drain 了客户端方向，
            # 首个请求头没有任何背压保护：上游发送缓冲被写满时会静默积压，
            # 而这里又恰好是"请求能不能发出去"的唯一证据。
            await up_writer.drain()

        errs: list[str] = []
        a = asyncio.create_task(_pipe(tcp_reader, up_writer, err=errs))
        b = asyncio.create_task(_pipe(up_reader, tcp_writer, stats, err=errs))
        done, pending = await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
        # v1.13.3：零回程字节不等于"直连失败"。浏览器主动关标签/取消请求时
        # a 会先结束，若据此记成「需走隧道」就会污染学习表（审核意见 S08）。
        if errs:
            stats[1] = "upstream_error"
        elif a in done and b not in done:
            stats[1] = "client_eof"
        elif b in done:
            stats[1] = "upstream_eof"
        else:
            stats[1] = "unknown"
        for t in pending:
            t.cancel()
        for t in list(done) + list(pending):
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
    finally:
        _safe_close(up_writer)
    return stats[0]


def _safe_close(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    try:
        writer.close()
    except Exception:
        pass


_DOWN_WARNED: set[str] = set()


def _warn_down_once(msg: str) -> None:
    """下行方向异常只报一次。

    一条坏连接会被浏览器并发放大成几十条同样的日志，重复输出会把有用信息淹掉；
    但完全不报的代价更大：令牌不匹配时用户只看到"网页打不开"，日志全空白。
    """
    key = msg[:120]
    if key in _DOWN_WARNED:
        return
    if len(_DOWN_WARNED) > 50:
        _DOWN_WARNED.clear()
    _DOWN_WARNED.add(key)
    hint = ""
    if "认证失败" in msg or "InvalidTag" in msg or "invalid tag" in msg.lower():
        hint = "（令牌与落点不一致，或链路被中间设备改写）"
    print(f"[tunnel] 下行中断 -> {msg}{hint}", flush=True)


def _http_error(code: int, msg: str) -> bytes:
    body = msg.encode("utf-8")
    return (f"HTTP/1.1 {code} Error\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body


def build_origin_request(method: str, target: str, header_lines: list[str]):
    """把绝对 URI 形式的明文 HTTP 请求改写为 origin-form。

    返回 (host, port, prelude, reject)。reject 非空表示应直接回该响应、不再转发。

    v1.13.4（SEC-07）：Transfer-Encoding 必须与正文保持一致的处置。原实现把它
    一律当 hop-by-hop 剥掉，但正文是整段原样透传的 —— 分块帧被剥了头，
    目标站会把 "1a\\r\\n<data>\\r\\n0\\r\\n\\r\\n" 当成裸正文，等于请求体损坏。
    正确做法：只支持 chunked（原样透传，头必须保留），其它编码明确拒绝。
    """
    u = urlsplit(target)
    host = u.hostname or ""
    port = u.port or 80
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")

    te_values: list[str] = []
    cl_values: list[str] = []
    for line in header_lines:
        if not line:
            break
        n, _, v = line.partition(":")
        n = n.strip().lower()
        if n == "transfer-encoding":
            te_values.append(v.strip().lower())
        elif n == "content-length":
            cl_values.append(v.strip())

    keep = [f"{method} {path} HTTP/1.1"]
    # v1.13.5（SEC-11）：Host 必须与实际连接的目标一致，且只允许一条。
    # 原实现把客户端自报的 Host 原样转发：请求行指向 A、Host 写 B 时，
    # 代理连 A 却让 A 以 B 的身份应答（虚拟主机混淆），更关键的是路由决策
    # 用的是 A —— 判成"直连"之后，B 的请求就从本机真实 IP 发了出去，
    # 与"境外流量不出本机 IP"的严格出口前提直接冲突。
    # RFC 7230 §5.4 要求代理以请求行（绝对 URI）的 authority 为准。
    _names = []
    for line in header_lines:
        if not line:
            break
        _names.append(line.split(":", 1)[0].strip().lower())
    if _names.count("host") > 1:
        return host, port, b"", _http_error(400, "重复的 Host 头")
    _auth_host = f"[{host}]" if ":" in host else host
    if port != 80:
        _auth_host = f"{_auth_host}:{port}"
    keep.append(f"Host: {_auth_host}")
    # hop-by-hop 头：Connection 里动态声明的字段也要一并删除（v1.13.3）
    hop = {"proxy-connection", "connection", "keep-alive",
           "proxy-authenticate", "proxy-authorization",
           "te", "upgrade"}
    if te_values:
        tokens = [t.strip() for v in te_values for t in v.split(",") if t.strip()]
        if tokens != ["chunked"]:
            return host, port, b"", _http_error(
                501, f"不支持的 Transfer-Encoding: {','.join(tokens) or '(空)'}；仅支持 chunked")
        if cl_values:
            # RFC 7230 §3.3.3：两者同时出现属请求走私风险，直接拒绝
            return host, port, b"", _http_error(
                400, "Transfer-Encoding 与 Content-Length 不得同时出现")
        # chunked：头必须保留，正文按原始分块帧透传
    else:
        hop.update({"transfer-encoding", "trailer"})

    for line in header_lines:
        if not line:
            break
        if line.lower().startswith("connection:"):
            for tok in line.split(":", 1)[1].split(","):
                if tok.strip():
                    hop.add(tok.strip().lower())
    for line in header_lines:
        if not line:
            break
        name = line.split(":", 1)[0].strip().lower()
        if name in hop or name == "host":   # Host 已按请求行重写，原值一律丢弃
            continue
        keep.append(line)
    # v1.15.0（SEC-13）明文 HTTP 必须一请求一连接。
    # 原实现只改写首段请求头，之后 relay_direct 就进入裸透传：浏览器若复用这条
    # 代理连接（目标回了 keep-alive 时它一定会复用），第二个绝对 URI 请求会被
    # 当成 body 发进**第一个目标**的连接里，表现为"访问 A 站跳出了 B 站的内容"。
    # 这里强制 close，目标关闭后 relay 收尾、浏览器侧连接一并关闭，从根上断掉复用。
    # 注意顺序：Connection 属 hop-by-hop，前面已被剔除，此处是唯一注入点。
    keep.append("Connection: close")
    return host, port, ("\r\n".join(keep) + "\r\n\r\n").encode(), b""


def _acl_denied_log(peer, exe: str, pid: int) -> None:
    """非白名单连接按 (pid, exe) 每 60 秒最多记一条，避免被拒程序重试刷屏。"""
    exe_s = str(exe or "")
    key = f"{pid}:{exe_s}"
    now = time.monotonic()
    if now - _ACL_LOGGED.get(key, 0.0) < _ACL_LOG_INTERVAL:
        return
    _ACL_LOGGED[key] = now
    if len(_ACL_LOGGED) > 256:
        _ACL_LOGGED.clear()
    print(f"[proxy] 拒绝非白名单进程 pid={pid or '?'} "
          f"exe={os.path.basename(exe_s) or 'unknown'}（不在 proxy_allow 名单）；"
          f"路径={exe_s or '未知'}；"
          f"如需放行请把该 exe 加入「访问控制 → 进程白名单」", flush=True)


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    global _ACTIVE_REQ
    # v1.0.2：对端信息先取好，进程白名单改到读完请求头、放行 PAC 之后再判
    # （见下方「客户端进程白名单」）。instrument 包装虽会透传属性，但提前取最稳。
    _peer = writer.get_extra_info("peername")
    _sock = writer.get_extra_info("sockname")
    _lport = int(_sock[1]) if _sock and len(_sock) > 1 else _LISTEN_PORT
    # v1.0.3：记住这条连接的对端，供「实时信息」在发 [status] 时反查出站程序。
    try:
        _STATUS_PEER.set((_peer, _lport))
    except Exception:
        pass
    # v1.21：客户端一侧的字节计数（界面实时流量图）。只包最外层这两个对象，
    # 之后所有读写（CONNECT 头、隧道帧、直连管道、mux 双泵）都自然被计到，
    # 不必在每个转发分支里各打一次点。instrument() 自身不会抛异常。
    if ecat_traffic is not None:
        reader, writer = ecat_traffic.instrument(reader, writer)
    ws_reader = ws_writer = None
    # 这条连接的数据面加密方式。默认跟随全局 CIPHER（落点 /tunnel2）；
    # 走 /direct 自连时改成 None —— Worker 只解首帧 hello，之后的帧是裸字节，
    # 再按全局 CIPHER 加密写过去，目标站只会收到一堆密文。
    link_cipher = _AUTO_CIPHER
    # ---- v1.19.0：质量指标（P0-3）与活跃计数（P0-2 空闲判据）----
    # `rec` 保证一条连接只记一次；失败连接在 finally 里补记 ok=False，
    # 否则"慢"和"根本没通"会被混在一起看。
    _t0 = time.monotonic()
    _m = {"route": "", "t_conn": 0.0, "rec": False}
    _ACTIVE_REQ += 1
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
        except asyncio.LimitOverrunError:
            # v1.13.5：请求头超过 StreamReader 上限（64 KiB）时原实现直接静默关连接，
            # 客户端只看到"空响应"，无法判断是代理拒绝还是网络问题。按 RFC 回 431。
            try:
                writer.write(_http_error(431, "请求头过大"))
                await writer.drain()
            except Exception:
                pass
            _safe_close(writer)
            return
        except Exception:
            _safe_close(writer)
            return

        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            _safe_close(writer)
            return
        method, target = parts[0], parts[1]

        # ---- v1.0.1：本地 PAC 端点（系统 AutoConfigURL 指向这里）----
        # 只应答本机来取 edgecat.pac 的请求，按当前 direct_hosts / 模式现算现回。
        # PAC 带 `; DIRECT` 回退，因此客户端不在 / PAC 取不到时代理自动失效为直连。
        if method.upper() in ("GET", "HEAD") and "edgecat.pac" in target:
            _host_hdr = ""
            for _ln in lines[1:]:
                if _ln.lower().startswith("host:"):
                    _host_hdr = _ln.split(":", 1)[1].strip()
                    break
            try:
                import apply_proxy as _ap
                _is_pac = _ap.pac_serving(target, _host_hdr)
            except Exception:
                _is_pac = False
            if _is_pac:
                try:
                    _pac_body = _ap.pac_bytes(_LISTEN_PORT, strict=bool(STRICT_EGRESS))
                except Exception:
                    _pac_body = (b'function FindProxyForURL(url, host)'
                                 b' { return "DIRECT"; }\n')
                _pac_hdr = (b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: application/x-ns-proxy-autoconfig\r\n"
                            b"Cache-Control: no-store\r\n"
                            b"Connection: close\r\n"
                            b"Content-Length: " + str(len(_pac_body)).encode() + b"\r\n\r\n")
                try:
                    writer.write(_pac_hdr + (_pac_body if method.upper() == "GET" else b""))
                    await writer.drain()
                except Exception:
                    pass
                _safe_close(writer)
                return

        # ---- v1.0.1：客户端进程白名单（v1.0.2 修订：PAC 端点先放行）----
        # 放在读完请求头、处理完 /edgecat.pac 之后，仍早于任何上游转发动作。
        # 原实现放在 handle 最前面，会把「取 PAC 的连接」也拦掉：Chromium 取不到
        # PAC 就回退直连，用户开了访问控制反而所有程序都不走代理；而取 PAC 的
        # 进程未必就是被代理的程序本身。PAC 只是本机脚本，不代理任何流量，
        # 因此不受进程白名单限制。
        if PROXY_ALLOW:
            try:
                _ok, _exe, _pid = proxy_acl.check_peer(
                    _peer, _lport, PROXY_ALLOW, self_exe=_SELF_EXE)
            except Exception:
                _ok, _exe, _pid = False, "", 0
            if not _ok:
                _acl_denied_log(_peer, _exe, _pid)
                try:
                    _deny = ("EdgeCat: process not allowed by proxy_allow ("
                             + (os.path.basename(_exe) or "unknown") + ")\n").encode("utf-8")
                    writer.write(
                        b"HTTP/1.1 403 Forbidden\r\n"
                        b"Content-Type: text/plain; charset=utf-8\r\n"
                        b"Connection: close\r\n"
                        b"Content-Length: " + str(len(_deny)).encode() + b"\r\n\r\n"
                        + _deny)
                    await writer.drain()
                except Exception:
                    pass
                _safe_close(writer)
                return
            if _exe:
                # 白名单路径已经查过 PID/路径，直接复用给实时信息
                try:
                    _STATUS_CLIENT.set((os.path.basename(_exe), _exe))
                except Exception:
                    pass

        if method.upper() == "CONNECT":
            host, port = _parse_connect_target(target)
            prelude = None
        else:
            # 绝对 URI 形式（明文 HTTP），改写为 origin-form 后整段转发
            host, port, prelude, reject = build_origin_request(method, target, lines[1:])
            if reject:
                writer.write(reject)
                await writer.drain()
                _safe_close(writer)
                return

        if not host:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            _safe_close(writer)
            return

        # v1.13.5（SEC-12）：authority 校验。原实现把解析结果直接下发，
        # 端口 0 / 99999 / 负数会一路带进隧道，落点侧建连失败后才回 502，
        # 用户白等十余秒；非法主机名（如 "a:443:444"、"a b"）则变成一次无意义 DNS。
        # 这一类请求在代理入口就该被拒，成本只有一次字符串比较。
        if not _valid_target(host, port):
            writer.write(_http_error(400, f"非法的目标地址：{host}:{port}"))
            await writer.drain()
            _safe_close(writer)
            return

        # ---- 路由判定：政策判据先行，地理判据随后 ----
        route = route_rules.classify(host)
        exit_tried = False

        # ⓿ v1.18：声明式白名单，优先级高于学习表、l2_hosts 与所有地理判据。
        # 这里只处理「强制直连」；其余三种动作（tunnel/landing/edge）都属隧道大类，
        # 由 force_tunnel + _decide_edge_route 接管，避免同一域名在两处判两次。
        static_act = ""
        if POLICY is not None and POLICY.enabled:
            static_act = POLICY.static_action(host)
            if static_act and host not in _WL_LOGGED:
                if len(_WL_LOGGED) > 300:
                    _WL_LOGGED.clear()
                _WL_LOGGED.add(host)
                print(f"[route] 白名单命中：{host} -> "
                      f"{static_policy.ACTION_DESC.get(static_act, static_act)}", flush=True)

        if static_act == static_policy.DIRECT:
            # v1.0.3：严格出口下，非国内域名的 direct 规则（含历史遗留的
            # config.json 例外）一律不生效，改走隧道/落点，避免真实 IP 直连。
            if STRICT_EGRESS and not cn_domains.allowed_direct_under_strict(host):
                if host not in _WL_LOGGED:
                    if len(_WL_LOGGED) > 300:
                        _WL_LOGGED.clear()
                    _WL_LOGGED.add(host)
                    print(f"[route] 严格出口：忽略非国内域名的白名单直连规则 {host}，改走隧道/落点",
                          flush=True)
            else:
                _log_direct(host, port, why="白名单强制直连")
                await relay_direct(reader, writer, host, port, prelude)
                return

        # ① 国内大模型端点：任何模式下都直连。
        # 这是政策判据，不能交给 IP 归属去猜：这些端点的风险不是"慢"，
        # 而是"经境外出口登录触发异地风控"，只有硬规则拦得住。
        if route == "cn_llm":
            _log_direct(host, port, why="国内大模型端点")
            await relay_direct(reader, writer, host, port, prelude)
            return

        # ② 直连记忆：记录过"隧道被拒、本机直连可用"的境外站。
        # 走它等于把真实 IP 交给目标，因此严格出口下必须屏蔽。
        # v1.18：白名单命中的目标不允许走这条「直连回落」。
        # `_PREFER_DIRECT` 是**观测结论**（曾经"隧道被拒且本机直连可达"），
        # 它排在白名单隧道分支之前，会让 chatgpt.com 这类 landing 目标
        # 以本机真实 IP 直达——与「出口归属决定能不能用」的设计意图相反。
        if (host in _PREFER_DIRECT and not STRICT_EGRESS
                and not (POLICY is not None and POLICY.enabled
                         and POLICY.force_tunnel(host))):
            # 优先用落点解析出的真实 IP：本机 DNS 很可能被污染，
            # 直接交给系统解析会连到假地址（hide.me、nthlink 就属这种）
            conn = await _direct_fallback_real(host, port)
            if conn is None:
                # 真实 IP 连不上时再用系统 DNS 试一次，但必须有时限。
                # 无上限的建连会被黑洞地址拖到 35 秒以上（实测 hide.me 出现
                # 35.8s / 000），此时浏览器早已放弃，这次尝试纯属浪费；
                # 4 秒内建不起来就直接给 502，让用户重试而不是干等。
                conn = await _direct_fallback(host, port)
            if conn is not None:
                _log_direct(host, port, why="已确认需直连")
                await relay_direct(reader, writer, host, port, prelude, conn=conn)
                return
            _log_direct(host, port, why="已确认需直连，但本机当前不可达")
            body = ("该站点被隧道拒绝转发，本机直连当前也未能在 4 秒内建连。\n"
                    "通常是该站点边缘临时抖动，重试一次即可；持续失败请检查本机网络。\n")
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
                         + body.encode("utf-8"))
            await writer.drain()
            _safe_close(writer)
            return

        # ④ 策略代理兜底：国内/内网目标就地直连，不占隧道、不烧落点配额
        # v1.13.3：强制隧道名单必须先于 BYPASS_CN 判定。原顺序下，若 DNS 污染
        # 把某个 _NO_LEARN / AI 目标解析成国内 IP，它会在这里被提前直连掉，
        # POLICY 根本没机会把它判成隧道（审核意见问题 6 / S04）。
        force_tunnel = (POLICY is not None and POLICY.enabled
                        and POLICY.force_tunnel(host))
        if force_tunnel:
            pass  # 落到下面的 _open_with_failover，不做任何直连尝试
        elif BYPASS_CN:
            if cn_domains.should_direct(host) and not (
                    STRICT_EGRESS and not cn_domains.allowed_direct_under_strict(host)):
                # v1.19.0：域名表命中不再等于"直连可用"。
                # 实测 counter-example：www.cloudflare.com 被表里的 cloudflare.com
                # 覆盖成强制直连，而它在本机 TCP 202ms 能连、TLS 一个字节都不回
                # （直连 curl 10s 超时），于是这个站**永久打不开**——表永远不会
                # 自愈，因为直连失败路径不写任何学习结论。
                # 这里改用与默认直连策略相同的验证（真实 TLS + 2s 结果缓存 +
                # 单飞）：验证通过才直连，不通过就落下去走隧道。
                conn = await _policy_direct(host, port)
                if conn is not None:
                    _log_direct(host, port)
                    await relay_direct(reader, writer, host, port, prelude, conn=conn)
                    return
                print(f"[route] {host} 命中国内直连表但直连不可用（TLS 未通过），改走隧道",
                      flush=True)
            elif cn_domains.should_direct(host):
                if host not in _WL_LOGGED:
                    if len(_WL_LOGGED) > 300:
                        _WL_LOGGED.clear()
                    _WL_LOGGED.add(host)
                    print(f"[route] 严格出口：忽略非国内域名的直连例外 {host}（cloudflare 等），改走隧道/落点",
                          flush=True)
            # 域名表未覆盖时，按目标 IP 归属再判一次（覆盖 58同城/少数派这类 .com 站）
            # v1.0.3：严格出口下关闭该兜底——本机 DNS 可能被污染，返回的「国内 IP」
            # 不可信；非国内目标必须走隧道，避免真实 IP 直连。
            if not STRICT_EGRESS:
                conn = await direct_if_cn(host, port)
                if conn is not None:
                    _log_direct(host, port, why="国内 IP")
                    await relay_direct(reader, writer, host, port, prelude, conn=conn)
                    return

        # ⑤ 默认直连策略：先直连，通了就记住这条域名以后直接放行；
        #    直连不通再走隧道，隧道通了同样记住——下次不再浪费一次探测。
        #    这是对「国内站/境外站靠表猜不准」的正面回答：不猜，直接试。
        policy_probe_failed = False
        if POLICY is not None and POLICY.enabled and not STRICT_EGRESS:
            decision = POLICY.decide(host)
            if decision in ("direct", "probe"):
                conn = await _policy_direct(host, port)
                if conn is not None:
                    st = [0, "unknown"]
                    _log_direct(host, port,
                                why="默认直连" if decision == "direct" else "直连探测通过")
                    await relay_direct(reader, writer, host, port, prelude,
                                       conn=conn, stats=st)
                    # 零回程字节可能是两种完全不同的情形：
                    #   · 上游侧失败/EOF（TLS 被 RST）-> 记「需走隧道」
                    #   · 浏览器主动取消、目标还没来得及回 -> 不能记，否则污染学习表
                    if st[0] > 0:
                        POLICY.note_direct_ok(host)
                        _DIRECT_FLIP_AT.pop(route_policy.suffix(host), None)
                    elif st[1] in ("upstream_error", "upstream_eof", "connect_failed"):
                        POLICY.note_tunnel_ok(host)
                    return
                if decision == "direct":
                    print(f"[route] {host} 记录可直连但当前不通，改走隧道", flush=True)
                    # v1.18：把结论翻转成「需走隧道」。
                    # 原实现只打印一句就继续，direct 表里的错误结论会一直留着——
                    # 于是**每个**请求都要先白跑一次直连探测（1.8s 超时）再走隧道。
                    # 但「一次失败就翻」是另一个极端：非白名单域名在并发首屏里
                    # 遇到"记录可直连但本次不通"（边缘抖动、DNS 瞬时污染）并不罕见，
                    # 一次失败就写表会让整站被钉进隧道。折中：
                    # 同一主域 60 秒内连续 2 次失败才翻转，翻转后清计数。
                    if not STRICT_EGRESS and _direct_flip_allowed(host):
                        POLICY.note_tunnel_ok(host)
                policy_probe_failed = (decision == "probe")

        _l2_used = False
        _mux_stream = None
        # ---- v1.18：CONNECT 管线化 ----
        # 原流程是「建好隧道 -> 回 200 -> 浏览器才开始 TLS 握手」，两段完全串行。
        # 改成先回 200，让浏览器立刻发 ClientHello，同时并行建隧道；
        # 浏览器首包先落在内存里，隧道就绪后一次性冲上去。省掉一个完整 RTT。
        _early = {"on": False, "buf": bytearray(), "task": None}
        if prelude is None and PIPELINE_CONNECT:
            try:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                _early["on"] = True
            except Exception:
                _safe_close(writer)
                return

            async def _prefetch() -> None:
                # 只读**一次**。TLS ClientHello 通常 200-500 字节、一个 TCP 段到达，
                # 一次 read 就能拿全；如果按"累计到 1KB 才返回"实现，就会永远等不到
                # 那 500 字节的剩余部分，把 await 拖满超时——实测这让 TLS 变慢 500ms。
                # 严格按"读到多少发多少"处理，剩余字节由后续数据泵按序续传。
                try:
                    chunk = await reader.read(16384)
                    if chunk:
                        _early["buf"] += chunk
                except Exception:
                    pass

            _early["task"] = asyncio.create_task(_prefetch())

        _landing_counted = False

        async def _open_l3(force_new_edge: bool = False):
            """落点 / 公用反代兜底建连 -> (reader, writer, via_proxy)。

            auto 模式默认先试自建落点；落点冷却中直接走公用反代，落点本次真实
            建连失败（且不是目标侧拒绝）也立即改走公用反代——用户这一条请求
            就能通，不必等后续请求凑满 3 次失败。成功时同步全局 _LEG_KIND /
            _LEG_URL 与数据面 link_cipher（proxy 腿走 /direct，裸字节）。
            """
            nonlocal _l2_used, link_cipher, _landing_counted
            allow_proxy = _proxy_leg_allowed(host, port)
            if allow_proxy and _landing_cooling():
                # 冷却中：落点已知不可用，不再拿用户请求去撞
                purl = _proxy_leg_url(host)
                _LEG_KIND[host] = "proxy"
                _LEG_URL[host] = purl
                _l2_used = True
                link_cipher = None
                r, w = await _open_with_failover(
                    host, port, force_new_edge=force_new_edge, url=purl)
                _log_l2(host, port)
                return r, w, True

            lurl = _landing_url(host)
            _LEG_KIND[host] = "landing"
            _LEG_URL[host] = lurl
            try:
                r, w = await _open_with_failover(
                    host, port, force_new_edge=force_new_edge, url=lurl)
            except Exception as exc:
                if not _landing_counted:
                    _landing_counted = True
                    _landing_failure(host, exc)
                if not allow_proxy or isinstance(exc, TargetRejected):
                    raise
                purl = _proxy_leg_url(host)
                print(f"[tunnel] {host}:{port} 落点不可用"
                      f"（{type(exc).__name__}: {exc}），本次立即改走公用反代",
                      flush=True)
                _LEG_KIND[host] = "proxy"
                _LEG_URL[host] = purl
                _l2_used = True
                link_cipher = None
                try:
                    r, w = await _open_with_failover(host, port, url=purl)
                except Exception as pexc:
                    # 落点失败已计过；_LEG_KIND 已是 proxy，外层 except 不会重复计
                    raise pexc from exc
                _log_l2(host, port)
                return r, w, True
            _l2_used = False
            link_cipher = _AUTO_CIPHER
            return r, w, False

        try:
            # ⑥ 隧道内部选路：/direct（Worker 自己出站）优先，落点只用于 CF 站。
            # 判据见 _decide_edge_route()：手工白名单 > 学习表 > CF 段判定 > 试一次。
            _edge_decided = await _decide_edge_route(host, port, force_landing=force_tunnel)
            if _edge_decided:
                l2_skip = False
                _mux_stalled = False
                if MUX_ENABLED:
                    mux = await _get_mux_for(host)
                    if mux is not None:
                        try:
                            _mux_stream = await mux.open_stream(host, port)
                            link_cipher = None
                            _l2_used = True
                            _log_l2(host, port)
                        except Exception as mux_exc:
                            msg = str(mux_exc)
                            low = msg.lower()
                            print(f"[tunnel] mux 开流 {host}:{port} 失败 -> "
                                  f"{type(mux_exc).__name__}: {msg}", flush=True)
                            _mux_stream = None
                            # 两种失败要分开：
                            #   ① 目标本身不可达（CF 段 / DNS 不存在）-> 单流也一样连不上，
                            #      直接降级落点，别再付一个 RTT；
                            #   ② 本连接的 Worker 子请求额度耗尽 -> 目标没毛病，
                            #      换一条新连接（= 新 invocation，额度是全新的）就能通，
                            #      绝不能因为这条报错就把用户甩到落点。
                            if "too many subrequests" in low:
                                _mux_stalled = True
                            elif _is_cf_self_error(msg):
                                # 目标是 CF 自有地址，Worker 出站被平台拒绝。
                                # 单流也是同一个 connect()，试了也一样，直接钉死走落点。
                                # 无落点模式下"落点"不存在，只能把原因讲明白。
                                if LANDING_OFF or PROXYIP_ON:
                                    raise RuntimeError(
                                        f"{host} 托管在 Cloudflare 上，Worker 不能连自己的网段"
                                        + ("（公用中转也没连上：反代暂时不可用，稍后会自动重试）"
                                           if PROXYIP_ON else
                                           "（无落点模式无第二条腿）")) from mux_exc
                                l2_skip = True
                                if POLICY is not None and POLICY.enabled:
                                    POLICY.note_landing(host)
                                _log_cf_self(host)
                            elif msg.startswith("connect:") or "cannot connect" in low:
                                if LANDING_OFF or PROXYIP_ON:
                                    raise RuntimeError(
                                        f"/direct 无法连接 {host}:{port}"
                                        + ("（公用中转也没连上：反代暂时不可用）"
                                           if PROXYIP_ON else "（无落点模式无兜底）")
                                        + f"：{msg}") from mux_exc
                                l2_skip = True
                if _mux_stalled:
                    # 这条连接的额度已经用完：把它从槽里摘掉并退役，
                    # 本次请求走单流（新 invocation，额度全新），下次进来自动重建。
                    _s = _mux_slot(host)
                    _dead = _mux_at(_s)
                    if _dead is not None:
                        _MUXES[_s] = None
                        asyncio.create_task(_retire_mux(_dead, wait=15.0))
                        print(f"[tunnel] mux 槽 {_s} 子请求额度耗尽，已退役重建；"
                              f"{host} 本次走单流", flush=True)
                if _mux_stream is None and not l2_skip:
                    try:
                        if _route_race_ok(host):
                            # v1.19.0（P1-2）：/direct 与落点并行，谁先回 ok 用谁。
                            # 落点赢意味着 /direct 慢或不通，本条的 8s 看门狗被省掉。
                            got3 = await _open_route_race(host, port)
                            if got3 is None:
                                raise RuntimeError("/direct 与落点均未在窗口内建连")
                            ws_reader, ws_writer, _race_edge = got3
                            if _race_edge:
                                link_cipher = None
                                _l2_used = True
                                _log_l2(host, port)
                            else:
                                link_cipher = _AUTO_CIPHER
                                _l2_used = False
                        else:
                            # v5：入口 URL 由选路决定 —— 可能是纯 /direct（edge），
                            # 也可能带 proxy=1（proxyip 策略或落点回落）。
                            ws_reader, ws_writer = await open_tunnel(
                                _leg_url(host, UPSTREAM_L2), TOKEN, host, port)
                            # 只有确定走成了 /direct 才切数据面为裸字节。
                            # 放在 open_tunnel 之后而不是之前：open_tunnel 内部要用全局 CIPHER
                            # 加密 hello、解密 ack，那时还不能变。
                            link_cipher = None
                            _l2_used = True
                            _log_l2(host, port)
                    except Exception as l2_exc:
                        # 无落点模式：没有可降级的腿。继续往下走只会去拨一条空隧道，
                        # 多付一个 RTT 再报同一个错 —— 直接把原始原因抛给调用方。
                        if LANDING_OFF or PROXYIP_ON:
                            raise RuntimeError(
                                f"/direct 自连 {host}:{port} 失败"
                                + ("（公用中转也没连上：反代暂时不可用）" if PROXYIP_ON
                                   else "（无落点模式无兜底）")
                                + f"：{l2_exc}") from l2_exc
                        if _LEG_KIND.get(host) == "proxy" and _landing_cooling():
                            # 本次选的就是公用反代（落点在冷却），反代也失败时
                            # 落点同样不可用，直接报错，别再重复拨一遍反代。
                            raise RuntimeError(
                                f"公用反代与落点均不可用（落点冷却中）：{l2_exc}"
                            ) from l2_exc
                        print(f"[tunnel] L2 自连 {host}:{port} 失败，降级落点 -> "
                              f"{type(l2_exc).__name__}: {l2_exc}", flush=True)
                        ws_reader = ws_writer = None
                        link_cipher = _AUTO_CIPHER
                        # v1.0.2（修复）：降级必须把入口表一起改回落点。
                        # 否则下面 _open_with_failover 仍按 _LEG_URL 去拨 /direct，
                        # 「降级落点」变成重试同一条坏路线，请求必 502。
                        if not (LANDING_OFF or PROXYIP_ON):
                            _LEG_KIND[host] = "landing"
                            _LEG_URL[host] = _landing_url(host)
                        # 记住这次失败：同一个站不必每个页面都撞一次必然失败的 /direct。
                        # 但只记「WS 都没升级成功」这一种——升级成功后才断的，可能是
                        # 目标侧临时抖动，不该永久钉死。
                        if POLICY is not None and POLICY.enabled and "101" not in str(l2_exc):
                            POLICY.note_landing(host)
                        # 进程内惩罚：连续 3 次 /direct 建连失败 -> 300s 内直接走落点。
                        # 不写学习表（落点是"这一跳此刻不通"，不是"这个站必须落点"）。
                        # 不接线的话，白名单 tunnel 站每个请求都要先白付一次失败的
                        # /direct 往返（route-auditor R7）。
                        _l2_penalize(host)
                        if _is_cf_self_error(str(l2_exc)):
                            _log_cf_self(host)
            if ws_reader is None:
                # v1.18：自适应双路竞速。只在「该站首次访问」或「近期失败率偏高」
                # 时启用，稳定后自动退回单路，不会常态翻倍消耗 Worker 配额。
                # 注意：这是**同一路线内**换边缘 IP，与上面的路线级竞速不是一回事。
                got = None
                if _race_decision(host):
                    got = await _open_race(host, port)
                if got is not None:
                    ws_reader, ws_writer = got[0]
                else:
                    ws_reader, ws_writer, _via_proxy = await _open_l3()
        except Exception as exc:  # 落点不可达：直接告诉浏览器，避免静默挂死
            # v1.0.2：只有「实际走落点且不是目标侧拒绝」的失败才计入落点健康，
            # 本机直连 /health 探活不再参与判定（见 _landing_keepalive_loop）。
            # _landing_counted：_open_l3 内部已计过失败时不再重复计。
            if (not _landing_counted and not _l2_used
                    and _LEG_KIND.get(host) == "landing"):
                _landing_failure(host, exc)
            key = f"{host}:{port}"
            if key not in _WARNED:
                if len(_WARNED) > 200:
                    _WARNED.clear()
                _WARNED.add(key)
                print(f"[tunnel] {key} 建立失败 -> {type(exc).__name__}: {exc}", flush=True)
            # v1.18：管线化已经回过 200，此时无法再改状态码，也不能再写 502 正文
            # （浏览器会把它当成隧道内的数据）。只能硬关，让它自己重试。
            if _early["on"]:
                if _early["task"] is not None:
                    _early["task"].cancel()
                _safe_close(writer)
                return
            # ==== 隧道失败之后：先试二级出口，否则按严格出口/拒绝策略决定 ====
            if not exit_tried and _exit_applies(host):
                conn = await open_via_exit(host, port)
                exit_tried = True
                if conn is not None:
                    _log_exit(host, port, why="隧道失败，改走二级出口")
                    await relay_direct(reader, writer, host, port, prelude, conn=conn)
                    return

            msg = str(exc)
            reject = isinstance(exc, TargetRejected)
            if reject:
                if STRICT_EGRESS:
                    body = (
                        f"严格出口模式：隧道拒绝转发 {key}，按配置不回落本机直连。\n"
                        f"如需允许直连回落，请用 --strict-egress off（或不设该选项）。\n"
                        f"原始错误：{msg}"
                    ).encode("utf-8", "replace")
                # 不在客户端猜「是哪一种失败」：workerd 对「DNS 解析失败」和
                # 「拒绝连 CF 自指地址」返回的是同一句 cannot connect to the
                # specified address，按文本归因必然误判。只把三种可能和原始错误
                # 一起给出，让用户能自己对照判断，也不制造错误结论。
                elif "cannot connect to the specified address" in msg or "HTTP-based service" in msg:
                    # 注意：这里只把该文案当作「降级触发条件」，不当作归因结论——
                    # workerd 对「DNS 解析失败」和「拒绝连 CF 自指地址」返回的
                    # 是同一句话，无法区分。所以先试直连：能连上说明确实是
                    # 隧道走不通而本机可达（CF 托管站点的典型情形），就地降级；
                    # 连不上则原样返回错误，与旧行为一致，不会把能通的站判死。
                    # 顺序上先用落点解析的真实 IP，再用系统 DNS：
                    # 污染环境下系统解析会返回假地址，先试它等于白等一个超时。
                    # v1.19.9.3：严格出口必须在这里也生效。原来只挡住了
                    # `reject` 分支，本分支（workerd 统一的 "cannot connect" 文案）
                    # 仍会回落直连——那是**没有任何出口归属保证的出口**，
                    # 目标看到的就是本机真实 IP。开启严格出口时一律不给。
                    if STRICT_EGRESS:
                        body = (
                            f"严格出口：隧道无法连接 {key}，按配置不回落本机直连。\n"
                            f"（该分支原会改直连，已按严格出口拦住——直连出口就是本机真实 IP）\n"
                            f"如需允许直连回落，请用 --strict-egress off。\n"
                            f"原始错误：{msg}"
                        ).encode("utf-8", "replace")
                        writer.write(b"HTTP/1.1 502 Bad Gateway\r\n"
                                     b"Content-Type: text/plain; charset=utf-8\r\n\r\n" + body)
                        await writer.drain()
                        _safe_close(writer)
                        return
                    conn = await _direct_fallback_real(host, port)
                    if conn is None:
                        conn = await _direct_fallback(host, port)
                    if conn is not None:
                        _remember_prefer_direct(host)
                        _log_direct(host, port, why="隧道被拒，改直连")
                        await relay_direct(reader, writer, host, port, prelude, conn=conn)
                        return
                    body = (
                        f"隧道无法连接 {key}，且本机直连亦失败。\n"
                        f"可能原因：\n"
                        f"  1) 目标托管在 Cloudflare 上：CF 禁止 Worker 连接 CF 自身网络"
                        f"（自指限制），需给 Worker 配 LANDING_URL 落点才能通；\n"
                        f"  2) 域名不存在或 DNS 解析失败；\n"
                        f"  3) 目标侧拒绝该连接（端口未开放 / 被中间设备阻断）。\n"
                        f"原始错误：{msg}"
                    ).encode("utf-8", "replace")
                else:
                    body = f"目标拒绝转发：{msg}".encode("utf-8", "replace")
            else:
                body = f"隧道不可用：{type(exc).__name__}: {exc}".encode("utf-8", "replace")
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n" + body)
            await writer.drain()
            _safe_close(writer)
            return

        # ---- v1.19.0：路线定档 + 落点冷启动标记（P1-3）----
        # 建连耗时在这里结算：从这里到 200 之间只有一次 drain，可忽略。
        # 落点慢建连几乎只有一种成因——Render 实例刚被唤醒（实测 11.3s）。
        # 标记 60s，期内该主域改走 /direct，避免同页面的后续连接连着重付。
        _m["route"] = "edge" if _l2_used else "landing"
        _m["t_conn"] = time.monotonic() - _t0
        if not _l2_used and _m["t_conn"] >= _LANDING_SLOW:
            if not _landing_cold(host):
                # v1.20.1（修复 A）：归因。若保活刚刚成功过，说明 /health 叫醒的
                # 实例不是这条隧道实际用的那个——客户端再改保活逻辑也没用，
                # 必须去核对 landing_health 与 Worker 的 LANDING_URL 是否同一服务。
                _ka_age = time.time() - _LAST_KEEPALIVE_OK if _LAST_KEEPALIVE_OK else None
                _ka_note = ""
                if _ka_age is not None and _ka_age < LANDING_KEEPALIVE_S * 3:
                    _ka_note = (f"；距上次保活成功仅 {_ka_age:.0f}s，保活未生效"
                                f"（核对 landing_health 与落点是否同一实例）")
                print(f"[tunnel] 落点建连 {_m['t_conn']:.1f}s（疑似实例唤醒），"
                      f"{int(_LANDING_COLD_TTL)}s 内 {host} 优先走自连"
                      f"{_ka_note}", flush=True)
            _mark_landing_cold(host)

        # 隧道已建立，但"建连成功"不等于"这条链路能用"：Cloudflare 边缘偶发
        # WS 握手成功却一个字节都不回（首字节看门狗专抓这种情形）。若在这里就
        # 记录，会把"能建连但传不动"的站永久锁进隧道表——实测 hf.co、
        # microsoft.com 就是这样被记进去的，清理后两分钟又长回来。
        # 所以改为等首个回程字节到达后再记（on_first_byte 回调），且每个连接只记一次。
        _learned = {"done": False}

        def _note_tunnel_once() -> None:
            """首个回程字节到达：这是「这条链路真的能用」的唯一证据。"""
            if _learned["done"]:
                return
            _learned["done"] = True
            # v1.0.2：真实经落点成功一次即清零连续失败、恢复健康。
            if not _l2_used:
                _landing_success(host)
            # v1.19.9（A）：记"该主域可用"，供首字节预算分档使用。
            _note_host_ok(host)
            # v1.19.0（P0-3）：先记指标。放在学习逻辑之前，
            # 因为"记不记学习表"和"这次到底多快"是两件事，后者不能被前者短路。
            if not _m["rec"]:
                _m["rec"] = True
                _record_conn(_m["route"] or ("edge" if _l2_used else "landing"),
                             _m["t_conn"], time.monotonic() - _t0 - _m["t_conn"],
                             True)
            if POLICY is None:
                return
            if _l2_used:
                # 走 /direct 且真的有数据回来 -> 记住以后优先自连（省掉落点那一跳）
                _L2_PENALTY.pop(host, None)     # 惩罚只在"首字节到达"时解除
                POLICY.note_edge_ok(host)
            if policy_probe_failed:
                POLICY.note_tunnel_ok(host)

        if prelude is None and not _early["on"]:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()

        # ---- 管线化预读收口 ----
        # 必须在这里等它结束再启动数据泵：两个协程同时 read 同一个 StreamReader
        # 会把字节流拆散，导致写到上游的顺序与浏览器发送顺序不一致（TLS 直接失败）。
        # 预读只读到 1KB 就自行返回，正常情况下这一步是 0 等待。
        _early_head = b""
        if _early["task"] is not None:
            try:
                await asyncio.wait_for(asyncio.shield(_early["task"]), timeout=0.25)
            except asyncio.TimeoutError:
                _early["task"].cancel()
                try:
                    await _early["task"]
                except (asyncio.CancelledError, Exception):
                    pass
            except Exception:
                pass
            _early_head = bytes(_early["buf"])

        # ⑦ 数据面：mux 流已经是裸字节，不再有 WS 帧头与加密层，
        #    所以不能复用 tcp_to_ws / ws_to_tcp（它们按 WS 帧解析），走单独的两条泵。
        if _mux_stream is not None:
            cap = {"buf": bytearray(), "on": True}
            try:
                head0 = _early_head or prelude
                if head0:
                    _mux_stream.write(head0)
                    cap["buf"] += head0
                    await _mux_stream.drain()
            except Exception:
                _safe_close(writer)
                return

            def _mux_first() -> None:
                cap["on"] = False            # 已有回程字节，重放不再有意义
                _note_host_ok(host)          # v1.19.9（A）：mux 成功同样算"已知可用"
                _note_tunnel_once()

            # mux 的首字节预算比单流短：走 /direct 的多是非 CF 站，正常 1s 内就有回程；
            # 超过 6s 没动静基本是「目标拒绝数据中心出口」，早点换落点比干等 15s 好。
            # v1.19.9（A）：上限取分档后的预算，别再把 22s 的满额漏到 mux 上。
            _budget = _first_byte_budget(host)
            mux_fb = min(_budget, 6.0) if _budget > 0 else 0.0
            up = asyncio.create_task(mux_pump_up(reader, _mux_stream, cap))
            down = asyncio.create_task(
                mux_pump_down(_mux_stream, writer, first_timeout=mux_fb,
                              on_first_byte=_mux_first))
            done, pending = await asyncio.wait({up, down},
                                               return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            stalled = False
            if down in done and not down.cancelled():
                try:
                    stalled = (down.result() == "stall")
                except Exception:
                    stalled = False
            try:
                _mux_stream.finish()
            except Exception:
                pass

            if not stalled or not cap["buf"]:
                _safe_close(writer)
                return

            # 首字节没来：这条路径（Worker 自己出站）大概率被目标拒了。
            # 就地换到落点，并把已发出的字节重放一遍——浏览器那头还没收到任何数据，
            # 重放是安全的（与单流路径的换边重试同理）。
            if POLICY is not None and POLICY.enabled:
                POLICY.note_landing(host)
            print(f"[tunnel] {host}:{port} 经 mux {mux_fb:g}s 无首字节，改走落点重试",
                  flush=True)
            try:
                ws_reader, ws_writer, _via_proxy = await _open_l3()
            except Exception as exc:
                print(f"[tunnel] 落点/反代重试也失败 -> {type(exc).__name__}: {exc}",
                      flush=True)
                _safe_close(writer)
                return
            # _open_l3 已按实际走的腿（落点或公用反代）设好 _l2_used / cipher
            _m["route"] = "edge" if _l2_used else "landing"
            head = bytes(cap["buf"])
        else:
            # head 需要参与「换边重试」的重放：明文 HTTP 的请求行（含 Host）也算，
            # 否则重试后端到的是没有请求的裸连接。
            # v1.18：管线化路径下，浏览器首包已提前读进 _early_head，必须一并重放。
            head = _early_head or prelude
        attempt = 0
        first_seen = False          # v1.19.9（B）：本次连接是否已有回程字节
        hedged = False              # 对冲只做一次，避免连环建连
        while True:
            cap = {"buf": bytearray(), "on": True}
            if head:
                ws_writer.write(ws.encode_frame(_seal_with(link_cipher, head),
                                                ws.OP_BIN, mask=True))
                await ws_writer.drain()
                cap["buf"] += head

            # v1.19.9（A）：预算先按"这个主域是否已知可用"分档，再按尝试次数切分。
            # 已知可用 = 8s（首次 5.2s / 重试 2.8s），未知或落点冷启动 = 满额 22s。
            # 明文幂等请求（GET/HEAD/OPTIONS）现在也参与 65/35 切分与重试——
            # 原实现 prelude 非空就锁死"一次机会 + 满额 22s"，这正是 204 探针
            # 干等 22 秒的来源。
            budget = _first_byte_budget(host)
            if first_seen:
                fb = 0.0                 # 已有回程字节：不再挂首字节看门狗
            elif STALL_RETRY and (prelude is None or method.upper() in _REPLAY_METHODS):
                fb = _stall_timeout(budget, attempt)
            else:
                fb = budget

            up = asyncio.create_task(tcp_to_ws(reader, ws_writer, cap, cipher=link_cipher))
            down = asyncio.create_task(ws_to_tcp(ws_reader, writer,
                                                 first_timeout=fb,
                                                 label=f"{host}:{port}", cap=cap,
                                                 on_first_byte=_note_tunnel_once,
                                                 ws_writer=ws_writer,
                                                 cipher=link_cipher))
            # v1.19.9（B）：静默 HEDGE_AFTER 秒就并行开第二条抢首字节，
            # 而不是等看门狗（5.2s）到点再串行换边。
            # v1.19.9.1：阈值按路径分档 —— 落点路径建连本身 1.3–2.4s，
            # 用 2.5s 会把正常请求当卡死（每次双开、首个请求常 000）。
            hedge_after = _hedge_after_for(host)
            hedge_task = None
            if hedge_after > 0 and budget > 0 and not hedged and not first_seen:
                hedge_task = asyncio.create_task(_hedge_first_byte(
                    host, port, method, prelude, head, cap, link_cipher,
                    hedge_after, max(0.8, budget - hedge_after - 0.3),
                    is_l2=_l2_used))
                hedged = True
            picks = {up, down, hedge_task} if hedge_task is not None else {up, down}
            done, pending = await asyncio.wait(picks, return_when=asyncio.FIRST_COMPLETED)

            # 对冲赢：主链路零回程、第二条已拿到首字节 → 整体换过去。
            # 首包由这里写进本地 socket；之后重开双向泵（first_seen=True，不再计时）。
            if hedge_task is not None and hedge_task in done and not hedge_task.cancelled():
                won = None
                try:
                    won = hedge_task.result()
                except Exception:
                    won = None
                if won:
                    for t in (up, down):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(up, down, return_exceptions=True)
                    _safe_close(ws_writer)          # 主链路作废（可能仍被服务端挂着）
                    _, ws_reader, ws_writer, payload0, snap_len = won
                    # v1.19.9.3：对冲走的是**同一路径的另一条边缘**，所以数据面
                    # cipher 与主链路一致——这里不能再硬设 _AUTO_CIPHER（那是落点
                    # 专用的），否则自连对冲拿到的明文帧会被当成密文解，首字节乱码。
                    first_seen = True
                    head = b""
                    cap["on"] = False
                    # v1.19.9（B）关键补丁：对冲开火时用的是 0.3~2.5s 那一刻的快照，
                    # 之后主链路还在继续转发浏览器字节。那段"增量"必须补到对冲连接，
                    # 否则 TLS 记录中间缺一段（受控触发实测：抢到首字节后浏览器仍 000）。
                    delta = bytes(cap["buf"])
                    delta = delta[snap_len:] if len(delta) >= snap_len else b""
                    try:
                        if delta:
                            ws_writer.write(ws.encode_frame(
                                _seal_with(link_cipher, delta), ws.OP_BIN, mask=True))
                            await ws_writer.drain()
                            print(f"[tunnel] {host}:{port} 对冲接管：补发快照后增量 "
                                  f"{len(delta)} 字节（快照 {snap_len}B）", flush=True)
                        writer.write(payload0)
                        await writer.drain()
                    except Exception:
                        _safe_close(writer)
                        _safe_close(ws_writer)
                        return
                    _note_tunnel_once()
                    continue
            # v1.13.3 半关闭（客户端侧有限改进）：本地写方向先结束（浏览器发完请求
            # 后发 FIN）不等于整条连接结束，服务器可能仍有响应要回。给下行一个有上限
            # 的宽限期，而不是立刻取消。完整的 FIN/RST 控制帧需三端同步改协议，
            # 留到 MUX v2，此处先把最常见的「上传完等响应」场景修好。
            if up in done and down in pending and prelude is None:
                try:
                    await asyncio.wait_for(asyncio.shield(down), timeout=HALF_CLOSE_GRACE)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            for task in pending:
                if not task.done():
                    task.cancel()
            reason = ""
            # 收取两个方向的结果，避免 asyncio 在回收时打印 "Task exception was never retrieved"
            for task in list(done) + list(pending):
                try:
                    res = await task
                    if task is down and isinstance(res, str):
                        reason = res
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    # v1.13.5：不再静默。原实现把两个方向的异常一律 pass，
                    # 于是「令牌与落点不一致」「帧被中间设备篡改」这类问题表现为
                    # 浏览器收到 200 后连接被直接断开，日志里一条记录都没有，
                    # 现场无法区分"网络抖动"和"配置错误"。
                    if task is down:
                        _warn_down_once(f"{type(exc).__name__}: {exc}")

            # v1.0.2（关键修复）：/direct（Worker 出站）握手成功、却在首字节
            # 到达前就被关掉（Worker 回报 target closed / down-eof，或零回传即
            # 断开/超时）。旧实现直接 break 掉浏览器连接：既不降级落点、也不记
            # 学习/惩罚，于是同一目标每次请求都重走这条不通的 /direct，表现为
            # 「一大片网站打不开」。此刻浏览器尚未收到任何回程字节，把已发字节
            # 重放到落点是安全的（与换边重试同一安全性判据 _replayable）。
            _no_bytes = bool(cap.get("on")) and not _learned["done"]
            if (_l2_used and _no_bytes and down in done and up not in done
                    and reason in ("stall", "eof", "closed")):
                _l2_penalize(host)
                if reason == "closed" and POLICY is not None and POLICY.enabled:
                    # Worker 明确回报目标侧关闭：对该目标 /direct 这条路走不通
                    # 是确定性结论，写学习表让后续请求直接走落点。
                    POLICY.note_landing(host)
                can_fallback = (
                    attempt == 0
                    and not (LANDING_OFF or PROXYIP_ON or not UPSTREAM)
                    and _replayable(method, prelude, cap, bytes(head or b""))
                    and len(cap["buf"]) <= STALL_RETRY_CAP)
                if can_fallback:
                    attempt += 1
                    why_txt = {"stall": f"首字节 {fb:g}s 未到",
                               "closed": "Worker 回报目标关闭",
                               "eof": "零回传即断开"}.get(reason, reason)
                    print(f"[tunnel] {host}:{port} 自连 {why_txt}且零回程，"
                          f"本次改走落点重试（重放 {len(cap['buf'])} 字节）",
                          flush=True)
                    _safe_close(ws_writer)
                    ws_writer = None
                    try:
                        ws_reader, ws_writer, _via_proxy = await _open_l3()
                    except Exception as exc:
                        print(f"[tunnel] {host}:{port} 落点/反代重试也失败 -> "
                              f"{type(exc).__name__}: {exc}", flush=True)
                        ws_reader = None
                        break
                    _m["route"] = "edge" if _l2_used else "landing"
                    head = bytes(cap["buf"])
                    continue
                break

            # 换边重试的前提：零回程数据、重放安全、只重试一次。
            # v1.19.9（A）：判定收敛到 _replayable()——TLS 看握手期，
            # 明文看"幂等方法且浏览器未追加字节"。少了这层判定，
            # POST 可能在服务器侧被执行两次。
            if (STALL_RETRY and reason == "stall" and attempt == 0
                    and _replayable(method, prelude, cap, bytes(head or b""))
                    and len(cap["buf"]) <= STALL_RETRY_CAP):
                attempt += 1
                # 换边重试一定回到 L3 落点（_open_with_failover），所以数据面要恢复
                # 成全局 CIPHER。忘了这一句，重试后的帧会以明文发给需要解密的落点。
                link_cipher = _AUTO_CIPHER
                print(f"[tunnel] {host}:{port} 换边缘重试"
                      f"（重放 {len(cap['buf'])} 字节已发数据）", flush=True)
                _safe_close(ws_writer)
                try:
                    if _l2_used:
                        ws_reader, ws_writer, _via_proxy = await _open_l3()
                        _m["route"] = "edge" if _l2_used else "landing"
                    else:
                        ws_reader, ws_writer = await _open_with_failover(
                            host, port, force_new_edge=True)
                except Exception as exc:
                    print(f"[tunnel] {host}:{port} 重试失败 -> {type(exc).__name__}: {exc}", flush=True)
                    break
                head = bytes(cap["buf"])
                continue
            break
    except Exception as exc:
        print(f"[tunnel] 处理连接时异常 -> {type(exc).__name__}: {exc}", flush=True)
    finally:
        _ACTIVE_REQ -= 1
        # 未记录过的连接：说明隧道根本没建成（或有路线但零回程字节）。
        # 这类必须记 ok=False，否则摘要里的"失败数"永远偏低。
        if not _m["rec"] and _m["route"]:
            _record_conn(_m["route"], _m["t_conn"], 0.0, False)
        _safe_close(ws_writer)
        _safe_close(writer)


def _load_config() -> dict:
    """读取 config.json（由配置向导写入）；不存在则返回空配置"""
    try:
        data = json.loads(open(CONFIG_FILE, encoding="utf-8").read())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _stall_timeout(total: float, attempt: int) -> float:
    """把首字节看门狗的总预算按尝试次数切分，让换边重试不拉长最坏等待。

    首次尝试拿 65%，给"服务器本来就慢"留余量；重试只拿剩下的 35%——
    重试的前提是第一次零回程，多半是边缘数据面故障，换到健康边缘后首字节通常 <1s。
    最坏总时长仍等于 total，与不重试持平。
    """
    if total <= 0:
        return 0.0
    return total * (0.65 if attempt == 0 else 0.35)


def _install_quiet_handler() -> None:
    """压掉 Windows Proactor 在收尾必然抛的噪声。

    对端强关连接后 _call_connection_lost 里的 sock.shutdown 会抛
    ConnectionResetError(10054)，asyncio 以 "Exception in callback" 打印整段堆栈。
    它不代表任何问题，但会把真正有用的日志淹掉；只过滤这一种，其余照旧上抛。
    """
    def handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        msg = str(context.get("message") or "")
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)) and "connection_lost" in msg:
            return
        # Windows 网卡抖动时 Proactor 的 accept 会抛 WinError 64；监听重建由
        # _listen_forever 负责并会单独打印，这里压掉 asyncio 的整段噪声堆栈。
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 64:
            return
        loop.default_exception_handler(context)

    try:
        asyncio.get_running_loop().set_exception_handler(handler)
    except Exception:
        pass


def _sync_system_proxy(port: int, on: bool) -> None:
    """让系统代理严格跟随「端口是否在监听」。

    为什么必须在这里做：注册表里的 ProxyEnable 是持久状态，进程退出或监听
    中断都不会自动撤销。一旦「端口没人听 + 系统代理仍指着它」，浏览器每个
    请求都发向死端口，表现为整台机器没网（本项目多次因此被误判为断网）。

    两个约束：
    1. 只对 config.json 里的**正式监听端口**生效。临时实例（1889x 压测端口）
       绝不碰全局代理，否则测试一结束就把生产代理关掉。
    2. 顺序不可颠倒：bind 成功 → 才指向；监听断开 → 立刻撤销。
    """
    try:
        _, cfg_port = proxy_lifecycle.configured_listen()
    except Exception:
        return
    if port != cfg_port:
        return
    try:
        if on:
            proxy_lifecycle.acquire(port)
            print(f"[tunnel] 系统代理已指向本地 PAC http://127.0.0.1:{port}/edgecat.pac（随监听建立）", flush=True)
        elif proxy_lifecycle.release(port):
            print("[tunnel] 监听已断开，系统代理已撤销（恢复直连）", flush=True)
    except Exception as exc:
        print(f"[tunnel] 系统代理同步失败 -> {type(exc).__name__}: {exc}", flush=True)


async def _listen_forever(handle, host: str, port: int, stop: asyncio.Event) -> None:
    """常驻监听：监听 socket 意外消失时自动重建，避免「进程在、端口没了」。

    Windows Proactor 在网卡/网络名抖动时 accept 会抛 WinError 64，asyncio
    会把监听 socket 悄悄关闭，但 serve_forever() 不一定把异常抛给调用方——
    结果就是进程还活着、18888 已无人监听，所有请求超时且日志停在半路。
    这里同时等待 serve_forever 与 wait_closed，任一结束就重建监听；
    切换 Selector 事件循环后仍保留这层兜底。
    """
    server = await asyncio.start_server(handle, host, port,
                                        backlog=_LISTEN_BACKLOG)
    # v1.19.9.5：附上「进程启动后多久可连接」。这是"启动慢"的唯一权威数字——
    # supervisor 的 listening 行是轮询出来的（旧版固定 5s 一次，会把 1.8s 报成 5s），
    # 见 README §6.10。
    print(f"[tunnel] 本地代理已启动 http://{host}:{port}"
          f"（进程启动后 {_process_age():.1f}s）", flush=True)
    _sync_system_proxy(port, True)
    _activate_env_proxy(port)
    while not stop.is_set():
        serve_task = asyncio.create_task(server.serve_forever())
        closed_task = asyncio.create_task(server.wait_closed())
        reason = ""
        try:
            done, _ = await asyncio.wait(
                {serve_task, closed_task}, return_when=asyncio.FIRST_COMPLETED)
            if serve_task in done:
                exc = serve_task.exception()
                if exc is not None:
                    raise exc
                reason = "serve_forever 提前返回"
            elif closed_task in done:
                reason = "监听 socket 意外关闭"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            for task in (serve_task, closed_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(serve_task, closed_task, return_exceptions=True)

        if stop.is_set():
            break
        # 监听已断（网卡抖动/accept 异常）：先撤代理再重建，避免这 1 秒里
        # 浏览器把请求发向一个无人监听的端口。
        _sync_system_proxy(port, False)
        server.close()
        try:
            await server.wait_closed()
        except Exception:
            pass
        if reason:
            print(f"[tunnel] 监听中断（{reason}），1 秒后自动重建", flush=True)
        await asyncio.sleep(1)
        if stop.is_set():
            break
        server = await asyncio.start_server(handle, host, port,
                                        backlog=_LISTEN_BACKLOG)
        print(f"[tunnel] 本地代理已重新监听 http://{host}:{port}", flush=True)
        _sync_system_proxy(port, True)

    _sync_system_proxy(port, False)
    server.close()
    try:
        await server.wait_closed()
    except Exception:
        pass


# v1.0.2：桌面应用接入必须等监听成功后再写环境变量。
# 看门狗 / 守夜 / 计划清理都以「端口不通 + 变量指向本端口」判定为残留并还原；
# 若在 bind 之前就写，刚写好的变量会被这几个清理者当成死配置清掉，界面却还
# 显示"已启用"，桌面端实际又走了直连。这里只记录选法，监听建立后激活一次。
_ENV_PROXY_CHOICE = "off"
_ENV_PROXY_QUIET_OFF = False
_ENV_PROXY_FORCE = False
_ENV_PROXY_ACTIVATED = False


def _set_env_proxy_choice(choice: str, quiet_off: bool = False,
                          force: bool = False) -> None:
    """记下桌面应用接入选法；真正的写入在监听建立后由 _activate_env_proxy 完成。"""
    global _ENV_PROXY_CHOICE, _ENV_PROXY_QUIET_OFF, _ENV_PROXY_FORCE
    _ENV_PROXY_CHOICE = choice
    _ENV_PROXY_QUIET_OFF = quiet_off
    _ENV_PROXY_FORCE = force
    if choice == "off" and not quiet_off:
        print("[tunnel] 桌面应用接入  已关闭（env_proxy_on=false）："
              "只认环境变量的桌面应用会直接出网", flush=True)


def _activate_env_proxy(port: int) -> None:
    """监听已就绪后写入 HTTP(S)_PROXY（本进程只做一次）。

    桌面版 ChatGPT / Claude / Gemini / Antigravity 的内核走 Go / Node，只读
    HTTP(S)_PROXY，读不到就直接出网。写入前备份原值，退出时按备份还原——
    变量写在 HKCU\\Environment 是持久化的，代理停掉后若仍指向死端口，
    所有命令行工具都会集体超时。所以既注册 atexit，停止脚本与看门狗再兜底。
    """
    global _ENV_PROXY_ACTIVATED
    if _ENV_PROXY_ACTIVATED or _ENV_PROXY_CHOICE != "on":
        return
    # 与系统代理同一条约束：临时实例（压测/自检端口）不改全局环境变量，
    # 除非命令行显式 --env-proxy on 强制指定。
    if not _ENV_PROXY_FORCE:
        try:
            _, cfg_port = proxy_lifecycle.configured_listen()
        except Exception:
            cfg_port = port
        if port != cfg_port:
            return
    _ENV_PROXY_ACTIVATED = True
    try:
        if env_proxy.enable(port, quiet=True) == 0:
            atexit.register(env_proxy.disable, True, port)
            print(f"[tunnel] 桌面应用接入  已开启：HTTP(S)_PROXY -> http://127.0.0.1:{port}"
                  f"（退出时自动还原；已在运行的桌面应用需完全退出重开）", flush=True)
    except Exception as exc:
        _ENV_PROXY_ACTIVATED = False
        print(f"[tunnel] 桌面应用接入设置失败 -> {type(exc).__name__}: {exc}", flush=True)


async def main() -> None:
    cfg = _load_config()
    _install_quiet_handler()

    ap = argparse.ArgumentParser(description="本地代理客户端（自建隧道，无需 VPN）")
    ap.add_argument("--listen", default=cfg.get("listen") or "127.0.0.1:18888", help="本地监听地址:端口")
    ap.add_argument("--upstream", default=cfg.get("upstream") or "",
                    help="落点，如 ws://xxx.workers.dev/tunnel2（默认 80 端口；也可写 wss://）；也可写入 config.json")
    ap.add_argument("--token", default="", help="与落点一致的令牌，省略则读 config.json 或 .tunnel_token")
    ap.add_argument("--auto-ip", action="store_true", help="从内置 IP 池优选边缘 IP（绕 DNS 污染）")
    ap.add_argument("--connect-ip", default="", help="手动指定边缘 IP，逗号分隔可多个")
    ap.add_argument("--ip-file", default="", help="从文件读取候选 IP，每行一个")
    ap.add_argument("--l2-host", default="",
                    help="强制走 Worker 自连（/direct）的域名，逗号分隔；"
                         "不配也可用——默认按目标是否 CF 托管自动分流")
    ap.add_argument("--no-l2", action="store_true",
                    help="关闭 /direct 自连分流，全部流量经落点（回滚用）")
    ap.add_argument("--no-mux", action="store_true",
                    help="（已废弃，v1.0.1 起固定单流；保留仅为兼容旧脚本）")
    ap.add_argument("--mux-conns", type=int, default=None,
                    help="（已废弃，v1.0.1 起 mux 已移除，参数被忽略）")
    ap.add_argument("--no-cache", action="store_true", help="忽略 IP 缓存，强制重新优选")
    ap.add_argument("--prefer-country", default="",
                    help="手动指定出口国家优先级，逗号分隔，如 US,JP,SG")
    ap.add_argument("--encrypt", choices=["on", "off"], default=None,
                    help="应用层 AES-GCM 加密：on 时落点须为 .../tunnel2；默认按路径自动判断")
    ap.add_argument("--list-exits", action="store_true",
                    help="只探测并列出可用出口（机房/国家/延迟），不启动代理")
    ap.add_argument("--first-byte-timeout", type=float, default=None,
                    help="首字节看门狗：连接建立后多少秒仍无任何数据帧则主动断开；"
                         "0 表示关闭不干预（默认 8）")
    ap.add_argument("--pool-size", type=int, default=None,
                    help="未绑定目标的 WebSocket 预热连接数（默认 4，0 表示关闭，最大 16）")
    ap.add_argument("--bypass-cn", choices=["on", "off"], default=None,
                    help="策略代理兜底：国内/内网目标就地直连、不经隧道；off 则全部走隧道（默认 on）")
    ap.add_argument("--geo-cn", choices=["on", "off"], default=None,
                    help="按目标 IP 归属补充判定国内站点（域名表未收录的长尾站）；"
                         "off 则只按域名表分流（默认 on）")
    ap.add_argument("--stall-retry", choices=["on", "off"], default=None,
                    help="首字节超时后换边缘 IP 重试一次（仅 TLS 握手阶段，默认 on）")
    ap.add_argument("--pipeline", choices=["on", "off"], default=None,
                    help="CONNECT 管线化：立即回 200 并行建隧道，省 1 个 RTT（默认 on）。"
                         "失败时只能硬关连接")
    ap.add_argument("--race-dial", choices=["off", "adaptive", "always"], default=None,
                    help="双路竞速拨号：同时向两个边缘 IP 建隧道，先通者胜。"
                         "adaptive=首次访问/失败率高时启用（默认）；always=每次（配额 ×2）")
    ap.add_argument("--exit", default=cfg.get("exit") or "",
                    help="二级出口：本地 SOCKS5/HTTP 代理，如 socks5://127.0.0.1:1080 或 "
                         "http://127.0.0.1:7890。境外目标优先走它（国内仍直连），"
                         "适用于免费 VPN 客户端；不可用时自动退回隧道")
    ap.add_argument("--exit-file", default="",
                    help="从文件读取二级出口清单（每行一个，如 _probe\\exits.txt 的输出），"
                         "与 --exit 等价但免去手抄；--exit 优先；文件变更后自动热重载")
    ap.add_argument("--exit-reload", type=float, default=None,
                    help="出口清单轮询间隔秒数（默认 30，0 表示关闭热重载）")
    ap.add_argument("--exit-hosts", default=cfg.get("exit_hosts") or "",
                    help="限定只有匹配的目标走二级出口（逗号分隔的子串，如 chatgpt.com,claude.ai）；"
                         "省略则全部境外目标都走，便于把免费 VPN 的流量额度用在关键站点")
    ap.add_argument("--env-proxy", choices=["auto", "on", "off"], default="auto",
                    help="桌面应用接入：为桌面应用/命令行写 HTTP(S)_PROXY 变量。"
                         "auto=跟随 config.json 的 env_proxy_on；on=总是写；off=不写。"
                         "退出时按备份还原")
    ap.add_argument("--pick", action="store_true",
                    help="与 --list-exits 连用：交互选择并把该出口写入 config.json 固定下来")
    ap.add_argument("--route-policy", choices=["legacy", "learned"], default=None,
                    help="路由策略。learned：默认直连 + 强制隧道名单 + 自动学习（推荐）；"
                         "legacy：旧行为（国内判定直连，其余走隧道）。回滚用 legacy")
    ap.add_argument("--strict-egress", choices=["on", "off"], default=None,
                    help="严格出口：禁止默认直连探测与隧道失败后的本机直连回落，"
                         "境外目标隧道失败直接返回 502（默认 off，不改变普通模式可用性）")
    ap.add_argument("--allow-lan-listen", action="store_true",
                    help="允许监听非回环地址（如 0.0.0.0）。默认拒绝：本代理没有访问认证，"
                         "非回环监听等于把出口借给整个网段")
    ap.add_argument("--strict-crypto", action="store_true",
                    help="要求加密隧道 + cryptography 原生 AES-GCM；"
                         "明文或纯 Python 后端时拒绝启动（默认只警告，不破坏现有部署）")
    ap.add_argument("--tcp-buffer-kb", type=int, default=None,
                    help="上游连接收发缓冲大小（KB），0 表示不改动系统默认。"
                         "高 RTT 长肥管道上放大缓冲可明显提升吞吐")
    args = ap.parse_args()

    global UPSTREAM, TOKEN, ACTIVE_IP, CIPHER
    global ACTIVE_COLO
    global AUTO_MODE, CANDIDATES, CFG_PREFER, CFG_PREFER_COLO, CFG_EXCLUDE, UPSTREAM_L2, L2_HOSTS, L2_DENY
    global PROXYIP_ON, PROXYIP_IGNORED, PROXYIP_SUPPORTED
    global MUX_ENABLED, UPSTREAM_MUX, MUX_CONNS
    global UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH, FIRST_BYTE_TIMEOUT, BYPASS_CN, GEO_CN
    global STALL_RETRY, POOL_SIZE, _POOL, _EXIT_FILE_RAW, _EXIT_RELOAD_INTERVAL
    global POLICY, _TCP_BUF_KB, STRICT_EGRESS, ALLOW_LAN_LISTEN
    global PIPELINE_CONNECT, RACE_DIAL, HEDGE_AFTER, LANDING_HEALTH_URL, LANDING_OFF
    global LANDING_MODE, LANDINGS, LANDING_LABELS, LANDING_PRIMARY
    global LANDING_KINDS, LANDING_KEEPALIVES, LANDING_PROFILES
    global _LISTEN_PORT, PROXY_ALLOW, PROXY_ALLOW_ON, _SELF_EXE

    # v1.0.1：访问控制（config.json 的 proxy_allow_on 开关 + proxy_allow 名单）
    _allow_entries = proxy_acl.parse_entries(cfg.get("proxy_allow"))
    PROXY_ALLOW_ON = bool(cfg.get("proxy_allow_on", False))
    PROXY_ALLOW = _allow_entries if (PROXY_ALLOW_ON and _allow_entries) else []
    _SELF_EXE = proxy_acl.self_exe_path()
    if PROXY_ALLOW:
        print(f"[proxy] 访问控制已启用（进程白名单 {len(PROXY_ALLOW)} 项）："
              f"{', '.join(PROXY_ALLOW)}（名单外进程连接本地代理将返回 403）",
              flush=True)
    elif PROXY_ALLOW_ON:
        print("[proxy] 访问控制开关已开启，但进程白名单为空 —— 暂不限制"
              "（请在 config.json 的 proxy_allow 中填写允许的程序）", flush=True)
    else:
        print("[proxy] 访问控制未开启（不限制客户端进程）", flush=True)

    # 严格出口模式：命令行 > config.json > 默认关闭（保持现有可用性）
    if args.strict_egress is None:
        STRICT_EGRESS = bool(cfg.get("strict_egress", False))
    else:
        STRICT_EGRESS = args.strict_egress == "on"

    ALLOW_LAN_LISTEN = bool(args.allow_lan_listen or cfg.get("allow_lan_listen", False))
    # v1.13.4（SEC-08）：尽早拦，不要等探完边缘 IP 才报错。
    # 本代理没有访问认证，非回环监听等于把出口借给整个网段且无法追溯是谁在用。
    _lh = args.listen.partition(":")[0]
    if _lh not in ("127.0.0.1", "localhost", "::1") and not ALLOW_LAN_LISTEN:
        print(f"[tunnel] 拒绝启动：监听 {args.listen} 会把无认证代理暴露给局域网。", flush=True)
        print("[tunnel]        确需共享出口请加 --allow-lan-listen，并用防火墙限制来源；"
              "日常请保持 127.0.0.1。", flush=True)
        raise SystemExit(2)

    UPSTREAM = args.upstream or ""
    if not UPSTREAM:
        print("[tunnel] 缺少落点地址。请先运行「EdgeCat-安装引导.bat」写入 config.json，"
              "或用 --upstream 指定。", flush=True)
        raise SystemExit(2)

    TOKEN = args.token or cfg.get("token") or ""
    if not TOKEN and os.path.exists(TOKEN_FILE):
        TOKEN = open(TOKEN_FILE, encoding="utf-8").read().strip()

    # ---- 隧道内部选路 v1.17：/direct 自动分流 ----
    # 旧版要求先配白名单才启用 /direct，理由是「没配就别白试一次」。现在改为默认启用，
    # 判据不看名单而看**目标是否 CF 托管**：落点存在的唯一理由是平台禁止 Worker
    # 连 CF 自有网段，那不是配置偏好，是硬限制。非 CF 站走 /direct 少一跳新加坡。
    # 关闭手段：config 的 "l2": "off"，或命令行 --no-l2。
    _l2_off = (str(cfg.get("l2") or "").strip().lower() in ("off", "false", "0", "no")
               or getattr(args, "no_l2", False))
    _l2_cfg = cfg.get("l2_hosts") or []
    if isinstance(_l2_cfg, str):
        _l2_cfg = [x for x in _l2_cfg.replace(";", ",").split(",")]
    L2_HOSTS = [str(x).strip().lower().lstrip("*.")
                for x in _l2_cfg if str(x).strip()]
    for item in (args.l2_host or "").replace(";", ",").split(","):
        h = item.strip().lower().lstrip("*.")
        if h and h not in L2_HOSTS:
            L2_HOSTS.append(h)
    _l2_deny_cfg = cfg.get("l2_deny") or []
    if isinstance(_l2_deny_cfg, str):
        _l2_deny_cfg = [x for x in _l2_deny_cfg.replace(";", ",").split(",")]
    L2_DENY = [str(x).strip().lower().lstrip("*.")
               for x in _l2_deny_cfg if str(x).strip()]
    # ---- v5：落点池与三策略 ----
    # 落点的健康地址可能有一个（老配置的 landing_health），也可能有一串（landings）。
    # 统一收进 LANDINGS：landings 在前（用户显式列出的顺序就是优先级），
    # 单值 landing_health 兜底放进去，去重。
    # v1.0.3：landings 的每一项可以是纯字符串（自动识别平台），也可以是
    # {"health","kind","label","keepalive"} —— 平台类型与保活覆盖逐项存进
    # LANDING_KINDS / LANDING_KEEPALIVES，与 LANDINGS 严格对齐。
    # 先全部清空：_load_config() 会被调用不止一次（如 --list-exits --pick），
    # 不清空会把上一轮的落点重复追加进去。
    LANDINGS.clear()
    LANDING_LABELS.clear()
    LANDING_KINDS.clear()
    LANDING_KEEPALIVES.clear()
    LANDING_PROFILES.clear()
    LANDING_OFF = False
    LANDING_HEALTH_URL = ""
    _raw_landings = cfg.get("landings")
    if isinstance(_raw_landings, list):
        for item in _raw_landings:
            ent = landing_providers.normalize_entry(item)
            if not ent:
                continue
            _u = ent["health"]
            if _u in LANDINGS:
                continue
            LANDINGS.append(_u)
            LANDING_LABELS.append(ent.get("label", ""))
            LANDING_KINDS.append(ent.get("kind", ""))
            LANDING_KEEPALIVES.append(ent.get("keepalive"))
    if "landing_health" in cfg:
        LANDING_HEALTH_URL = str(cfg.get("landing_health") or "").strip()
        if LANDING_HEALTH_URL and LANDING_HEALTH_URL not in LANDINGS:
            LANDINGS.append(LANDING_HEALTH_URL)
            LANDING_LABELS.append("")
            LANDING_KINDS.append("")
            LANDING_KEEPALIVES.append(None)
    if "landing_off" in cfg:
        LANDING_OFF = bool(cfg.get("landing_off"))
    if LANDING_OFF:
        LANDINGS.clear()            # 没有落点，就没有可保活的地址
        LANDING_LABELS.clear()
        LANDING_KINDS.clear()
        LANDING_KEEPALIVES.clear()
        LANDING_HEALTH_URL = ""
    else:
        LANDING_HEALTH_URL = LANDINGS[0] if LANDINGS else ""
    try:
        LANDING_PRIMARY = int(cfg.get("landing_primary") or 0)
    except (TypeError, ValueError):
        LANDING_PRIMARY = 0
    if LANDINGS:
        LANDING_PRIMARY = max(0, min(LANDING_PRIMARY, len(LANDINGS) - 1))
    _build_landing_profiles()       # 平台默认 + 用户覆盖 → 最终保活/唤醒策略

    # 三策略。老配置没有 landing_mode，按原语义推导，行为不变：
    #   只有落点 → landing；只有 proxy_ip → proxyip；两者都有 → auto（落点优先）
    _mode = str(cfg.get("landing_mode") or "").strip().lower()
    if _mode in ("landing", "proxyip", "auto"):
        LANDING_MODE = _mode
    elif not LANDINGS:
        LANDING_MODE = "proxyip" if cfg.get("proxy_ip") else "auto"
    elif cfg.get("proxy_ip"):
        LANDING_MODE = "auto"
    else:
        LANDING_MODE = "landing"
    if LANDING_MODE in ("landing", "auto") and not LANDINGS:
        # 说要走落点却没有落点：只能退到反代（否则 CF 站直接打不开）
        LANDING_MODE = "proxyip"

    # 只有上游是 Worker（路径 /tunnel2）才推导得出 /direct；自建落点不推导。
    # v1.21：公用反代开关必须**在推导之前**读出来 —— 入口 URL 就带着这个参数。
    # v1.22（2026-12-13 线上事故修正）：原注释写"有落点也照开，结果一定不比全绕
    # 落点差"，实测被推翻。落点是我们自己控制的出口（Render 新加坡 74.220.52.69，
    # OpenAI 接受），公用反代是别人的共享出口（HK 38.190.210.250 / 45.202.248.172，
    # chatgpt.com 直接 403「If you are using a VPN, try turning it off」）。
    # v5：这条规矩升级成「三策略」，由 LANDING_MODE 决定 CF 站点走哪条腿；
    # PROXYIP_ON 只保留「整条链路默认带 proxy=1」的老语义，即 proxyip 策略。
    _want_proxy = bool(cfg.get("proxy_ip"))
    PROXYIP_ON = (LANDING_MODE == "proxyip")
    PROXYIP_IGNORED = _want_proxy and bool(LANDINGS) and LANDING_MODE != "proxyip"
    UPSTREAM_L2 = "" if _l2_off else _derive_l2_upstream(UPSTREAM)

    # ---- 边缘 mux（v1.0.1 已退役）：Worker 不再提供 /direct?mux=1 ----
    # Worker 侧已删掉多路复用分支；这里固定关闭，旧配置里残留的 "mux": "auto"/"on"
    # 一律忽略，避免先去撞一个不存在的握手再降级。代码保留仅为兼容旧参数。
    _mux_off = True
    UPSTREAM_MUX = ""
    MUX_ENABLED = False
    # 条数：命令行 > config > 默认 2。设 1 即回到 v1.17.1 的单条行为。
    # 上限压到 4：再多每条都要一次握手与一次 Worker invoke，收益趋零。
    _mc = args.mux_conns if getattr(args, "mux_conns", None) is not None \
        else cfg.get("mux_conns")
    try:
        MUX_CONNS = max(1, min(4, int(_mc if _mc is not None else 2)))
    except (TypeError, ValueError):
        MUX_CONNS = 2

    # 路由策略：命令行 > config.json > 默认 learned
    policy_choice = (args.route_policy or cfg.get("route_policy") or "learned").strip().lower()
    if policy_choice == "learned":
        # v1.18：白名单配置来自 config.json 的 static_policy 段；
        # 缺省时 static_policy.load() 会装载内置默认表（AI/YouTube/百度/B站）。
        _sp_cfg = cfg.get("static_policy")
        if not isinstance(_sp_cfg, dict):
            _sp_cfg = {"enable": bool(cfg.get("static_policy_enable", True))}
        _sp = static_policy.load(_sp_cfg)
        if not _sp.enabled:
            # 传 False 而不是 None：None 在 RoutePolicy 里表示"未指定"，会被重新
            # 装载成默认表，等于 enable=false 失效（security-auditor P1-1）。
            print("[route] 白名单已按配置关闭（static_policy.enable=false）", flush=True)
            _sp = False
        # v1.20：学习表默认落在安装根的「路由表/学习表.txt」（用户可编辑）。
        # RoutePolicy 构造函数在 learn_txt=None 时自动探测该文件，找不到才
        # 回退 dist/client/route_learn.json（兼容重装/旧包）。
        POLICY = route_policy.RoutePolicy(
            HERE, enabled=True,
            ai_hosts=route_rules.FOREIGN_LLM,
            static=_sp,
            landing_ttl=cfg.get("landing_ttl"),
            learn_txt=cfg.get("learn_txt"),
        )
        # 退出时把未落盘的学习结果补写一次，避免最后几条学到的丢失
        atexit.register(lambda: POLICY.flush(force=True))
        # 用户改了「路由表」下的 txt 后无需重启：热重载循环在 main 里挂载
    else:
        POLICY = None

    # 上游缓冲：命令行 > config.json > 默认不改动
    _TCP_BUF_KB = args.tcp_buffer_kb if args.tcp_buffer_kb is not None \
        else int(cfg.get("tcp_buffer_kb") or 0)

    # 加密开关：命令行 > config.json > 按路径自动判断（/tunnel2 即加密）
    if args.encrypt is None:
        want_enc = cfg.get("encrypt")
        if want_enc is None:
            want_enc = urlsplit(UPSTREAM).path.rstrip("/").endswith("/tunnel2")
        else:
            want_enc = bool(want_enc)
    else:
        want_enc = args.encrypt == "on"

    if want_enc:
        if not TOKEN:
            print("[tunnel] 加密模式需要令牌，但未找到。请先配置令牌。", flush=True)
            raise SystemExit(2)
        CIPHER = aesgcm.make_cipher(TOKEN)

    # v1.13.3（审核意见 S02 / 3.1）：默认只警告，避免破坏现有明文/无原生库的部署；
    # --strict-crypto 或 TUNNEL_STRICT_CRYPTO=1 时改为「不满足就拒绝启动」。
    strict_crypto = args.strict_crypto or os.environ.get("TUNNEL_STRICT_CRYPTO") == "1"
    if strict_crypto:
        if not want_enc:
            print("[错误] 严格加密：当前为明文隧道，拒绝启动（--strict-crypto）。", flush=True)
            raise SystemExit(2)
        if aesgcm.BACKEND != "native":
            print("[错误] 严格加密：缺少 cryptography 原生 AES-GCM，"
                  "拒绝以纯 Python 后端运行。", flush=True)
            raise SystemExit(2)
    else:
        if not want_enc:
            print("[tunnel] 警告：当前为明文隧道，载荷未做应用层加密。", flush=True)
        if aesgcm.BACKEND != "native":
            print("[tunnel] 警告：纯 Python AES-GCM（慢约 2000 倍、非恒定时间实现）；"
                  "建议安装 cryptography 或启用 --strict-crypto。", flush=True)

    # 首字节看门狗：命令行 > config.json > 默认 8 秒
    # 从 12s 收紧到 8s：预算按 65%/35% 切给"首次"与"换边重试"，
    # 首次因此有 5.2s 拿首字节，比重试前的 7.8s 更早止损，
    # 又不至于像 4s 那样把首字节 3-4s 的正常站点掐断（已实测复现）。
    # 换边仍只在「零回程数据 + 仍处 TLS 握手期」时进行，POST 不会被重放。
    if args.first_byte_timeout is None:
        cfg_fbt = cfg.get("first_byte_timeout")
        FIRST_BYTE_TIMEOUT = 8.0 if cfg_fbt is None else max(0.0, float(cfg_fbt))
    else:
        FIRST_BYTE_TIMEOUT = max(0.0, args.first_byte_timeout)

    # 换边重试：命令行 > config.json > 默认开启
    if args.stall_retry is None:
        STALL_RETRY = bool(cfg.get("stall_retry", True))
    else:
        STALL_RETRY = args.stall_retry == "on"

    # 首字节对冲（v1.19.9 B）：config.json 的 hedge_after，缺省 2.5s，0 = 关闭
    if cfg.get("hedge_after") is not None:
        try:
            HEDGE_AFTER = max(0.0, float(cfg.get("hedge_after")))
        except (TypeError, ValueError):
            HEDGE_AFTER = 2.5

    # 预热池：命令行 > config.json > 默认 4；限制上限避免误配拖垮免费 Worker 配额
    raw_pool_size = args.pool_size if args.pool_size is not None else cfg.get("pool_size", 4)
    try:
        POOL_SIZE = max(0, min(16, int(raw_pool_size)))
    except (TypeError, ValueError):
        POOL_SIZE = 4

    # v1.18：CONNECT 管线化（省 1 RTT）。命令行 > config.json > 默认开启。
    if args.pipeline is None:
        PIPELINE_CONNECT = bool(cfg.get("pipeline", False))
    else:
        PIPELINE_CONNECT = args.pipeline == "on"

    # v1.18：双路竞速。命令行 > config.json > 默认 adaptive。
    raw_race = (args.race_dial or cfg.get("race_dial") or "adaptive").strip().lower()
    RACE_DIAL = raw_race if raw_race in ("off", "adaptive", "always") else "adaptive"

    raw_reload = args.exit_reload if args.exit_reload is not None else cfg.get("exit_reload", 30.0)
    try:
        _EXIT_RELOAD_INTERVAL = max(0.0, float(raw_reload))
    except (TypeError, ValueError):
        _EXIT_RELOAD_INTERVAL = 30.0

    # 代理范围：命令行 > config.json > 默认策略代理（国内直连）
    if args.bypass_cn is None:
        BYPASS_CN = bool(cfg.get("bypass_cn", True))
    else:
        BYPASS_CN = args.bypass_cn == "on"

    # IP 归属补充判定：命令行 > config.json > 默认开启
    if args.geo_cn is None:
        GEO_CN = bool(cfg.get("geo_cn", True))
    else:
        GEO_CN = args.geo_cn == "on"

    # 出口国家偏好：命令行 > config.json
    if args.prefer_country:
        prefer = [x.strip().upper() for x in args.prefer_country.split(",") if x.strip()]
    else:
        prefer = [x.strip().upper() for x in (cfg.get("prefer_country") or [])] or None
    prefer_colo = None
    exclude = None

    u = urlsplit(UPSTREAM)
    hostname = u.hostname or ""
    p = u.port or (443 if u.scheme == "wss" else 80)
    path = u.path or "/tunnel2"

    # ---- 出口列表模式：列出所有可用出口供用户挑选（不启动代理）----
    if args.list_exits:
        pool = [x.strip() for x in args.connect_ip.split(",") if x.strip()] if args.connect_ip else list(DEFAULT_IPS)
        if args.ip_file:
            # 用 _read_ip_file 而不是裸 open：清单里现在有注释行（默认整份都是注释），
            # 裸读会把 "# 由 ..." 当成候选 IP 去握手，结果一个都不通。
            try:
                _listed = _read_ip_file(args.ip_file)
            except Exception:
                _listed = []
            if _listed:
                pool = _listed
        print(f"[tunnel] 正在探测 {len(pool)} 个候选出口，约需 5-15 秒...", flush=True)
        rows = await cmd_list_exits(pool, hostname, p, path)
        print_exits(rows)
        if args.pick and rows:
            good = [r for r in rows if r[3]]
            if not good:
                print("[tunnel] 没有可用出口，无法固定。请检查网络后重试。", flush=True)
                raise SystemExit(1)
            print("  输入序号固定该出口（直接回车取消）：", end="", flush=True)
            try:
                raw = input().strip()
            except EOFError:
                raw = ""
            if raw.isdigit() and 1 <= int(raw) <= len(rows):
                ip, colo, country, ok, _ = rows[int(raw) - 1]
                if not ok:
                    print(f"[tunnel] {ip} 当前握手不通，仍写入配置（启动时会自动回退优选）。", flush=True)
                cfg2 = _load_config()
                cfg2["pinned_ip"] = ip
                cfg2["pinned_colo"] = colo
                cfg2["pinned_country"] = country
                _save_config(cfg2)
                _safe_remove(IP_CACHE_FILE)
                print(f"[tunnel] 已固定出口 {ip}（{colo}/{country}），下次启动生效。", flush=True)
        return

    # 候选 IP 优先级：命令行 > 文件 > 缓存 > 内置池
    # 落点本身就是 IP / localhost / 内网地址时（自建 VPS、本机测试），
    # 边缘 IP 优选毫无意义，且套用 Cloudflare 的 IP 池会连错地址。
    literal = _is_direct_host(hostname)
    candidates: list[str] = []
    if args.connect_ip:
        candidates = [x.strip() for x in args.connect_ip.split(",") if x.strip()]
    elif args.ip_file:
        # v1.19.7：--ip-file 语义由「完全替代候选池」改为「文件 IP 置顶 + 内置池兜底」。
        # 原实现只读文件（edges.txt 仅 7 条），导致内置 50 条候选池在常驻路径
        # （supervisor 传 --ip-file）下全部失效。文件仍可用于手工置顶运维指定的 IP。
        try:
            _file_ips = _read_ip_file(args.ip_file)
        except Exception:
            _file_ips = []
        if _file_ips:
            print(f"[tunnel] 边缘清单置顶 {len(_file_ips)} 条（仍参与评分，非钦定）",
                  flush=True)
        else:
            print(f"[tunnel] 边缘清单无置顶 IP：候选池 {len(DEFAULT_IPS)} 条"
                  f"全部由评分决定", flush=True)
        candidates = _file_ips + [ip for ip in DEFAULT_IPS if ip not in _file_ips]
    elif not literal and (args.auto_ip or cfg.get("auto_ip", True)):
        cached = None if args.no_cache else _load_cached_ip(prefer, hostname)
        if cached:
            candidates = [cached["ip"]] + DEFAULT_IPS
            print(f"[tunnel] 命中缓存 {cached['ip']}"
                  f"（{cached.get('colo') or '?'} / {cached.get('country') or '?'}）", flush=True)
        else:
            candidates = DEFAULT_IPS

    # 用户在「出口列表」里手动固定的出口优先于自动优选（除非显式 --no-cache 重选）
    # v1.13.5：落点是 IP 字面量（自建 VPS、本机测试）时必须忽略 pinned_ip。
    # 原实现少了 not literal 这一条，导致 config.json 里留着 Cloudflare 时代的
    # 固定出口时，客户端会先拿它去握 CF 边缘，失败后才打印"改用自动优选"并
    # 继续在 CF 池里挑——落点明明是 127.0.0.1，却被连到了别的地址。
    pinned = (cfg.get("pinned_ip") or "").strip()
    if pinned and not literal and not args.connect_ip and not args.no_cache:
        candidates = [pinned] + [ip for ip in (candidates or DEFAULT_IPS) if ip != pinned]

    # v1.19.2：是否需要把完整评分推迟到后台（见下方 bootstrap 分支）。
    # 放在 if 块外，因为 main() 后面要据此决定是否创建 _startup_score 任务。
    _defer_score = False
    # v1.23.1：/direct 能力是否已在监听之前同步探完（无落点配置专用，见下方 UPSTREAM_L2 段）
    _l2_done = False
    # 上次评分结果（时段缓存）只作为启动快速评分的第 9 个候选，见下方 ip_file 分支
    _cache_seed = ""
    _cache_row: dict | None = None
    if candidates:
        # 供运行期失效切换使用：多候选才具备换 IP 的能力
        AUTO_MODE = len(candidates) > 1
        CANDIDATES = list(candidates)
        CFG_PREFER = prefer
        CFG_PREFER_COLO = prefer_colo
        CFG_EXCLUDE = exclude
        UPSTREAM_HOST, UPSTREAM_PORT, UPSTREAM_PATH = hostname, p, path
        label = "、".join(prefer) if prefer else "不限"
        info = None
        # ---- v1.23.1（线上事故修正）：探测路径必须跟着「实际存在的腿」走 ----
        # 事故链（2026-12-13，向导第 6 步 20 站全不通）：新部署的 Worker 没有配自建落点，
        # `/tunnel2` 回 503 `relay path not configured`；边缘优选却拿 `/tunnel2` 做 WS
        # 握手判活 → 67 个候选全部「失败」→ 判成无可用边缘 → `/direct` 也失去边缘 IP，
        # 整条链路瘫痪（连百度都超时）。真正的腿（/direct + 公用反代）一直是好的。
        # 修法：先读一次 `GET /` 的自述，落点腿不存在就把探测路径切到 /direct。
        if not literal:
            _card = await _detect_relay_legs(candidates, p, hostname)
            if _card:
                _relay = _card.get("relay")
                # 只在 Worker **明确声明**「落点腿不存在」时才改路径。
                # 旧版脚本（v1.22 及以前）的自述里没有 relay 字段，那是"未知"而不是
                # "不存在"——把未知当成不存在，会把"旧 Worker + 自建落点"这种本来
                # 正常的配置误切到 /direct，等于把用户能用的装法改坏。
                _relay_known = isinstance(_relay, dict) and "tunnel" in _relay
                _relay_ok = bool((_relay or {}).get("tunnel")) if _relay_known else True
                try:
                    _pxy_n = int(_card.get("proxyip") or 0)
                except (TypeError, ValueError):
                    _pxy_n = 0
                PROXYIP_SUPPORTED = _pxy_n > 0
                if _relay_known and not _relay_ok:
                    _l2_up = _derive_l2_upstream(UPSTREAM, proxy=True, us=True)
                    if _l2_up:
                        _lu = urlsplit(_l2_up)
                        UPSTREAM_PATH = _lu.path + (f"?{_lu.query}" if _lu.query else "")
                        path = UPSTREAM_PATH
                        print(f"[tunnel] Worker 未配置自建落点（relay.tunnel=false），"
                              f"落点路径会回 503；边缘握手与建连改走 {UPSTREAM_PATH}"
                              f"（公用反代候选 {_pxy_n} 个，"
                              f"Worker {_card.get('version') or '?'}）", flush=True)
                    else:
                        print("[tunnel] ⚠ Worker 未配置自建落点，且上游不是 Worker 形态"
                              "（无法推导 /direct）—— 当前没有任何可用出口", flush=True)
            # ---- 落点已配置但不可用（如 Render 暂停）时，判活改走 /direct ----
            # 2026-12-24 线上事故：Worker 自述 relay.tunnel=true，但落点实例被平台暂停，
            # `/tunnel2` 的 WS 握手一律回 502；边缘优选却拿 `/tunnel2` 判活，于是 67 个
            # 候选全部「失败」→ ACTIVE_IP=None → 连 /direct 也只能回退被污染的系统 DNS，
            # 表现为「不走落点的也全断」。/direct 根本不经过落点，改用它判活即可。
            # 仅当主路径在前几个候选上握手全失败、而 /direct 握手成功时才切换，
            # 旧 Worker（无 /direct）或主路径正常时行为不变。
            if ACTIVE_IP is None and candidates and "/direct" not in path.split("?")[0]:
                _l2_up2 = _derive_l2_upstream(UPSTREAM, proxy=True, us=True)
                if _l2_up2:
                    _lu2 = urlsplit(_l2_up2)
                    _l2_probe = _lu2.path + (f"?{_lu2.query}" if _lu2.query else "")
                    _probe_ips = candidates[:8]
                    if _l2_probe and _l2_probe != path:
                        _main_ok = any(await asyncio.gather(
                            *[_probe_ip(ip, p, hostname, path, timeout=2.2)
                              for ip in _probe_ips],
                            return_exceptions=True))
                        if not _main_ok:
                            _l2_ok = any(await asyncio.gather(
                                *[_probe_ip(ip, p, hostname, _l2_probe, timeout=2.2)
                                  for ip in _probe_ips],
                                return_exceptions=True))
                            if _l2_ok:
                                _old_path = path
                                UPSTREAM_PATH = path = _l2_probe
                                print(f"[tunnel] 落点路径 {_old_path} 握手失败（落点可能已暂停"
                                      f"或不可达）；边缘判活改用 {path}"
                                      f"（/direct 不经过落点）", flush=True)

        # 固定出口先验证一次：通了就直接用，不通再走自动优选（不让一个坏 IP 卡死启动）
        if pinned and ACTIVE_IP is None and candidates[0] == pinned:
            if await _probe_ip(pinned, p, hostname, path):
                info = await _probe_info(pinned, p, hostname)
                ACTIVE_IP = pinned
                colo = str((info or {}).get("colo", "")).upper()
                print(f"[tunnel] 使用固定出口 {pinned}  ->  落地机房 {colo or '?'} / "
                      f"出口地区 {COLO_COUNTRY.get(colo, '?')}", flush=True)
            else:
                print(f"[tunnel] 固定出口 {pinned} 当前握手不通，改用自动优选", flush=True)
        # 显式 --connect-ip 才走"快速挑一个"：它是用户点名要用的一小组 IP
        # （出口列表里挑的、临时调试），只要握手通就应立刻生效，不值得为它多花 5 倍采样。
        if ACTIVE_IP is None and args.connect_ip:
            best_ip, best_info = await pick_ip_fast(
                hostname, p, path, candidates[:_EDGE_PROBE_K],
                timeout=_EDGE_PROBE_TIMEOUT, info_timeout=1.0, repeats=2)
            if best_ip is not None:
                ACTIVE_IP, info = best_ip, best_info
            else:
                # 并发测速全失败（边缘整体抖动）：退回顺序握手，给更宽松的上限。
                # 这条兜底不能删——它和「/cdn-cgi/trace 失败不等于不通」是同一个教训。
                for cand_ip in candidates:
                    if await _probe_ip(cand_ip, p, hostname, path):
                        ACTIVE_IP = cand_ip
                        info = await _probe_info(cand_ip, p, hostname)
                        break
            if ACTIVE_IP is not None:
                ms = (info or {}).get("_probe_ms")
                n = (info or {}).get("_probe_n")
                extra = f"，握手 {ms}ms（{n} 选 1）" if ms else ""
                print(f"[tunnel] 指定出口择优 {ACTIVE_IP}{extra}", flush=True)
            else:
                print("[tunnel] 指定出口全部握手失败，回退系统 DNS（可能因污染而不可用）", flush=True)
        # v1.19.0（去掉 pinned_ip 后的默认路径）：--ip-file 给的是"优选池"，不是"钦定 IP"。
        # 所以它必须走评分（机房软约束 + 抖动/丢包折算），而不是单轮取最小。
        #
        # v1.19.8：启动完全按评分来。时段缓存不再直接"钦定"启动出口，只作为
        # 第 9 个候选参与启动快速评分——TTL 只说明分数还算新，不说明它现在仍是
        # 抽样里最快的；直接采用会让日志长期显示同一个 IP，看起来像在硬编码置顶。
        elif ACTIVE_IP is None and args.ip_file:
            cached = None if args.no_cache else _load_cached_ip(prefer, hostname)
            if cached and cached.get("ip") and _ip_quality_bad(cached):
                # 上一条记录本身就是"坏里挑好"，不能因为它还在有效期内就继续用
                print(f"[tunnel] 缓存 {cached['ip']} 的质量不达标"
                      f"（p50 {(cached.get('p50') or 0):.0f}ms / 丢包 "
                      f"{round((cached.get('loss') or 0) * 100)}%），忽略并重新评分", flush=True)
                cached = None
            if cached and cached.get("ip"):
                _cache_seed = str(cached["ip"])
                _cache_row = cached
                print(f"[tunnel] 上次评分结果 {_cache_seed}"
                      f"（{cached.get('bucket_name') or '?'}桶，p50 "
                      f"{(cached.get('p50') or 0):.0f}ms）作为候选参与本次启动评分，"
                      f"不直接采用", flush=True)
        # v1.19.2：评分不再挡在端口前面（详见 _startup_score 的说明）。
        # v1.19.8：端口前这一步本身也改成评分（快速评分，2–4s），不再"谁先通就用谁"；
        # 完整池评分仍在后台跑，按「快 25% 以上才换」复核。代价是端口从 ~1s
        # 变成 ~2–4s 可用，换来的是"起来那一刻用的就是评分结果"。
        # v1.19.9.3：缓存足够新就直接起服务，把启动从 5–6s 压回 ~1s。
        # 依据是「这两个数字来自同一套评分」：缓存里的 ip/p50/score 是上次
        # 完整评分（50 条 × 5 采样）的结论，比这次只抽 12 条 × 2 采样的快速
        # 评分样本更大。所以"再测一遍"并没有提高结论质量，只是重付 4 秒握手。
        # 复核仍由后台全池评分负责（劣化则按既有规则热切换）。
        # 只在缓存年龄 < _CACHE_FAST_AGE 时走这条路。
        _cache_age = (time.time() - float((_cache_row or {}).get("ts") or 0)
                      if _cache_row else 1e9)
        if (ACTIVE_IP is None and AUTO_MODE
                and _cache_seed and _cache_age < _CACHE_FAST_AGE):
            ACTIVE_IP = _cache_seed
            ACTIVE_COLO = str((_cache_row or {}).get("colo") or "").upper()
            info = {
                "colo": ACTIVE_COLO,
                "_p50": (_cache_row or {}).get("p50"),
                "_score": (_cache_row or {}).get("score"),
                "_p90": (_cache_row or {}).get("p90"),
                "_loss": (_cache_row or {}).get("loss"),
                "_from_cache": True,
            }
            _defer_score = True
            print(f"[tunnel] 用 {_cache_age / 60:.0f} 分钟前的评分结果 {_cache_seed}"
                  f"（{(_cache_row or {}).get('bucket_name') or '?'}桶，p50 "
                  f"{((_cache_row or {}).get('p50') or 0):.0f}ms）直接起服务；"
                  f"全池评分转后台复核", flush=True)

        if ACTIVE_IP is None and AUTO_MODE:
            # v1.19.8：启动不再「谁先握手成功就用谁」，改为抽样快速评分。
            # 旧路径实际等价于钦定清单前 3 条，而这 3 条同属 104.16/13 一个网段，
            # 与「启动完全按评分来」相悖（前 8 条同段，2026-12-07 核对）。
            boot, boot_info = await _bootstrap_score(candidates, p, hostname, path,
                                                    seed=_cache_seed)
            if boot:
                ACTIVE_IP, info = boot, boot_info
                _defer_score = True
                print(f"[tunnel] 先用 {boot} 起服务（快速评分结果，全池尚未确认），"
                      f"完整池评分转后台，完成后按需热切换", flush=True)
            else:
                # 抽样恰好全落在抖动地址上：退回顺序握手。先有条链路，
                # 再谈最优——启动期没有服务比选错边缘严重得多。
                boot = await _bootstrap_probe(candidates[:_EDGE_PROBE_K], p, hostname, path)
                if boot:
                    ACTIVE_IP = boot
                    info = await _probe_info(boot, p, hostname)
                    _defer_score = True
                    print(f"[tunnel] 快速评分全失败，改用 {boot} 起服务（仅握手验证），"
                          f"完整评分转后台", flush=True)
        if ACTIVE_IP is None:
            print(f"[tunnel] 正在优选边缘 IP，候选 {len(candidates)} 个，目标地区 {label}..."
                  f"（每候选 {_IP_SCORE_REPEATS} 次采样）", flush=True)
            # v10：给这段加时间预算（见 _PRESELECT_BUDGET）。网络被阻断时它会
            # 一直失败到跑完所有候选，几十秒里端口不开、窗口里什么也点不动。
            try:
                ACTIVE_IP, info = await asyncio.wait_for(
                    pick_ip(hostname, p, path, candidates, prefer, exclude, prefer_colo),
                    timeout=_PRESELECT_BUDGET)
            except asyncio.TimeoutError:
                ACTIVE_IP, info = None, {}
                print(f"[tunnel] 全池评分超过 {_PRESELECT_BUDGET:.0f} 秒仍未选出边缘，"
                      f"先把端口绑上保证代理可用；选路由转后台继续（20s 起退避）",
                      flush=True)
            # 整池都在抖时，评分只能"矮子里拔将军"。这种结果可以接受（总比连不上强），
            # 但先复测一次：一次瞬时抖动不该决定接下来几小时的出口。
            if ACTIVE_IP is not None and _ip_quality_bad(info):
                print(f"[tunnel] 首选 {ACTIVE_IP} 质量偏低（p50 "
                      f"{((info or {}).get('_p50') or 0):.0f}ms / 丢包 "
                      f"{round(((info or {}).get('_loss') or 0) * 100)}%），1s 后复测一次",
                      flush=True)
                await asyncio.sleep(1.0)
                ip2, info2 = await pick_ip(hostname, p, path, candidates, prefer, exclude, prefer_colo)
                if ip2 is not None and not _ip_quality_bad(info2):
                    print(f"[tunnel] 复测后改选 {ip2}", flush=True)
                    ACTIVE_IP, info = ip2, info2
                else:
                    print("[tunnel] 复测仍偏低：接受当前结果，但不写入缓存", flush=True)
        if ACTIVE_IP:
            colo = (info or {}).get("colo") or "?"
            ACTIVE_COLO = str(colo).upper() if colo and colo != "?" else ""
            country = COLO_COUNTRY.get(str(colo).upper(), "?")
            if _defer_score:
                # 临时出口：不写缓存、不设基线——这两件事都必须等后台评分给出实测值。
                # 否则一次"只验过握手"的选择会被 TTL 固化 6 小时（v1.19.1 踩过同类坑）。
                print(f"[tunnel] 启动出口 {ACTIVE_IP}（{colo} / {country}），"
                      f"评分在后台进行（决策耗时 {_process_age():.1f}s）",
                      flush=True)
            else:
                # 质量闸门：坏结果不进缓存，否则一次抖动会被固化 6 小时
                _cached_written = False
                if _ip_quality_bad(info):
                    print("[tunnel] 本次结果质量不达标，不写入缓存（下次启动重新评分）", flush=True)
                else:
                    _save_cached_ip(ACTIVE_IP, info, prefer, hostname)
                    _cached_written = True
                # 把评分明细一并打印：出问题时能立刻判断是"选错了边缘"还是"目标慢"。
                # v1.19.0 起不再是单次耗时，而是 p50/p90/丢包三元组。
                p50 = (info or {}).get("_p50")
                reps = (info or {}).get("_repeats")
                if reps == 0:
                    # 缓存复用：分数是上一次实测的，本次只验证了握手。
                    # 必须如实标注，否则日志会让人以为"这一轮测过 p50"。
                    speed = (f"，缓存分数 p50 {p50:.0f}ms p90 {(info or {}).get('_p90', 0):.0f}ms "
                             f"丢包 {round(((info or {}).get('_loss') or 0) * 100)}%（本次仅验证握手）")
                elif p50 is not None:
                    speed = (f"，p50 {p50:.0f}ms p90 {(info or {}).get('_p90', 0):.0f}ms "
                             f"丢包 {round(((info or {}).get('_loss') or 0) * 100)}%"
                             f"（同档 {(info or {}).get('_probe_n')} 选 1，"
                             f"每项 {(info or {}).get('_repeats')} 次）")
                else:
                    ms = (info or {}).get("_probe_ms")
                    n = (info or {}).get("_probe_n")
                    speed = f"，握手 {ms}ms（同档 {n} 选 1）" if ms else ""
                print(f"[tunnel] 已选定 {ACTIVE_IP}  ->  落地机房 {colo} / 出口地区 {country}"
                      f"{speed}（决策耗时 {_process_age():.1f}s）",
                      flush=True)
                # 记录基线 p50：后台复测的劣化比值以它为分子
                if p50 is not None:
                    _IP_BASE_P50[ACTIVE_IP] = float(p50)
                bucket = _hour_bucket_name(_hour_bucket())
                if _cached_written:
                    print(f"[tunnel] 优选结果已写入缓存（时段：{bucket}，"
                          f"{_IP_CACHE_TTL / 3600:.0f}h 内同段内复用）", flush=True)
                # 目标地区与实际落地不一致时明确告知，避免"选 JP 却给了 US"的静默回退
                if prefer and country not in prefer:
                    wanted = "、".join(prefer)
                    print(f"[tunnel] 注意：目标地区 {wanted}，但内置边缘 IP 池里没有该地区的可用节点，"
                          f"已回退到 {country}。如需指定地区，请用「列出可用出口」挑选具体 IP。", flush=True)
        else:
            print("[tunnel] 全部候选 IP 失败，回退系统 DNS（可能因污染而不可用）", flush=True)

    # 二级出口（可选）：把本地 VPN 开的 SOCKS5/HTTP 端口接成境外目标的兜底通道。
    # 隧道失败后尝试走它，仍不可用则按严格出口/拒绝策略决定是否回落本机直连。
    # 出口清单也可从文件读（配合 _probe/refresh_exits.py 的输出，免去手抄）
    exit_from_file = bool(not args.exit and args.exit_file)
    if exit_from_file:
        try:
            args.exit = read_exit_file(args.exit_file)
            _EXIT_FILE_RAW = args.exit
        except OSError as exc:
            print(f"[tunnel] 读不了出口清单 {args.exit_file} -> {exc}", flush=True)

    if exit_from_file:
        set_exit_hosts(args.exit_hosts)
    if args.exit:
        if parse_exit(args.exit):
            set_exit_hosts(args.exit_hosts)
            scope = "、".join(_EXIT_HOSTS) if _EXIT_HOSTS else "全部境外目标"
            print(f"[tunnel] 二级出口 {EXIT_URL}  范围 {scope}"
                  f"（隧道失败后启用）", flush=True)

    host, _, port_s = args.listen.partition(":")
    listen_port = int(port_s or 18888)
    _LISTEN_PORT = listen_port          # v1.0.1：PAC 端点生成 PROXY 行用
    # v1.13.3：非回环监听会把本地代理暴露给局域网，而本代理没有访问认证。
    # 不禁止（确有共享出口的合法用途），但必须显著告警。
    # v1.13.4（SEC-08）：本代理没有任何访问认证。旧版对非回环监听只告警不拦，
    # 理由是"确有共享出口的用途"——但在没有认证手段的前提下，"共享"等于"敞开"：
    # 同一局域网内任何人都能把流量借道到境外，且事后无法追溯是谁用的。
    # 改为 fail-closed：必须显式 --allow-lan-listen 才允许非回环监听。
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"[tunnel] 警告：已按 --allow-lan-listen 向 {host}:{listen_port} 开放，"
              f"当前没有访问认证，请自行限制来源。", flush=True)
    if STRICT_EGRESS:
        print("[tunnel] 严格出口模式已开启：禁止默认直连探测与隧道失败后的本机直连回落。",
              flush=True)
    _POOL = WarmTunnelPool(POOL_SIZE, lambda: open_ws(_pool_upstream()))
    if POOL_SIZE > 0:
        _POOL.start()
        # 空闲阈值按常量输出：v1.19.9.1 已把 _ADAPT_IDLE 从 30s 改到 300s，
        # 文案写死会误导人以为"翻页第二下还要重建"，别再硬编码。
        print(f"[tunnel] 连接池上限 {POOL_SIZE} 条，按实际并发自适应"
              f"（启动预热 1 条，空闲 {WarmTunnelPool._ADAPT_IDLE:g}s 停止预热；"
              f"--pool-size 0 可关闭）", flush=True)
    else:
        print("[tunnel] 连接池预热 已关闭", flush=True)
    print(f"[tunnel] 落点 {UPSTREAM}  令牌 {'已加载' if TOKEN else '未设置'}", flush=True)
    if UPSTREAM_L2:
        # 支持与否交给探测。这里只播报"准备探测"，避免旧 Worker 下先报"已启用"再打自己脸。
        print("[tunnel] 正在探测 Worker 的 /direct 自连入口 …", flush=True)
        # ---- v1.23.1：无落点时 /direct 是唯一出口，必须**接客之前**确认 ----
        # 向导第 6 步在端口就绪后立刻连测 20 个站点。后台探测若还没回来，
        # L2_SUPPORTED 仍为 False，这些请求会被判成「走落点」→ 拨一条回 503 的入口
        # → 全部超时（实测 20/20 失败，平均 2.06s）。同步探一次只需约 0.3s，
        # 换来的是"端口一开就能用"，比省这 0.3s 重要得多。
        if not LANDINGS or LANDING_OFF or PROXYIP_ON:
            await _l2_probe_and_report()
            _l2_done = True
    if MUX_ENABLED:
        print(f"[tunnel] mux 已启用：{MUX_CONNS} 条 WS 承载多条流（按域名哈希分槽，"
              f"同站连接复用同一条），{UPSTREAM_MUX}；连续 3 次失败自动退回单流",
              flush=True)
    print(f"[tunnel] 应用层加密 {'AES-128-GCM 已启用' if CIPHER else '未启用（明文，域名对中间人可见）'}", flush=True)
    if CIPHER is not None:
        # native=OpenSSL AES-NI（约 3 GB/s），python=纯 Python 回退（约 0.8 MB/s）
        print(f"[tunnel] 加密后端 {aesgcm.BACKEND}"
              f"{'' if aesgcm.BACKEND == 'native' else '（未装 cryptography，性能受限）'}", flush=True)
    print(f"[tunnel] 代理范围  {'策略代理（国内/内网直连，其余走隧道）' if BYPASS_CN else '全局代理（全部走隧道）'}", flush=True)
    if FIRST_BYTE_TIMEOUT > 0:
        retry_note = "，超时换边缘重试一次" if STALL_RETRY else "，超时直接断开"
        print(f"[tunnel] 首字节看门狗 {FIRST_BYTE_TIMEOUT:g}s{retry_note}"
              f"（已知可用主域按 {_HOST_BUDGET_FAST:g}s 计）", flush=True)
        if HEDGE_AFTER > 0:
            print(f"[tunnel] 首字节对冲 {HEDGE_AFTER:g}s（零回程时并行开第二条抢首字节）",
                  flush=True)
    else:
        print("[tunnel] 首字节看门狗 已关闭（--first-byte-timeout 0）", flush=True)
    # ---- 运行模式回显 ----
    print("[tunnel] 运行模式  普通（国内直连 / 境外走隧道 / 隧道失败回落本机直连）", flush=True)

    # 路由策略回显：让「这次走的是哪条路」可被直接读到，不靠猜
    if POLICY is not None and POLICY.enabled:
        print(f"[tunnel] 路由策略  {POLICY.stats()}", flush=True)
    else:
        print("[tunnel] 路由策略  旧行为（按国内/境外判定分流，--route-policy learned 可切换）", flush=True)

    # v1.0.2：桌面应用接入的正式开关在 config.json（env_proxy_on，界面在
    # 「访问控制 → 桌面应用接入」）。auto 时以配置为准，命令行 on/off 可强制覆盖。
    _env_choice = args.env_proxy
    if _env_choice == "auto":
        _env_choice = "on" if cfg.get("env_proxy_on") else "off"
    _set_env_proxy_choice(_env_choice, quiet_off=(args.env_proxy == "auto"),
                          force=(args.env_proxy == "on"))
    # 兜底：正常退出/未捕获异常/Ctrl+C 时撤销系统代理。监听循环里已经按
    # 状态同步过（正常路径不会走到这里），这层只防"退出路径绕过监听循环"。
    # release 内部会校验"当前是否指向本端口"，多实例不会互踩。
    proxy_lifecycle.register_release(listen_port)

    if exit_from_file and _EXIT_RELOAD_INTERVAL > 0:
        print(f"[tunnel] 出口清单热重载 每 {_EXIT_RELOAD_INTERVAL:g}s 检查 {args.exit_file}",
              flush=True)
    if args.ip_file:
        print(f"[tunnel] 边缘清单热重载 每 5s 检查 {args.ip_file}（巡检更新后无需重启）",
              flush=True)

    print("[tunnel] 浏览器/curl 指向上面的本地代理即可，Ctrl+C 退出", flush=True)
    reload_task = None
    edges_task = None
    listen_task = None
    l2_task = None
    recheck_task = None
    score_task = None
    reselect_task = None
    keepalive_task = None
    route_tables_task = None
    traffic_task = None
    stop = asyncio.Event()
    if exit_from_file and _EXIT_RELOAD_INTERVAL > 0:
        reload_task = asyncio.create_task(
            _exit_reload_loop(args.exit_file, _EXIT_RELOAD_INTERVAL))
    if args.ip_file:
        # 巡检更新 edges.txt 后自动生效，不必重启；间隔取 5s——巡检是每日一次，
        # 更密没有意义，但人工改完清单时希望能立刻看到效果。
        edges_task = asyncio.create_task(_edges_reload_loop(args.ip_file, 5.0))
    try:
        listen_task = asyncio.create_task(
            _listen_forever(handle, host, listen_port, stop))
        if _defer_score:
            # 端口已经起来了才评分：评分要抢握手，不该挡在首屏前面。
            # 它跑完会自己热切换（同一套 _reset_tunnel_pool 逻辑），失败只打日志。
            score_task = asyncio.create_task(_startup_score())
        if AUTO_MODE and not ACTIVE_IP:
            # v1.19.9.6：启动优选零结果 = 没有任何可用边缘，回退系统 DNS 在这类网络下
            # （域名被污染）等于永久无隧道。必须有后台重选，否则只能人工重启。
            print("[tunnel] 无可用边缘：转入后台自动重选（20s 起，退避至 120s）", flush=True)
            reselect_task = asyncio.create_task(_edge_reselect_loop())
        if UPSTREAM_L2 and not _l2_done:
            # 有落点的常规配置仍在监听后探测：开机瞬间浏览器可能已经在发请求，
            # 一个可选优化不该挡在首屏前面。无落点配置已在监听前同步探完（_l2_done）。
            l2_task = asyncio.create_task(_l2_probe_and_report())
        if UPSTREAM_L2 and not L2_SUPPORTED and (not LANDINGS or LANDING_OFF or PROXYIP_ON):
            # 无落点配置下探不通 = 整条链路没有出口。后台自愈，别让用户重启软件。
            l2_recover_task = asyncio.create_task(_l2_recover_loop())
        # v1.19.0（P0-2）：低频后台复测。只在空闲时跑，劣化超过 40% 才换边。
        # 放在监听启动之后：它不该影响首屏，也不该在启动阶段抢握手。
        if AUTO_MODE and ACTIVE_IP:
            recheck_task = asyncio.create_task(_ip_recheck_loop())
        # v1.19.9.1：落点保活。Render 免费实例 15 分钟闲置即休眠，唤醒 21–40s，
        # 而 CF 网段目标无法降级自连 → 只能不让它睡。放在监听之后就绪，不挡首屏。
        if LANDINGS:
            keepalive_task = asyncio.create_task(_landing_keepalive_loop())
            # v1.0.3：各落点按自己的平台策略保活，日志逐项写清（平台 / 间隔 / 唤醒方式）
            if len(LANDING_PROFILES) != len(LANDINGS):
                _build_landing_profiles()
            print(f"[tunnel] 落点保活已启动（{len(LANDINGS)} 个落点，按平台策略各自调度）：",
                  flush=True)
            for _i, _pf in enumerate(LANDING_PROFILES):
                _lab = (LANDING_LABELS[_i] if _i < len(LANDING_LABELS) else "") or _pf["short"]
                _wake = {"http": "请求自动唤醒", "manual": "需手动启动",
                         "quota": "按额度运行", "none": "常驻"}.get(_pf.get("wake"), "常驻")
                print(f"[tunnel]   落点 #{_i + 1} [{_lab}] 保活每 "
                      f"{_pf['keepalive']:g}s · 唤醒：{_wake} · {_pf['policy']}",
                      flush=True)
        # v1.20：用户可编辑的白名单.txt / 学习表.txt 热重载（改完 3 秒生效）
        if POLICY is not None and POLICY.enabled:
            route_tables_task = asyncio.create_task(_route_tables_reload_loop())
            print("[tunnel] 路由表热重载 每 3s 检查 路由表/*.txt（改完无需重启）",
                  flush=True)
        # v1.21：实时流量采样。每秒一次差分 + 覆盖写一个小 JSON，供界面画曲线。
        # 落盘走线程池，不占事件循环；写失败只丢一帧，不影响转发。
        if ecat_traffic is not None:
            traffic_task = asyncio.create_task(
                ecat_traffic.Sampler(active=lambda: _ACTIVE_REQ,
                                     latency=_METRICS.live_p50_ms).run())
        await listen_task
    finally:
        stop.set()
        if listen_task is not None and not listen_task.done():
            listen_task.cancel()
        if listen_task is not None:
            await asyncio.gather(listen_task, return_exceptions=True)
        for t in (reload_task, edges_task, l2_task, recheck_task, score_task,
                  reselect_task, keepalive_task, route_tables_task, traffic_task):
            if t is not None:
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        if _POOL is not None:
            await _POOL.close()


if __name__ == "__main__":
    # Windows 默认 Proactor 在网卡/网络名抖动时 accept 会抛 WinError 64，
    # 并静默关闭监听 socket（进程仍在但端口无人监听）。本客户端只用 TCP 流，
    # Selector 事件循环即可覆盖全部能力且没有该缺陷；_listen_forever 再兜底重建。
    if _sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception:
            pass
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[tunnel] 已退出")
