# -*- coding: utf-8 -*-
"""边缘 IP 多指标评分（v1.19.0，P0-1）

为什么不能"取最快的那一次"
----------------------------
单次 WS 握手耗时的**方差远大于候选之间的真实差异**。同一台边缘连续握手 10 次，
实测 p50 0.31s、max 1.9s——比两个不同候选之间的差距（常为 30–80ms）大一个量级。
所以"每个候选测一次、取最小值"实质是在噪声里抽签：选出的 IP 下一次很可能落在
中位以后，表现为"启动时选的 IP 用一会儿就变慢"。

正确做法是把"一次测量"换成"一组测量的稳健统计"：
    score = 0.35 × p50 + 0.65 × p90 + 600 × 丢包率
含义分别是「常态延迟」+「尾延迟」+「不可用惩罚」。三项都用毫秒。

v1.19.9.4 调整了权重，理由（实测，见 tools/score_weights.py）：
  1) 旧式 `p50 + 0.5×(p90−p50) + 200×loss` 展开后其实是 **p50 与 p90 各占一半**
     （0.5·p50 + 0.5·p90），"p50 主导"只是错觉；
  2) 旧式的丢包惩罚是 `200 × 丢包率`，5 次采样丢 1 次只罚 40ms —— 比候选之间
     的正常差距（30–80ms）还小，等于没罚。实测对照组：`p50=900/p90=1000/丢1/5`
     的分数 990，竟优于 `p50=960/p90=1040/零丢包` 的 1000，即**有丢包的赢了**。
     现在 1/5 丢包罚 120ms，该对照组翻转到零丢包那台。
  3) 用户体感由长尾决定：页面要等的是**最慢那次**，不是中位数。把 p90 权重提到
     0.65，让"p50 快 40ms 但抖 200ms"的候选输给"p50 慢 40ms 但平顺"的候选；
     旧式在这组上是 1000 vs 1000 的平局（按 IP 字典序随机取胜）。

注意 p90 在 n<10 时按最近秩取到的就是**最大值**，所以 0.65 权重意味着单次异常
分量很重。这是有意的：一次 3s 的握手就是用户会感知到的卡顿。代价是"偶发 GC 抖动"
可能冤枉一条好 IP——由 `need_expand()`（冠亚军差 < SPLIT_MS 时扩样）来兜。

外部边界
--------
本模块只做数学，不碰网络、不读配置、不打印。测量由 tunnel_client 负责，
这样它可以被单测覆盖（`tests/test_ip_score.py`）。
"""
from __future__ import annotations

import math

# 每个候选的重复测量次数与间隔。5 次足以让 p50 稳定，又不至于把启动拖长。
REPEATS = 5
GAP = 0.20

# 评分口径版本。**改公式必须递增**——缓存里存着上次的 score，
# 新旧口径的数字不可比（同一 IP 在 0.5/0.5 与 0.35/0.65 下能差几十毫秒，
# 而质量闸门 `_POOR_SCORE=2000` 是绝对比较）。版本不符时 `_load_cached_ip`
# 直接判失效，让下次启动按新口径重评一次，而不是拿旧分数做判断。
SCORER_VERSION = 2

# p90（尾延迟）权重。两项之和为 1，保证 score 仍在毫秒量纲、与旧阈可比：
# `_POOR_SCORE=2000`、机房档位惩罚（30/120/400ms）都是按这个量纲定的。
# 0.65 的取值来自 tools/score_weights.py 的对照：再往上（0.75）在实采样本上
# 只让分数整体抬高几毫秒，冠军不变，但单次异常的决定权更大——先停在 0.65。
P90_WEIGHT = 0.65
P50_WEIGHT = 1.0 - P90_WEIGHT
# 单次丢包的等效毫秒惩罚（按丢包率计）。一次 TCP 丢包在握手期要等一个初始
# RTO（Linux 默认 1s）才能重传，取 600（比例口径下 1/5 丢包 = 120ms）：
# 既能让"有丢包"输给"慢几十毫秒但零丢包"，又不至于把 1 次偶发直接判死。
LOSS_PENALTY_MS = 600.0
# 冠亚军 p50 差距超过它就不再扩样（结论已经稳了，扩样只是多花握手）。
SPLIT_MS = 50.0


def _pct(sorted_vals: list[float], q: float) -> float:
    """最近秩分位数（nearest-rank）：取第 ceil(q·n) 个样本。

    不用插值：样本量只有 3–5，线性插值会造出一个"观测不到的延迟值"，
    反而掩盖真实分布。最近秩至少保证结果一定来自实测样本。
    """
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    idx = int(math.ceil(q * n)) - 1
    return sorted_vals[max(0, min(n - 1, idx))]


def summarize(samples: list[float | None]) -> dict | None:
    """把一组测量（秒，含 None 表示失败）折算成评分。

    返回 {score, p50, p90, loss, ok, n}，单位毫秒（loss 为比例）。
    全部失败返回 None——调用方据此把该候选判死，而不是给它一个差分数。
    """
    total = len(samples)
    if total <= 0:
        return None
    ok = sorted(v for v in samples if isinstance(v, (int, float)) and v >= 0)
    if not ok:
        return None
    p50 = _pct(ok, 0.5) * 1000.0
    p90 = _pct(ok, 0.9) * 1000.0
    loss = (total - len(ok)) / total
    score = P50_WEIGHT * p50 + P90_WEIGHT * p90 + LOSS_PENALTY_MS * loss
    return {
        "score": round(score, 1),
        "p50": round(p50, 1),
        "p90": round(p90, 1),
        "loss": round(loss, 3),
        "ok": len(ok),
        "n": total,
    }


def pick_best(metrics: list[tuple[str, dict]]) -> tuple[str, dict] | None:
    """按 score 升序取第一名。metrics 为 [(ip, summarize 结果)]。"""
    cand = [(m["score"], ip, m) for ip, m in metrics if isinstance(m, dict)]
    if not cand:
        return None
    cand.sort(key=lambda x: (x[0], x[1]))
    return cand[0][1], cand[0][2]


def need_expand(metrics: list[tuple[str, dict]]) -> bool:
    """冠亚军差距不足 SPLIT_MS 时返回 True —— 结论还在噪声内，值得扩样。

    只有一个候选时不扩（没有对手可比，扩样也不改变结论）。
    """
    scores = sorted(m["score"] for _, m in metrics if isinstance(m, dict))
    if len(scores) < 2:
        return False
    return (scores[1] - scores[0]) < SPLIT_MS


def describe(info: dict) -> str:
    """日志用的一行描述：`p50 320ms p90 610ms 丢包 1/5`"""
    return (f"p50 {info['p50']:.0f}ms p90 {info['p90']:.0f}ms "
            f"丢包 {info['n'] - info['ok']}/{info['n']}")


if __name__ == "__main__":       # 手工验算：python -B ip_score.py
    demo = [
        ("A 稳定", [0.30, 0.31, 0.29, 0.33, 0.30]),
        ("B 单次最快但抖动", [0.18, 0.90, 0.22, 1.10, 0.25]),
        ("C 有丢包", [0.28, 0.27, None, 0.30, None]),
    ]
    rows = [(name, summarize(v)) for name, v in demo]
    for name, m in rows:
        print(f"{name:<20} score={m['score']:>7.1f}  {describe(m)}")
    best = pick_best([(n, m) for n, m in rows])
    print(f"\n选中：{best[0]}（取单次最小值会选 B，那是错的）")
