# -*- coding: utf-8 -*-
"""落点健康判定回归测试（纯标准库、离线、不联网、不写系统配置）。

背景：v1.0.2 修复「本机直连 /health 保活探测失败 → 误判落点整池不可用 →
CF 站点全部切去公用反代 → 很多网站突然打不开」。
现在：
  1. 保活探测失败只退避重试，不改健康状态、不触发冷却；
  2. 探测 200 才确认健康并解除冷却；
  3. 只有真实经落点建连的传输层失败（非目标侧 TargetRejected）连续达到阈值
     才判该落点不可用；多落点先切换，整池不可用才冷却转公用反代；
  4. 真实请求经落点成功会恢复健康并解除冷却。
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "EdgeCat-v1.0.3" / "dist" / "client"
sys.path.insert(0, str(CLIENT))

PASS = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(("  [PASS] " if cond else "  [FAIL] ") + label + (("  | " + detail) if detail else ""))


def _reset(tc, landings: list[str]) -> dict:
    saved = {
        "LANDINGS": list(tc.LANDINGS),
        "LANDING_LABELS": list(tc.LANDING_LABELS),
        "LANDING_PRIMARY": tc.LANDING_PRIMARY,
        "LANDING_MODE": tc.LANDING_MODE,
        "LANDING_OFF": tc.LANDING_OFF,
        "PROXYIP_ON": tc.PROXYIP_ON,
        "LANDING_COOL_UNTIL": tc.LANDING_COOL_UNTIL,
        "_LANDING_OK": dict(tc._LANDING_OK),
        "_LANDING_FAILS": {k: list(v) for k, v in tc._LANDING_FAILS.items()},
        "_LEG_URL": dict(tc._LEG_URL),
        "_LEG_KIND": dict(tc._LEG_KIND),
        "_LAST_KEEPALIVE_OK": tc._LAST_KEEPALIVE_OK,
        "_http_status": tc._http_status,
        "asyncio_sleep": asyncio.sleep,
    }
    tc.LANDINGS[:] = list(landings)
    tc.LANDING_LABELS[:] = []
    tc.LANDING_PRIMARY = 0
    tc.LANDING_MODE = "auto"
    tc.LANDING_OFF = False
    tc.PROXYIP_ON = False
    tc.LANDING_COOL_UNTIL = 0.0
    tc._LANDING_OK.clear()
    tc._LANDING_FAILS.clear()
    tc._LEG_URL.clear()
    tc._LEG_KIND.clear()
    tc._LAST_KEEPALIVE_OK = 0.0
    return saved


def _restore(tc, saved: dict) -> None:
    tc.LANDINGS[:] = saved["LANDINGS"]
    tc.LANDING_LABELS[:] = saved["LANDING_LABELS"]
    tc.LANDING_PRIMARY = saved["LANDING_PRIMARY"]
    tc.LANDING_MODE = saved["LANDING_MODE"]
    tc.LANDING_OFF = saved["LANDING_OFF"]
    tc.PROXYIP_ON = saved["PROXYIP_ON"]
    tc.LANDING_COOL_UNTIL = saved["LANDING_COOL_UNTIL"]
    tc._LANDING_OK.clear()
    tc._LANDING_OK.update(saved["_LANDING_OK"])
    tc._LANDING_FAILS.clear()
    tc._LANDING_FAILS.update({k: list(v) for k, v in saved["_LANDING_FAILS"].items()})
    tc._LEG_URL.clear()
    tc._LEG_URL.update(saved["_LEG_URL"])
    tc._LEG_KIND.clear()
    tc._LEG_KIND.update(saved["_LEG_KIND"])
    tc._LAST_KEEPALIVE_OK = saved["_LAST_KEEPALIVE_OK"]
    tc._http_status = saved["_http_status"]
    asyncio.sleep = saved["asyncio_sleep"]


def _run_keepalive_until(tc, probe, n_sleeps: int = 4) -> None:
    """把保活循环跑到第 n 次 sleep 时取消（不真等待）。"""
    orig_sleep = tc.asyncio.sleep
    calls = {"n": 0}

    async def fake_sleep(_sec: float) -> None:
        calls["n"] += 1
        if calls["n"] >= n_sleeps:
            raise asyncio.CancelledError()
        await orig_sleep(0)

    tc._http_status = probe
    asyncio.sleep = fake_sleep
    try:
        asyncio.run(tc._landing_keepalive_loop())
    except asyncio.CancelledError:
        pass
    finally:
        asyncio.sleep = orig_sleep


def test_keepalive_probe() -> None:
    print("== 1. 保活探测结果不影响落点健康 ==")
    import tunnel_client as tc
    saved = _reset(tc, ["https://a.example/health"])
    try:
        async def fail_probe(url: str, timeout: float = 20.0) -> int:
            raise ConnectionResetError("local direct probe blocked")

        tc.LANDING_COOL_UNTIL = 0.0
        tc._LANDING_OK[0] = True
        _run_keepalive_until(tc, fail_probe)
        check("保活探测异常：不触发整池冷却", not tc._landing_cooling(),
              f"cool_until={tc.LANDING_COOL_UNTIL}")
        check("保活探测异常：不把落点写成不健康", tc._LANDING_OK.get(0) is True,
              str(tc._LANDING_OK))

        async def bad_code_probe(url: str, timeout: float = 20.0) -> int:
            return 503

        tc._LANDING_OK.clear()
        _run_keepalive_until(tc, bad_code_probe)
        check("保活返回非 200：不触发冷却且不写 False",
              not tc._landing_cooling() and 0 not in tc._LANDING_OK,
              f"ok={tc._LANDING_OK}")

        async def ok_probe(url: str, timeout: float = 20.0) -> int:
            return 200

        tc.LANDING_COOL_UNTIL = time.monotonic() + 100.0
        tc._LANDING_OK[0] = False
        _run_keepalive_until(tc, ok_probe)
        # v1.0.3：/health 200 只说明实例已醒，不代表「本机→Worker→落点」隧道通；
        # 旧实现每次探活成功都改写 _LANDING_OK 并清冷却，导致 CF/AI 站反复撞 502。
        check("保活 200：不把实例醒着当隧道健康，也不解除冷却",
              tc._LANDING_OK.get(0) is False and tc._landing_cooling(),
              f"ok={tc._LANDING_OK}")
        check("保活 200：刷新最近成功时间戳", tc._LAST_KEEPALIVE_OK > 0)
    finally:
        _restore(tc, saved)


def test_real_failure_and_recovery() -> None:
    print("== 2. 真实走落点失败才降级，成功即恢复 ==")
    import tunnel_client as tc
    saved = _reset(tc, ["https://a.example/health"])
    try:
        host = "claude.ai"
        for i in range(tc._LANDING_FAIL_TRIES - 1):
            tc._landing_failure(host, ConnectionError("WS 握手失败: HTTP/1.1 502"))
            check(f"第 {i + 1} 次失败：未达阈值不降级",
                  not tc._landing_cooling() and tc._LANDING_OK.get(0) is not False,
                  f"cool={tc._landing_cooling()} ok={tc._LANDING_OK}")
        tc._landing_failure(host, ConnectionError("WS 握手失败: HTTP/1.1 502"))
        check("连续第 3 次真实失败：单落点进入冷却",
              tc._landing_cooling() and tc._LANDING_OK.get(0) is False,
              f"cool={tc._landing_cooling()} ok={tc._LANDING_OK}")
        kind, _url = tc._cf_leg("chatgpt.com")
        check("冷却期间 CF 站点改走公用反代", kind == "proxy", kind)

        tc._landing_success(host)
        check("真实请求成功：恢复健康并解除冷却",
              tc._LANDING_OK.get(0) is True and not tc._landing_cooling(),
              f"cool={tc._landing_cooling()} ok={tc._LANDING_OK}")
    finally:
        _restore(tc, saved)


def test_target_rejected_not_counted() -> None:
    print("== 3. 目标侧拒绝不算落点故障 ==")
    import tunnel_client as tc
    saved = _reset(tc, ["https://a.example/health"])
    try:
        for _ in range(tc._LANDING_FAIL_TRIES * 3):
            tc._landing_failure("unreachable.example",
                                tc.TargetRejected("目标拒绝转发：connection refused"))
        check("TargetRejected 不累计失败",
              not tc._landing_cooling() and not tc._LANDING_FAILS
              and tc._LANDING_OK.get(0) is not False,
              f"cool={tc._landing_cooling()} fails={tc._LANDING_FAILS} ok={tc._LANDING_OK}")
    finally:
        _restore(tc, saved)


def test_multi_landing_rotation() -> None:
    print("== 4. 多落点先切换，整池不可用才冷却 ==")
    import tunnel_client as tc
    saved = _reset(tc, ["https://a.example/health", "https://b.example/health"])
    try:
        tc._LEG_URL["site-a.example"] = "https://worker.example/tunnel2"
        for _ in range(tc._LANDING_FAIL_TRIES):
            tc._landing_failure("site-a.example", ConnectionError("WS 握手失败: HTTP/1.1 502"))
        check("落点 #1 连续失败：标记不健康并切到落点 #2",
              tc._LANDING_OK.get(0) is False and tc._active_landing() == 1
              and not tc._landing_cooling(),
              f"ok={tc._LANDING_OK} active={tc._active_landing()}")

        tc._LEG_URL["site-b.example"] = "https://worker.example/tunnel2?lp=1"
        for _ in range(tc._LANDING_FAIL_TRIES):
            tc._landing_failure("site-b.example", ConnectionError("WS 握手失败: HTTP/1.1 502"))
        check("两个落点都连续失败：整池冷却转公用反代",
              tc._landing_cooling() and tc._LANDING_OK.get(1) is False,
              f"ok={tc._LANDING_OK} cool={tc._landing_cooling()}")
    finally:
        _restore(tc, saved)


def test_sources() -> None:
    print("== 5. 源码约束 ==")
    src = (CLIENT / "tunnel_client.py").read_text(encoding="utf-8")
    i = src.find("async def _landing_keepalive_loop")
    j = src.find("# ---- v1.19.9（A）", i)
    body = src[i:j] if i >= 0 and j > i else ""
    check("保活循环成功/失败分支都不写 _LANDING_OK",
          "_LANDING_OK[i] = True" not in body and "_LANDING_OK[i] = ok" not in body)
    check("保活循环永不改写冷却（LANDING_COOL_UNTIL）",
          "LANDING_COOL_UNTIL" not in body.split("profs = list")[0]
          and "LANDING_COOL_UNTIL" not in body.split("profs = list")[1]
          if "profs = list" in body else "LANDING_COOL_UNTIL" not in body)
    check("保活循环明示失败不改变落点判定", "不改变落点判定" in body)
    check("handle 失败路径调用 _landing_failure（不重复计数）",
          "if (not _landing_counted and not _l2_used\n"
          "                    and _LEG_KIND.get(host) == \"landing\"):\n"
          "                _landing_failure(host, exc)" in src)
    check("handle 首字节成功调用 _landing_success",
          "if not _l2_used:\n                _landing_success(host)" in src)
    check("TargetRejected 显式不计入落点失败",
          "if isinstance(exc, TargetRejected):\n        return" in src)


def main() -> int:
    test_keepalive_probe()
    test_real_failure_and_recovery()
    test_target_rejected_not_counted()
    test_multi_landing_rotation()
    test_sources()
    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
