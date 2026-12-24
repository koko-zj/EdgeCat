# -*- coding: utf-8 -*-
"""落点平台档案回归测试（v1.0.3；纯标准库、离线、不联网、不写系统配置）。

覆盖 landing_providers.py 的纯函数与 tunnel_client._keepalive_after 的退避曲线：
  * 五个平台：render / cloady / clawcloud / oracle / vps 的默认保活、超时、唤醒方式
  * 主机名自动识别 + 显式 kind 优先
  * keepalive 覆盖的夹取（30–604800 秒）与非法值忽略
  * normalize_entry 对三种历史写法的兼容
  * 保活失败退避（起始→翻倍→封顶）与成功复位
"""
from __future__ import annotations

import sys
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


def test_kinds_and_detect(lp) -> None:
    print("\n[1] 平台键与自动识别")
    check("五个平台齐全", lp.KINDS == ("render", "cloady", "clawcloud", "oracle", "vps"))
    cases = {
        "https://edgecat-landing.onrender.com/health": "render",
        "https://abc.cloady.io/health": "cloady",
        "https://x.ap-southeast-1.clawcloudrun.com/health": "clawcloud",
        "https://host.oraclecloud.com/health": "oracle",
        "https://landing.example.com/health": "vps",
        "": "vps",
        "not a url": "vps",
    }
    for url, want in cases.items():
        got = lp.detect_kind(url)
        check(f"detect {url or '(空)'} -> {want}", got == want, f"实际={got}")
    check("显式 kind 优先于主机名", lp.resolve_kind("cloady", "https://x.onrender.com/health") == "cloady")
    check("auto 走主机名识别", lp.resolve_kind("auto", "https://x.onrender.com/health") == "render")
    check("未知 kind 回退主机名识别", lp.resolve_kind("nope", "https://abc.cloady.io/health") == "cloady")


def test_profiles(lp) -> None:
    print("\n[2] 平台默认策略")
    want = {
        "render": (240, 45, "http"),
        "cloady": (21600, 20, "manual"),
        "clawcloud": (900, 20, "quota"),
        "oracle": (300, 15, "none"),
        "vps": (300, 15, "none"),
    }
    for kind, (ka, to, wake) in want.items():
        p = lp.profile(kind)
        check(f"{kind} 默认保活 {ka}s", p["keepalive"] == ka, f"实际={p['keepalive']}")
        check(f"{kind} 探测超时 {to}s", p["timeout"] == to, f"实际={p['timeout']}")
        check(f"{kind} 唤醒方式 {wake}", p["wake"] == wake, f"实际={p['wake']}")
        check(f"{kind} 返回副本可改", p is not lp.PROVIDERS[kind])
    check("wake_text 给出对应提示", "Start" in lp.wake_text("cloady") and "额度" in lp.wake_text("clawcloud"))
    check("describe 含平台短名与保活", "Cloady" in lp.describe("cloady") and "6 小时" in lp.describe("cloady"))


def test_keepalive_overrides(lp) -> None:
    print("\n[3] keepalive 覆盖与夹取")
    check("合法覆盖 600s", lp.profile("cloady", keepalive=600)["keepalive"] == 600)
    check("覆盖被标记 keepalive_overridden",
          lp.profile("cloady", keepalive=600)["keepalive_overridden"] is True
          and lp.profile("cloady")["keepalive_overridden"] is False)
    check("低于下限夹到 30", lp.profile("vps", keepalive=1)["keepalive"] == lp.MIN_KEEPALIVE)
    check("高于上限夹到 604800", lp.profile("vps", keepalive=10 ** 9)["keepalive"] == lp.MAX_KEEPALIVE)
    for bad in (0, -5, "abc", None, True):
        check(f"非法覆盖 {bad!r} 用平台默认", lp.profile("cloady", keepalive=bad)["keepalive"] == 21600)
    txt = {30: "30 秒", 240: "4 分钟", 900: "15 分钟", 21600: "6 小时", 604800: "7 天"}
    for sec, s in txt.items():
        check(f"keepalive_text({sec}) = {s}", lp.keepalive_text(sec) == s, f"实际={lp.keepalive_text(sec)}")
    check("keepalive_text 非法值 -> —", lp.keepalive_text("x") == "—")


def test_normalize_entry(lp) -> None:
    print("\n[4] 配置条目规范化")
    check("纯字符串转 health", lp.normalize_entry(" https://a/health ") == {"health": "https://a/health"})
    check("空字符串 -> None", lp.normalize_entry("  ") is None)
    check("dict url 兜底 health",
          lp.normalize_entry({"url": "https://b/health"}) == {"health": "https://b/health"})
    check("dict 缺地址 -> None", lp.normalize_entry({"label": "x"}) is None)
    check("kind=auto 被丢弃", "kind" not in lp.normalize_entry({"health": "https://c/health", "kind": "auto"}))
    ent = lp.normalize_entry({"health": "https://d/health", "kind": "Cloady",
                              "label": " 备用 ", "keepalive": "600"})
    check("完整条目保留 kind/label/keepalive",
          ent == {"health": "https://d/health", "kind": "cloady", "label": "备用", "keepalive": 600},
          str(ent))
    check("非法 keepalive 不写入条目",
          "keepalive" not in lp.normalize_entry({"health": "https://e/health", "keepalive": 0}))
    check("非 str/dict -> None", lp.normalize_entry(123) is None and lp.normalize_entry(None) is None)


def test_backoff() -> None:
    print("\n[5] 保活失败退避与成功复位（tunnel_client._keepalive_after）")
    import tunnel_client as tc
    pf = {"keepalive": 240, "retry_min": 30, "retry_max": 300}
    nxt, delay = tc._keepalive_after(pf, True, 120.0)
    check("成功：退避复位到 retry_min", nxt == 30 and delay == 240, f"{nxt}/{delay}")
    nxt, delay = tc._keepalive_after(pf, False, 30.0)
    check("失败：本次等 30s，下次翻倍 60s", nxt == 60 and delay == 30, f"{nxt}/{delay}")
    nxt, delay = tc._keepalive_after(pf, False, 200.0)
    check("失败翻倍封顶 retry_max", nxt == 300 and delay == 200, f"{nxt}/{delay}")
    cl = {"keepalive": 21600, "retry_min": 60, "retry_max": 1800}
    nxt, delay = tc._keepalive_after(cl, False, 1200.0)
    check("Cloady 退避封顶 1800s", nxt == 1800 and delay == 1200, f"{nxt}/{delay}")

    src = (CLIENT / "tunnel_client.py").read_text(encoding="utf-8")
    check("保活循环按落点取 profile", "LANDING_PROFILES" in src and "_keepalive_after(pf" in src)
    check("配置加载按平台规范化 landings", "normalize_entry(item)" in src)


def main() -> int:
    import landing_providers as lp
    test_kinds_and_detect(lp)
    test_profiles(lp)
    test_keepalive_overrides(lp)
    test_normalize_entry(lp)
    try:
        test_backoff()
    except Exception as exc:  # tunnel_client 依赖缺失时明确报失败
        global FAIL
        FAIL += 1
        print(f"  [FAIL] 导入 tunnel_client 失败：{exc!r}")
    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
