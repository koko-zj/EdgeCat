# -*- coding: utf-8 -*-
"""运行期质量指标采集（v1.19.0，P0-3）

存在理由
--------
这一版做的所有调优（选 IP 评分、竞速阈值、惩罚时长、冷启动降级）都需要一个
"当前到底多快"的读数。在此之前只能人工跑 `_probe/*.py`，线上慢在哪一段全靠猜：
分不清是「本机→边缘」慢、还是「边缘→落点」慢、还是「目标本身慢」。

采集什么
--------
每条代理连接一条记录：`(route, t_connect, t_first_byte, ok)`
    route      : direct（本机直连）/ edge（/direct 自连）/ landing（落点）
    t_connect  : 从收到请求头到隧道就绪（秒）
    t_first_byte: 从隧道就绪到首个有效回程字节（秒）
按 route 分组保留最近 200 条，每满 100 次输出一行摘要到日志。

不做什么
--------
不打点上报、不落盘、不告警、不做 P99。样本滚动覆盖，重启归零。
这是排查基线，不是监控系统——真要做监控，该由外部采集日志，而不是让代理
进程背上一个时序数据库。
"""
from __future__ import annotations

import math

_ROUTE_ORDER = ("direct", "edge", "landing")
_ROUTE_NAME = {"direct": "直连", "edge": "自连", "landing": "落点"}


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    s = sorted(vals)
    idx = max(0, min(len(s) - 1, int(math.ceil(q * len(s))) - 1))
    return s[idx]


class RouteMetrics:
    """滚动窗口的路线质量统计。线程/协程安全的前提是单事件循环内使用。"""

    KEEP = 200          # 每条路线保留的样本数
    REPORT_EVERY = 100  # 每累计这么多次输出一行摘要

    def __init__(self) -> None:
        self._buf: dict[str, list[tuple[float, float, bool]]] = {}
        self._total = 0
        self._fails = 0

    def record(self, route: str, t_connect: float,
               t_first_byte: float, ok: bool = True) -> str | None:
        """记一条；返回非 None 表示本次触发了摘要（由调用方打印）。"""
        key = route if route in _ROUTE_ORDER else "landing"
        buf = self._buf.setdefault(key, [])
        buf.append((max(0.0, float(t_connect)),
                    max(0.0, float(t_first_byte)), bool(ok)))
        if len(buf) > self.KEEP:
            del buf[:len(buf) - self.KEEP]
        self._total += 1
        if not ok:
            self._fails += 1
        if self._total % self.REPORT_EVERY == 0:
            return self.summary()
        return None

    def summary(self, window: int = 100) -> str | None:
        """最近 window 条的分组摘要；无样本返回 None。"""
        parts: list[str] = []
        total = 0
        for key in _ROUTE_ORDER:
            buf = self._buf.get(key) or []
            if not buf:
                continue
            tail = buf[-window:]
            total += len(tail)
            # t_connect == 0 表示"这条路线不在隧道建连口径内"（直连分支由
            # relay_direct 直接打通，没有独立的建连阶段可计），不计入分位，
            # 否则会把直连一组的 p50 压成 0。
            conn = [c for c, _f, _o in tail if c > 0]
            tfb = [f for _c, f, o in tail if o and f > 0]
            fails = sum(1 for _c, _f, o in tail if not o)
            seg = f"{_ROUTE_NAME.get(key, key)} n={len(tail)}"
            if conn:
                seg += (f" 建连p50 {_pct(conn, 0.5) * 1000:.0f}ms/"
                        f"p90 {_pct(conn, 0.9) * 1000:.0f}ms")
            if tfb:
                seg += (f" 首包p50 {_pct(tfb, 0.5) * 1000:.0f}ms/"
                        f"p90 {_pct(tfb, 0.9) * 1000:.0f}ms")
            if fails:
                seg += f" 失败{fails}"
            parts.append(seg)
        if not parts:
            return None
        return f"[stat] 最近 {total} 次 | " + " | ".join(parts)

    def live_p50_ms(self, window: int = 20) -> float | None:
        """给界面画曲线用的「现在多快」：最近 window 条**成功**样本的首包 p50。

        与 ``summary()`` 的分工：那个是排查基线（100 条、分路线、带失败数），
        这个是给每秒刷新的图一条读数。两条约束：

        * 失败样本不计入 —— 失败没有首包时间，若按 0 ms 代入，隧道全挂时曲线
          反而会掉到最低点，与「变快了」的视觉效果正好相反；
        * 窗口取小（默认 20）—— 要的是近况，不是长期基線；没有样本返回 None，
          界面据此画断点（而不是画一条假的 0 线）。
        """
        if window <= 0:
            return None
        vals: list[float] = []
        for key in _ROUTE_ORDER:
            buf = self._buf.get(key) or []
            vals.extend(f for _c, f, o in buf[-window:] if o and f > 0)
        if not vals:
            return None
        return _pct(vals, 0.5) * 1000.0

    def reset(self) -> None:
        self._buf.clear()
        self._total = 0
        self._fails = 0


if __name__ == "__main__":       # 手工验算：python -B net_metrics.py
    m = RouteMetrics()
    line = None
    for i in range(100):
        route = "direct" if i % 2 == 0 else ("edge" if i % 5 else "landing")
        conn = 0.02 + (i % 7) * 0.004
        tfb = 0.05 + (i % 11) * 0.01
        line = m.record(route, conn, tfb, ok=(i % 17 != 0)) or line
    print(line)
