# -*- coding: utf-8 -*-
"""学习表热重载回归测试（纯标准库、离线、不联网）。

背景（v1.0.2 修复）：route_policy.flush 有 2s 防抖，而热重载循环每 3s 用
「内容签名」比对自身写入的文件。旧逻辑在内存 `_dirty=True`（刚学到、还没
写盘）时也照样 reload，把新学到的结论从内存清掉——日志里实测「刚打印
学习：discord.com 只能走落点，紧接着一次热重载后条目消失」，下一请求又重撞
同一条失败路线。现在：dirty 时先强制 flush 落盘，再跳过本次 reload。

覆盖：
  1. 内存有未落盘结论时：先 flush(force=True)，不 reload，结论不丢；
  2. 内存无未落盘结论、用户外部修改文件：正常触发热重载。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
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


class FakePolicy:
    """只实现重载循环会碰到的字段/方法。"""

    def __init__(self, path: Path, dirty: bool, landing: list[str]):
        import route_policy
        self.path = path
        self._is_txt = True
        self._dirty = dirty
        self._last_content_sig = None
        self.landing = list(landing)
        self.tunnel = list(route_policy.MUST_TUNNEL_SEED)
        self.flush_calls: list[bool] = []
        self.reload_calls = 0
        self.disk_landing = list(landing)

    def flush(self, force: bool = False) -> None:
        self.flush_calls.append(force)
        if not force:
            return
        # 真落盘：把内存里已学到的结论写进文件（模拟生产 flush 写 txt）
        self.path.write_text(
            "[landing]\n" + "\n".join(self.landing) + "\n[tunnel]\n",
            encoding="utf-8")
        self._dirty = False

    def reload(self) -> None:
        self.reload_calls += 1
        self.landing = list(self.disk_landing)


def _run_loop(tc, on_sleep=None, max_sleeps: int = 2) -> None:
    orig = asyncio.sleep
    calls = {"n": 0}

    async def fake_sleep(_sec: float) -> None:
        calls["n"] += 1
        if on_sleep is not None and calls["n"] == 1:
            on_sleep()
        if calls["n"] >= max_sleeps:
            raise asyncio.CancelledError()
        await orig(0)

    asyncio.sleep = fake_sleep
    try:
        asyncio.run(tc._route_tables_reload_loop())
    except asyncio.CancelledError:
        pass
    finally:
        asyncio.sleep = orig


def test_dirty_not_clobbered_by_reload() -> None:
    print("== 1. 未落盘的学习结论不被热重载清掉 ==")
    import tunnel_client as tc
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "学习表.txt"
        p.write_text("[landing]\nseed\n[tunnel]\n", encoding="utf-8")
        pol = FakePolicy(p, dirty=True, landing=["seed", "discord.com"])

        def other_flush() -> None:
            # 模拟循环启动后文件被程序另一次 flush 改过（mtime/大小变化），
            # 而此时内存里还有防抖窗口内未落盘的 discord.com。
            p.write_text("[landing]\nseed\n[tunnel]\n\n", encoding="utf-8")

        saved = tc.POLICY
        tc.POLICY = pol
        try:
            _run_loop(tc, on_sleep=other_flush)
        finally:
            tc.POLICY = saved
        check("触发强制落盘 flush(force=True)", pol.flush_calls == [True],
              str(pol.flush_calls))
        check("本次不 reload（磁盘已是内存快照）", pol.reload_calls == 0,
              str(pol.reload_calls))
        check("刚学到的结论仍然保留", "discord.com" in pol.landing, str(pol.landing))
        check("结论已真实写入文件", "discord.com" in p.read_text(encoding="utf-8"))


def test_clean_external_edit_reloads() -> None:
    print("== 2. 外部编辑学习表仍能热重载 ==")
    import tunnel_client as tc
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "学习表.txt"
        p.write_text("[landing]\nseed\n[tunnel]\n", encoding="utf-8")
        pol = FakePolicy(p, dirty=False, landing=["seed"])

        def user_edit() -> None:
            pol.disk_landing = ["seed", "manual.example"]
            p.write_text("[landing]\nseed\nmanual.example\n[tunnel]\n",
                         encoding="utf-8")

        saved = tc.POLICY
        tc.POLICY = pol
        try:
            _run_loop(tc, on_sleep=user_edit)
        finally:
            tc.POLICY = saved
        check("外部修改触发 reload", pol.reload_calls == 1, str(pol.reload_calls))
        check("重载后拿到用户新增条目", "manual.example" in pol.landing, str(pol.landing))
        check("未无谓调用 flush", pol.flush_calls == [], str(pol.flush_calls))


def test_source() -> None:
    print("== 3. 源码约束 ==")
    src = (CLIENT / "tunnel_client.py").read_text(encoding="utf-8")
    check("热重载前检查 _dirty 并强制落盘",
          'if getattr(POLICY, "_dirty", False):\n'
          '                    try:\n'
          '                        POLICY.flush(force=True)' in src)
    check("强制落盘后跳过本次 reload", "                    sig2 = None\n            if sig2 is not None:" in src)


def main() -> int:
    test_dirty_not_clobbered_by_reload()
    test_clean_external_edit_reloads()
    test_source()
    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
