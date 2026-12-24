# -*- coding: utf-8 -*-
"""静态白名单策略层（v1.18）—— 优先级高于学习表与 l2_hosts

为什么需要这一层
----------------
v1.17 的路由结论有两个来源：手工白名单（l2_hosts）与自动学习表
（route_learn.json）。两者都是「被动」的：

  · 学习表只知道「上次试过什么成不成功」，它不认识业务语义。一旦某次抖动
    把 googlevideo.com 学进 landing，YouTube 就会长期被压到落点上——v1.17.7
    之前的「视频只有 90 KB/s」正是这么来的，而且它**不会自愈**。
  · l2_hosts 能强制 /direct，但语义只有「自连」，无法表达「必须走落点」
    或「必须直连」这两种相反的强制。

因此这里另立一张**声明式**表：域名 → 动作，四个动作互斥且含义完整：

    direct   强制直连（国内站：百度、B 站）—— 绝不进隧道，不烧 Worker 配额
    tunnel   强制隧道，内部择优（/direct 优先，目标是 CF 站才落点）
    landing  强制隧道 + 强制落点（海外 AI：出口 IP 归属决定「能不能用」）
    edge     强制隧道 + 强制 /direct（Worker 直连目标，省掉落点那一跳）

与学习表的关系（这是本次改造的核心）
------------------------------------
命中本表的域名**不参与学习**：既不写入 tunnel/direct 表，也不写入
edge/landing 表。理由是学习表是「观测结论」，静态表是「设计意图」；
两者同时生效时，观测结论必须让位。否则会出现「改了白名单但行为不变」，
用户无法解释，也无法回滚。

匹配规则
--------
1. 按标签边界匹配（h == d 或 h.endswith("." + d)），与 route_policy 一致，
   避免 "ai.com" 命中 "openai.com" 这类反例。
2. 命中多条时取**最具体**的一条：先比 prio（大者优先），再比域名标签数
   （多者优先），最后比声明顺序（靠前者优先）。于是
   gemini.google.com（landing）能赢过 google.com（tunnel），
   generativelanguage.googleapis.com（landing）能赢过 googleapis.com。
3. 不做 IP 字面量判定：IP 目标没有域名语义，交给上层按地域处理。

配置覆盖
--------
config.json 里的 "static_policy" 支持三种写法，按需混用：

    "static_policy": {
      "enable": true,
      "rules":   [{"domain": "example.com", "action": "tunnel", "prio": 300}],
      "disable": ["google-analytics.com"]
    }

· rules   追加/覆盖规则（同域名同 prio 时覆盖内置）
· disable 屏蔽内置规则（域名精确匹配，用于「某个站我不想强制」）
"""

from __future__ import annotations

import re
from pathlib import Path

# v1.20：用户可编辑的白名单文件（安装根目录「路由表/白名单.txt」）。
# 文件存在即为权威来源，替代内置 _DEFAULT_RULES；不存在时用内置表（兼容重装）。
_WHITE_TXT = "白名单.txt"


def default_txt_path() -> Path | None:
    """安装根目录下的白名单文件；失败返回 None"""
    try:
        return Path(__file__).resolve().parents[2] / "路由表" / _WHITE_TXT
    except Exception:
        return None


