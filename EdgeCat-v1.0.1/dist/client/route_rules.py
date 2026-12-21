# -*- coding: utf-8 -*-
"""路由规则表 —— 「哪类域名必须走哪条路」

为什么单列一个模块：分流判据有两种，语义完全不同，混在一张表里必然出错。

  1. 「国内/境外」是地理判据（cn_domains + cn_ips），回答"直连快不快"
  2. 「大模型端点」是政策判据，回答"该不该用境外出口"

政策判据不能由地理判据推导：
  · dashscope.aliyuncs.com 解析到国内 IP → 地理判据已能判直连，但它同时是
    「国内大模型」，需要一条硬规则拦住"误走境外出口"，否则异地登录有风控风险；
  · api.openai.com 在国内可直连，地理判据会放行，但它必须走境外出口，
    否则 OpenAI 按 ASN 直接 403。

所以本模块只做政策判定，不做连通性判定；两者在 handle() 里按优先级组合。

维护约定：表内一律写「主域后缀」，匹配按标签边界（见 _match），
不写子域全名，避免 chat.openai.com / api.openai.com 这类漏配。
"""

from __future__ import annotations

# ---------------- 国内大模型：任何模式下都必须直连 ----------------
# 判据：服务端主体在境内、且对境外 IP 登录有风控（异地/异常登录）。
CN_LLM = (
    # 阿里云百炼 / 通义千问
    "dashscope.aliyuncs.com", "bailian.aliyun.com", "tongyi.aliyun.com",
    "aliyuncs.com",
    # 火山引擎 / 豆包
    "volces.com", "volcengineapi.com", "doubao.com", "volcengine.com",
    # 智谱 / ChatGLM
    "bigmodel.cn", "zhipuai.cn", "chatglm.cn",
    # 月之暗面 Kimi
    "moonshot.cn", "kimi.com", "kimi.moonshot.cn",
    # DeepSeek
    "deepseek.com",
    # 百川
    "baichuan-ai.com",
    # MiniMax
    "minimax.chat", "minimaxi.com", "hailuoai.com",
    # 腾讯混元
    "hunyuan.tencentcloudapi.com", "tencentcloudapi.com", "tencent.com",
    # 商汤
    "sensetime.com", "sensenova.com",
    # 阶跃星辰
    "stepfun.com",
    # 零一万物
    "01.ai", "lingyiwanwu.com",
    # 讯飞星火
    "xfyun.cn",
    # 百度文心 / 千帆
    "baidubce.com", "qianfan.baidubce.com",
    # 硅基流动（国内站）/ 魔搭
    "siliconflow.cn", "modelscope.cn",
)

# ---------------- 境外大模型与聚合平台（分类表） ----------------
# 这张表仅用于分类（is_foreign_llm / classify）。
# 刻意不收 cdn-lfs.huggingface.co 这类大文件分发域：模型动辄数 GB，
# 不应把大文件分发域归入「境外大模型 API 端点」。
FOREIGN_LLM = (
    # OpenAI
    "openai.com", "chatgpt.com", "oaistatic.com", "oaiusercontent.com",
    # Anthropic
    "anthropic.com", "claude.ai", "claude.com",
    # Google（Gemini / Vertex / AI Studio）
    "generativelanguage.googleapis.com", "aiplatform.googleapis.com",
    "ai.google.dev", "aistudio.google.com", "gemini.google.com",
    "makersuite.google.com", "deepmind.google",
    # 聚合与推理平台
    "openrouter.ai", "together.ai", "together.xyz", "groq.com",
    "fireworks.ai", "replicate.com",
    "mistral.ai", "cohere.com", "cohere.ai", "perplexity.ai",
    "x.ai", "poe.com", "deepinfra.com", "cerebras.ai",
    "sambanova.ai", "baseten.co", "novita.ai", "hyperbolic.xyz",
    "lambda.ai", "lambdalabs.com", "modal.com", "ollama.com",
)

_CN_LLM = tuple(x.lower() for x in CN_LLM)
_FOREIGN_LLM = tuple(x.lower() for x in FOREIGN_LLM)


def _match(host: str, table: tuple[str, ...]) -> bool:
    """按标签边界匹配：api.openai.com 命中 openai.com，但 xopenai.com 不命中。

    用 endswith 而不做子串匹配，是因为子串匹配会让 "ai.com" 命中 "openai.com"
    这类反例——本表里恰好有 x.ai / 01.ai 这种两段域名，边界必须严格。
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h or h.replace(".", "").isdigit():
        return False  # IP 字面量不参与政策判定
    if h.startswith("["):
        return False
    for item in table:
        if h == item or h.endswith("." + item):
            return True
    return False


def is_cn_llm(host: str) -> bool:
    return _match(host, _CN_LLM)


def is_foreign_llm(host: str) -> bool:
    return _match(host, _FOREIGN_LLM)


def classify(host: str) -> str:
    """返回 'cn_llm' / 'foreign_llm' / 'other'

    国内大模型优先判定：aliyuncs.com 这类域同时可能被境外表覆盖（不会，
    但顺序固定住可防未来加表时互相打架）。
    """
    if is_cn_llm(host):
        return "cn_llm"
    if is_foreign_llm(host):
        return "foreign_llm"
    return "other"


def mode_from_cfg(cfg: dict) -> str:
    """运行模式：统一为 'normal'。

    v1.0.1 起删除「增强模式」，保留该函数只为兼容旧调用点，
    任何旧配置（mode / enhance）都按普通模式处理，不再区分。
    """
    return "normal"
