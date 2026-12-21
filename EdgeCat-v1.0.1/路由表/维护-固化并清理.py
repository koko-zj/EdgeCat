# -*- coding: utf-8 -*-
"""把学习表里验证稳定的域名固化到白名单，然后从学习表删除。

用法（在安装根目录或任意位置运行）：
    python 路由表/维护-固化并清理.py            # 交互确认
    python 路由表/维护-固化并清理.py --all      # 全部固化，不询问
    python 路由表/维护-固化并清理.py --dry-run  # 只看会发生什么，不写文件

规则：
  · 学习表的 landing 段 -> 白名单 landing（prio 300）
  · 学习表的 tunnel  段 -> 白名单 tunnel （prio 200，低于 Google 等内置 200 同源时保留内置）
  · 已在白名单的域名跳过（不重复添加）
  · 固化后从学习表删除，时间戳一并清理
  · 自动备份两个文件到 路由表/.备份/
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WHITE = ROOT / "白名单.txt"
LEARN = ROOT / "学习表.txt"
TS = ROOT / ".学习表_ts.json"
BACKUP = ROOT / ".备份"
VALID_ACT = {"direct", "tunnel", "landing", "edge"}
LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def valid_domain(s: str) -> bool:
    if not s or len(s) > 253 or any(c in s for c in ("*", "/", ":", " ", "\\")):
        return False
    parts = s.split(".")
    return len(parts) >= 2 and all(LABEL.fullmatch(p) for p in parts) \
        and not parts[-1].isdigit()


def read_white() -> tuple[list[str], dict[str, tuple[str, int]]]:
    """返回 (原始行, 域名->(动作,优先级))"""
    if not WHITE.exists():
        return [], {}
    lines = WHITE.read_text(encoding="utf-8").splitlines()
    rules: dict[str, tuple[str, int]] = {}
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        p = s.split()
        if len(p) >= 2 and valid_domain(p[0].lower()) and p[1].lower() in VALID_ACT:
            try:
                prio = int(p[2]) if len(p) >= 3 else 300
            except ValueError:
                prio = 300
            rules[p[0].lower()] = (p[1].lower(), prio)
    return lines, rules


def read_learn() -> tuple[list[str], dict[str, list[str]]]:
    if not LEARN.exists():
        return [], {}
    lines = LEARN.read_text(encoding="utf-8").splitlines()
    sections: dict[str, list[str]] = {"landing": [], "tunnel": []}
    cur = ""
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].strip().lower()
            continue
        if not s or s.startswith("#") or cur not in sections:
            continue
        if valid_domain(s.lower()):
            sections[cur].append(s.lower())
    return lines, sections


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="全部固化，不逐项询问")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不写文件")
    ap.add_argument("--only", choices=["landing", "tunnel", "both"], default="both")
    args = ap.parse_args()

    wlines, wrules = read_white()
    llines, sections = read_learn()
    if not wlines:
        print("[错误] 找不到 白名单.txt")
        return 2
    if not llines:
        print("[错误] 找不到 学习表.txt")
        return 2

    todo: list[tuple[str, str, int]] = []
    for sec, act, prio in (("landing", "landing", 300), ("tunnel", "tunnel", 200)):
        if args.only not in ("both", sec):
            continue
        for d in sections.get(sec, []):
            if d in wrules:
                print(f"跳过（白名单已有）：{d}")
                continue
            if args.all:
                choice = "y"
            elif args.dry_run:
                choice = "y"
            else:
                choice = input(f"固化 {d} -> {act}? [y/N] ").strip().lower()
            if choice == "y":
                todo.append((d, act, prio))

    print(f"\n将固化 {len(todo)} 条：")
    for d, a, p in todo:
        print(f"  {d} -> {a} (prio {p})")
    if not todo:
        print("无需改动")
        return 0
    if args.dry_run:
        print("\n[dry-run] 未写任何文件")
        return 0
    if not args.all:
        if input("\n确认写入? [y/N] ").strip().lower() != "y":
            print("已取消")
            return 0

    BACKUP.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for f in (WHITE, LEARN, TS):
        if f.exists():
            shutil.copy2(f, BACKUP / f"{f.name}.bak-{stamp}")

    # 写白名单：在末尾追加「用户固化」段
    add = ["", f"# ---- 从学习表固化 {stamp} ----"]
    add += [f"{d} {a} {p}" for d, a, p in todo]
    WHITE.write_text("\n".join(wlines).rstrip() + "\n" + "\n".join(add) + "\n",
                     encoding="utf-8")

    # 写学习表：删掉已固化的域名行
    done = {d for d, _, _ in todo}
    out = []
    for ln in llines:
        s = ln.strip()
        if s and not s.startswith("#") and not (s.startswith("[") and s.endswith("]")):
            if s.lower() in done:
                continue
        out.append(ln)
    LEARN.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")

    # 清理时间戳
    if TS.exists():
        try:
            ts = json.loads(TS.read_text(encoding="utf-8"))
            for k in ("landing_ts", "tunnel_ts"):
                for d in done:
                    ts.get(k, {}).pop(d, None)
            TS.write_text(json.dumps(ts, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            print(f"[警告] 时间戳清理失败：{e}")

    print(f"\n完成：固化 {len(todo)} 条。备份在 {BACKUP}")
    print("改动会在 3 秒内自动生效（无需重启）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