def parse_white_txt(path) -> list[tuple[str, str, int]] | None:
    """解析纯文本白名单。每行 `域名 动作 [优先级]`，# 开头为注释。

    返回 None 表示文件不可用（调用方回退内置表）。非法行跳过并留痕，
    不因为一条写错就让整个白名单失效。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception as exc:
        print(f"[route] 白名单文件读取失败，回退内置表：{type(exc).__name__}", flush=True)
        return None
    rules: list[tuple[str, str, int]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) < 2:
            print(f"[route] 白名单行被忽略（字段不足）：{s!r}", flush=True)
            continue
        d, act = _norm(parts[0]), parts[1].strip().lower()
        if not valid_domain(d):
            print(f"[route] 白名单行被忽略（域名不合法）：{s!r}", flush=True)
            continue
        if act not in ACTIONS:
            print(f"[route] 白名单行被忽略（动作不合法）：{s!r}", flush=True)
            continue
        try:
            prio = int(parts[2]) if len(parts) >= 3 else 300
        except (TypeError, ValueError):
            prio = 300
        rules.append((d, act, max(0, min(1000, prio))))
    return rules

# ---- 动作常量 ----
DIRECT = "direct"
TUNNEL = "tunnel"
LANDING = "landing"
EDGE = "edge"

ACTIONS = (DIRECT, TUNNEL, LANDING, EDGE)

# 动作语义说明（日志与文档共用，避免两处措辞不一致）
ACTION_DESC = {
    DIRECT: "强制直连",
    TUNNEL: "强制隧道(内部择优)",
    LANDING: "强制隧道+落点",
    EDGE: "强制隧道+/direct",
}

# ---- 内置规则 ----
# 字段：(域名, 动作, 优先级)
# 优先级说明：300 = 业务硬需求（AI 出口归属、国内站政策）
#             200 = 用户显式指定（YouTube / Google 走隧道）
#             100 = 兜底补充
_DEFAULT_RULES = (
    # ======== 海外 AI：必须走落点（非 CF 出口 IP） ========
    # 判据：目标按 IP 归属国 / ASN 封禁，CF 边缘的出网段一律无效。
    # 走落点 = 落点所在机房（Render / HF）的出口 IP，地区由落点决定。
    ("chatgpt.com", LANDING, 300),
    ("openai.com", LANDING, 300),
    ("oaistatic.com", LANDING, 300),
    ("oaiusercontent.com", LANDING, 300),
    ("anthropic.com", LANDING, 300),
    ("claude.ai", LANDING, 300),
    ("claude.com", LANDING, 300),
    # Google 的 AI 入口：比 google.com 更具体，因此能覆盖下面的 Google 隧道规则
    ("gemini.google.com", LANDING, 320),
    ("aistudio.google.com", LANDING, 320),
    ("makersuite.google.com", LANDING, 320),
    ("ai.google.dev", LANDING, 320),
    ("deepmind.google", LANDING, 320),
    ("generativelanguage.googleapis.com", LANDING, 340),
    ("aiplatform.googleapis.com", LANDING, 340),
    ("vertexai.googleapis.com", LANDING, 340),
    # 聚合 / 推理平台
    ("openrouter.ai", LANDING, 300),
    ("groq.com", LANDING, 300),
    ("mistral.ai", LANDING, 300),
    ("cohere.com", LANDING, 300),
    ("cohere.ai", LANDING, 300),
    ("perplexity.ai", LANDING, 300),
    ("x.ai", LANDING, 300),
    ("poe.com", LANDING, 300),
    ("together.ai", LANDING, 300),
    ("together.xyz", LANDING, 300),
    ("fireworks.ai", LANDING, 300),
    ("replicate.com", LANDING, 300),
    ("deepinfra.com", LANDING, 300),
    ("cerebras.ai", LANDING, 300),
    ("sambanova.ai", LANDING, 300),
    ("baseten.co", LANDING, 300),
    ("novita.ai", LANDING, 300),
    ("hyperbolic.xyz", LANDING, 300),
    ("lambda.ai", LANDING, 300),
    ("lambdalabs.com", LANDING, 300),
    ("modal.com", LANDING, 300),
    ("ollama.com", LANDING, 300),

    # ======== YouTube / Google：强制走加密隧道 ========
    # 这里选 tunnel 而不是 landing，是实测决定的：
    # 落点只有一条 render 出口，YouTube 的码流经它会退到 90 KB/s；
    # /direct 是 Worker 直接出站，实测 858-2048 KB/s。
    # "加密"由 wss（TLS 1.3）承担，传输段全程加密；目标段是标准代理语义。
    ("youtube.com", TUNNEL, 200),
    ("youtu.be", TUNNEL, 200),
    ("ytimg.com", TUNNEL, 200),
    ("youtube-nocookie.com", TUNNEL, 200),
    ("googlevideo.com", TUNNEL, 200),
    ("ggpht.com", TUNNEL, 200),
    ("yt3.ggpht.com", TUNNEL, 220),
    ("google.com", TUNNEL, 200),
    ("google.com.hk", TUNNEL, 200),
    ("google.co.jp", TUNNEL, 200),
    ("google.com.tw", TUNNEL, 200),
    ("googleapis.com", TUNNEL, 200),
    ("gstatic.com", TUNNEL, 200),
    ("gstaticcnapps.com", TUNNEL, 200),
    ("googleusercontent.com", TUNNEL, 200),
    ("gmail.com", TUNNEL, 200),
    ("withgoogle.com", TUNNEL, 200),
    ("googlemail.com", TUNNEL, 200),
    ("recaptcha.net", TUNNEL, 200),

    # ======== 国内站：强制直连 ========
    # 判据：服务端主体在境内。走隧道只会更慢，且白烧 Worker 配额；
    # 走落点更糟——境外 IP 访问国内站可能触发风控或验证码。
    ("baidu.com", DIRECT, 300),
    ("baidupcs.com", DIRECT, 300),
    ("bdstatic.com", DIRECT, 300),
    ("bdimg.com", DIRECT, 300),
    ("baidubce.com", DIRECT, 300),
    ("bilibili.com", DIRECT, 300),
    ("biliapi.net", DIRECT, 300),
    ("biliapi.com", DIRECT, 300),
    ("biliimg.com", DIRECT, 300),
    ("hdslb.com", DIRECT, 300),
    ("bilivideo.com", DIRECT, 300),
    ("bilivideo.cn", DIRECT, 300),
    ("acgvideo.com", DIRECT, 300),
    ("b23.tv", DIRECT, 300),
    ("bilibili.tv", DIRECT, 300),
    ("biligame.com", DIRECT, 300),
    ("bstarstatic.com", DIRECT, 300),
    ("szbdyd.com", DIRECT, 300),
    ("bcebos.com", DIRECT, 300),
    ("baiducontent.com", DIRECT, 300),
    ("bdurl.net", DIRECT, 300),
)


_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def valid_domain(s: str) -> bool:
    """白名单条目校验：只接受纯域名。

    为什么必须校验：`{"domain": "com", "action": "tunnel"}` 这一条会让整片 .com
    改判隧道——既打掉「国内站直连」,也打掉「AI 走落点」，属于单条配置翻转全局。
    `"https://x/y"`、`"*.qq.com"` 则永远匹配不到，属静默失效。两者都只该被拒绝。
    """
    if not s or len(s) > 253:
        return False
    if any(c in s for c in ("*", "/", ":", " ", "\\", "\t", "\r", "\n", "?")):
        return False
    parts = s.split(".")
    if len(parts) < 2:                 # 单段（com / localhost）一律不收
        return False
    if not all(_DOMAIN_LABEL.fullmatch(p) for p in parts):
        return False
    if parts[-1].isdigit():            # 尾段纯数字：IPv4 或畸形
        return False
    return True


def _norm(d: str) -> str:
    return (d or "").strip().lower().rstrip(".")


def _labels(d: str) -> int:
    return d.count(".") + 1 if d else 0


# Vertex AI 的区域端点形如 us-central1-aiplatform.googleapis.com，
# 不以后缀 `aiplatform.googleapis.com` 结尾，普通规则匹配不到，
# 会被 googleapis.com(tunnel) 吞掉——而它们是真正要按出口归属判定的调用入口。
_REGION_AI_SUFFIX = ("-aiplatform.googleapis.com", "-vertexai.googleapis.com")


class StaticPolicy:
    """声明式白名单。命中即返回动作，未命中返回空串（交给下一层）。"""

    __slots__ = ("enabled", "rules", "_by_domain", "_hits", "source")

    def __init__(self, cfg: dict | None = None, txt_path=None) -> None:
        c = cfg or {}
        self.enabled = bool(c.get("enable", True))
        # rules: [{"domain","action","prio"}]
        merged: dict[str, tuple[str, int, int]] = {}
        order = 0
        # v1.20：用户可编辑文件优先——存在即以它为准，内置表只在无文件时兜底。
        # 这样用户「把学习表固化进白名单、再清理学习表」的维护流程才有单一真相源。
        source = txt_path if txt_path is not None else c.get("file")
        if source is None:
            source = default_txt_path()
        txt_rules = parse_white_txt(source) if source is not None else None
        self.source = str(source) if txt_rules is not None else "builtin"
        base_rules = txt_rules if txt_rules is not None else _DEFAULT_RULES
        if txt_rules is not None:
            print(f"[route] 白名单来自用户文件：{source}（{len(txt_rules)} 条）", flush=True)
        for dom, act, prio in base_rules:
            d = _norm(dom)
            if act not in ACTIONS or not d:
                continue
            merged[d] = (act, int(prio), order)
            order += 1

        raw_disable = c.get("disable") or []
        if not isinstance(raw_disable, (list, tuple, set)):
            print(f"[route] static_policy.disable 应为数组，已忽略：{type(raw_disable).__name__}",
                  flush=True)
            raw_disable = []
        disabled = {_norm(x) for x in raw_disable if isinstance(x, str) and _norm(x)}
        for d in disabled:
            merged.pop(d, None)

        raw_rules = c.get("rules") or []
        if not isinstance(raw_rules, (list, tuple)):
            print("[route] static_policy.rules 应为数组，已忽略", flush=True)
            raw_rules = []
        for item in raw_rules:
            if not isinstance(item, dict):
                continue
            d = _norm(str(item.get("domain") or ""))
            act = str(item.get("action") or "").strip().lower()
            # 非法条目必须拒绝并留痕：静默失效会让用户以为规则生效了
            if not valid_domain(d):
                print(f"[route] 白名单规则被忽略（域名不合法）：{d or item!r}", flush=True)
                continue
            if act not in ACTIONS:
                print(f"[route] 白名单规则被忽略（动作不合法）：{d} -> {act or '(空)'}", flush=True)
                continue
            try:
                prio = int(item.get("prio", 300))
            except (TypeError, ValueError):
                prio = 300
            prio = max(0, min(1000, prio))
            merged[d] = (act, prio, order)
            order += 1

        # 排序一次，匹配时顺序扫描即可命中「最具体」：
        # prio 降序 > 标签数降序 > 声明序升序
        self.rules = sorted(
            ((d, a, p, o) for d, (a, p, o) in merged.items()),
            key=lambda x: (-x[2], -_labels(x[0]), x[3]),
        )
        self._by_domain = {r[0]: r for r in self.rules}
        # 命中统计：给 selfcheck / 诊断用，不落盘
        self._hits: dict[str, int] = {}

    # ---------------- 匹配 ----------------
    def match(self, host: str):
        """返回 (action, domain, prio) 或 ("", "", 0)"""
        if not self.enabled:
            return "", "", 0
        h = _norm(host)
        if not h or h.replace(".", "").isdigit() or h.startswith("["):
            return "", "", 0
        # Vertex 区域端点必须**先于**规则表判定：
        # us-central1-aiplatform.googleapis.com 同时也以 googleapis.com 结尾，
        # 若先扫规则表就会命中 googleapis.com -> tunnel，这条特判永远走不到
        # （route-auditor R5 的成因）。
        for suf in _REGION_AI_SUFFIX:
            if h.endswith(suf):
                self._hits[suf] = self._hits.get(suf, 0) + 1
                return LANDING, "*" + suf, 340
        for dom, act, prio, _order in self.rules:
            if h == dom or h.endswith("." + dom):
                self._hits[dom] = self._hits.get(dom, 0) + 1
                return act, dom, prio
        return "", "", 0

    def explain(self, host: str) -> str:
        """人读的一行说明：命中的动作、域名、优先级；未命中返回空串"""
        act, dom, prio = self.match(host)
        if not act:
            return ""
        return f"{ACTION_DESC.get(act, act)} <- {dom}(prio={prio})"

    def action(self, host: str) -> str:
        return self.match(host)[0]

    # ---------------- 派生视图 ----------------
    def domains_by_action(self, action: str) -> list[str]:
        return [d for d, a, _p, _o in self.rules if a == action]

    def total(self) -> int:
        return len(self.rules)

    def stats(self) -> str:
        cnt = {a: 0 for a in ACTIONS}
        for d, a, _p, _o in self.rules:
            cnt[a] = cnt.get(a, 0) + 1
        return (f"白名单 {len(self.rules)} 条"
                f"（直连 {cnt[DIRECT]} / 隧道 {cnt[TUNNEL]} /"
                f" 落点 {cnt[LANDING]} / 自连 {cnt[EDGE]}）")

    def hit_stats(self, top: int = 10) -> list[tuple[str, int]]:
        return sorted(self._hits.items(), key=lambda kv: -kv[1])[:top]


def load(cfg: dict | None = None, txt_path=None) -> StaticPolicy:
    return StaticPolicy(cfg, txt_path=txt_path)
