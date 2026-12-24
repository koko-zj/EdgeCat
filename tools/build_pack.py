#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打包 EdgeCat 发行版。

用法：
    python tools/build_pack.py --version 1.0.3

产物：
    release-packs/EdgeCat-v<版本>.zip
    release-packs/EdgeCat-v<版本>.sha256

设计要点：
  * 发行包**不含** config.json（它由用户安装向导生成，含明文令牌）。
  * 发行包**不含**运行残留（.run/、日志、缓存、优选结果）。
  * 中文文件名必须带 UTF-8 标志（0x800），否则 Windows 资源管理器解压乱码。
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent                     # .../EdgeCat
SRC = PROJECT / "EdgeCat-v1.0.3"        # 产品目录（名字固定，版本体现在产物名）
OUT_DIR = PROJECT.parent / "发布包"

# 按文件名/路径片段排除
EXCLUDE_NAMES = {
    "config.json",                 # 用户私有配置，含明文令牌
    # 预置配置同样含明文令牌：它只用于「私有免配置包」，自 2026-12-13 起
    # 绝不进发布包。这里必须显式列出——此前只排了 config.json，导致令牌
    # 随标准版 zip 外发（见 build_pack 的 banned 硬校验）。
    "config.seed.json",
    "我的令牌-勿外传.txt",
    "edges_scanned.txt",
    ".ip_cache",
    "stop.flag",
    "live.log",
    "start.log",
    "setup_state.json",
    ".test_pid",
    # 学习表是**用户运行期产物**：记录本机访问过哪些站，还可能带上 workers.dev
    # 子域。便携版（build_portable.py）一直排除它，标准包此前却把它列进 must
    # 强制打进去——等于把开发机的上网痕迹随包外发。自 2026-12-14 起两包统一排除；
    # 客户端首次运行会在 路由表/ 下自动重建（内置 MUST_TUNNEL_SEED 不受影响）。
    "学习表.txt",
    ".学习表_ts.json",
}
EXCLUDE_DIRS = {"__pycache__", ".run", ".备份"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".tmp", ".tmpc", ".log")


def included(p: Path) -> bool:
    rel = p.relative_to(SRC)
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return False
    name = p.name
    if name in EXCLUDE_NAMES:
        return False
    if ".bak-" in name or name.startswith("~$"):
        return False
    if name.lower().endswith(EXCLUDE_SUFFIX):
        return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default="1.0.3")
    a = ap.parse_args()

    if not SRC.is_dir():
        print(f"[FAIL] 产品目录不存在: {SRC}")
        return 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = OUT_DIR / f"EdgeCat-v{a.version}.zip"
    root = f"EdgeCat-v{a.version}/"

    files = sorted(p for p in SRC.rglob("*") if p.is_file() and included(p))
    if not files:
        print("[FAIL] 没有可打包的文件")
        return 1

    # 硬性校验：发行包必须有这些入口
    must = [
        "README.txt",
        "EdgeCat-安装引导.bat",
        "EdgeCat-后台运行.bat",
        "EdgeCat-停止.bat",
        "EdgeCat-状态.bat",
        "dist/VERSION.txt",
        "dist/client/ecat_setup.py",
        "dist/client/ecat_control.py",
        "dist/client/config.example.json",
        "dist/client/tunnel_client.py",
        "dist/自建落点/tunnel-worker.js",
        "路由表/白名单.txt",
        # 学习表不进包（见 EXCLUDE_NAMES 注释），因此不能列进必需清单。
        "docs/01-快速开始.md",
    ]
    have = {str(p.relative_to(SRC)).replace("\\", "/") for p in files}
    missing = [m for m in must if m not in have]
    if missing:
        print("[FAIL] 缺少必需文件：")
        for m in missing:
            print("   -", m)
        return 1

    if zip_path.exists():
        zip_path.unlink()

    total_raw = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files:
            arc = root + str(p.relative_to(SRC)).replace("\\", "/")
            z.write(p, arc)
            total_raw += p.stat().st_size

    # 关闭后重开校验（写块内 infolist 未最终化，UTF-8 标志会误报）
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        cn = [i for i in infos if any(ord(c) > 127 for c in i.filename)]
        cn_ok = all(i.flag_bits & 0x800 for i in cn)
        # 硬校验：任何一份含令牌的配置都不许随发布包出去。EXCLUDE_NAMES 是
        # 第一道闸，这里独立复查一遍——清单写漏时也能在打包当场炸出来，
        # 而不是等到把包发出去之后。
        banned = [i.filename for i in infos
                  if i.filename.rsplit("/", 1)[-1] in ("config.json", "config.seed.json")]
    if banned or not cn_ok:
        # 校验不过就删产物，并**同步删掉可能残留的旧 sha256 旁文件**，
        # 否则会留下一个指向已删除 zip 的过期哈希。注意顺序：必须在写
        # sha256 之前先完成所有校验。
        zip_path.unlink(missing_ok=True)
        (OUT_DIR / f"EdgeCat-v{a.version}.sha256").unlink(missing_ok=True)
        if banned:
            print("[FAIL] 包内出现含令牌的配置，已删除产物与 sha256：")
            for b in banned:
                print("   -", b)
        else:
            print("[FAIL] 中文名 UTF-8 标志缺失，已删除产物与 sha256")
        return 1

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (OUT_DIR / f"EdgeCat-v{a.version}.sha256").write_text(
        f"{digest}  EdgeCat-v{a.version}.zip\n", encoding="utf-8", newline="\n")

    print(f"[OK] {zip_path}")
    print(f"     成员 {len(infos)} 个   原始 {total_raw:,} B   压缩 {zip_path.stat().st_size:,} B")
    print(f"     sha256 {digest}")
    print(f"     中文名成员 {len(cn)} 个，UTF-8 标志 全部置位")
    return 0


if __name__ == "__main__":
    sys.exit(main())
