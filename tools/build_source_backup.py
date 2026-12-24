#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把整个源码树打成「源码备份」zip（存档 / 迁移用，不对外发布）。

与另外两个脚本的分工
--------------------
    build_pack.py      标准版：只打产品目录 EdgeCat-v1.0.3，给用户运行
    build_portable.py  便携版：产品目录 + 内置运行时 + exe，给用户免安装运行
    本脚本             源码备份：整个 源码/ 目录（产品 + 构建工具 + 说明）

排除原则（三条）
----------------
1. 可重建的缓存与构建环境：`.buildenv`（35MB 的 PyInstaller 环境）、`.build`、
   `__pycache__`、`*.pyc`。重装即可，留着只让备份变大。
2. 运行期产物与凭证：`.run`、`*.log`、`config.json`、`config.seed.json`、
   `.ip_cache`、`学习表.txt`（含上网痕迹）、`traffic.json`。
3. 构建中间物：整个 `portable/` 目录（`EdgeCat.exe`、43MB 嵌入式 Python
   运行时、每次组装出的 `EdgeCat-Portable-*/`）。它们是产物不是源码；恢复
   构建时从 便携版/ 复制回 exe 与 runtime 即可。

用法
----
    python tools/build_source_backup.py --version 备份

产物
----
    发布包/EdgeCat-源码-v<ver>.zip
    发布包/EdgeCat-源码-v<ver>.sha256
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent          # 源码/tools
PROJ = HERE.parent                              # 源码
RELEASES = PROJ.parent / "发布包"                # v1.0.0-9/发布包

SKIP_DIRS = {"__pycache__", ".run", ".git", ".pytest_cache", ".mypy_cache",
             ".build", ".buildenv", ".cache"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".tmp", ".bak"}
# 凭证与运行期产物：源码备份同样不能带（备份会被拷来拷去，风险比发布包更高）
SKIP_NAMES = {"config.json", "config.seed.json", ".tunnel_token",
              ".ip_cache", ".exit_cache", "traffic.json", "guard.log",
              "setup_state.json", "stop.flag", "watchdog.state",
              "学习表.txt", ".学习表_ts.json", "我的令牌-勿外传.txt"}
# 构建舞台整体排除：portable/ 里只有 EdgeCat.exe、runtime 与每次组装出的
# EdgeCat-Portable-*/ 目录，全是产物。之前只排 runtime/exe，结果把组装出来的
# 临时树（含第三方 tkinter 的示例邮箱）一起扫了进去。
SKIP_RELPATHS = {"portable"}

PATTERNS = {
    "32位十六进制令牌": re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])"),
    "workers.dev 子域": re.compile(r"[a-z0-9][a-z0-9-]*\.workers\.dev"),
    "onrender 地址": re.compile(r"[a-z0-9][a-z0-9-]*\.onrender\.com"),
    "邮箱": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}
# 公开测试向量与 Cloudflare 官方通知地址，可公开
ALLOW = {
    "0388dace60b6a392f328c2b971b2fe78",
    "ab6e47d42cec13bdf53a67b21257bddf",
    "noreply@notify.cloudflare.com",
}


def _is_placeholder(host: str) -> bool:
    """示例域名（xxx / your- / example…）不是真实凭证，不该被拦。

    与 build_portable.py 同口径，另补充纯 x 的占位（xxxx.workers.dev）。
    """
    label = host.split(".")[0]
    if label and set(label) == {"x"}:
        return True
    return label in {"xxx", "your", "example", "demo", "abcd1234", "our"} \
        or label.startswith(("your-", "xxx-"))


def wanted(rel: str) -> bool:
    p = Path(rel)
    if set(p.parts) & SKIP_DIRS:
        return False
    if p.name in SKIP_NAMES:
        return False
    if p.suffix.lower() in SKIP_SUFFIX:
        return False
    if ".bak-" in p.name:
        return False
    relposix = rel.replace("\\", "/")
    for skip in SKIP_RELPATHS:
        if relposix == skip or relposix.startswith(skip + "/"):
            return False
    return True


def collect(root: Path) -> list[Path]:
    out = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        if wanted(rel):
            out.append(p)
    return sorted(out)


def scan(files: list[Path], root: Path) -> list[str]:
    """打包前体检：任一条目命中真实令牌/子域就中止，不生成 zip。"""
    hits: list[str] = []
    for f in files:
        if f.suffix.lower() not in {".py", ".md", ".txt", ".json", ".bat",
                                    ".js", ".spec", ".ps1", ".sh", ""}:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, rx in PATTERNS.items():
            for m in rx.findall(text):
                if m in ALLOW or "example.com" in m:
                    continue
                if label in ("workers.dev 子域", "onrender 地址") \
                        and _is_placeholder(m):
                    continue
                hits.append(f"{label}: {m}  <-  {f.relative_to(root)}")
    return hits


def manifest(version: str, count: int, raw: int) -> str:
    now = time.strftime("%Y-%m-%d %H:%M")
    return f"""EdgeCat 源码备份 v{version}
生成时间：{now}
文件数：{count}　原始大小：{raw:,} B

包含
  EdgeCat-v1.0.3/   产品源码（dist/client、dist/自建落点、docs、路由表白名单）
  tools/            构建脚本（build_pack.py / build_portable.py / 本脚本）与图标
  *.bat             构建与控制台入口
  开发说明.md

未包含（均可重建或不宜外带）
  tools/.buildenv/  PyInstaller 构建环境（35MB）；重建：pip install pyinstaller
  tools/.build/     构建中间物
  portable/         构建舞台：EdgeCat.exe、runtime/、组装出的 EdgeCat-Portable-*/
  __pycache__、*.pyc、*.log、.run/
  config.json、config.seed.json、.ip_cache、学习表.txt 等运行期与凭证文件

恢复成可构建状态
  1. 解压到任意目录；
  2. 从「便携版」复制 runtime/ 与 EdgeCat.exe 回 portable/；
  3. 需要重新生成 exe 时，用 tools/.buildenv（或自行 pip 安装 PyInstaller）执行
     构建-便携版.bat；
  4. 打包前把运行时版本号写回 dist/VERSION.txt。
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default="1.0.3")
    ap.add_argument("--dry-run", action="store_true",
                    help="只列清单与体检结果，不写 zip")
    a = ap.parse_args()

    files = collect(PROJ)
    if not files:
        print("[FAIL] 没有可打包的文件")
        return 1

    raw = sum(p.stat().st_size for p in files)
    print(f"[源码] 待归档 {len(files)} 个文件 / {raw / 1048576:.1f} MB")

    hits = scan(files, PROJ)
    if hits:
        print("[FAIL] 命中疑似敏感内容，已中止：")
        for h in hits[:20]:
            print("   -", h)
        return 1
    print("[源码] 敏感信息检查通过")

    if a.dry_run:
        for f in files[:40]:
            print("   ", f.relative_to(PROJ).as_posix())
        print("   …" if len(files) > 40 else "")
        return 0

    RELEASES.mkdir(parents=True, exist_ok=True)
    name = f"EdgeCat-源码-v{a.version}.zip"
    zpath = RELEASES / name
    if zpath.exists():
        zpath.unlink()

    root = f"EdgeCat-源码-v{a.version}"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=9) as z:
        for p in files:
            z.write(p, root + "/" + p.relative_to(PROJ).as_posix())
        # 说明文件直接写进包内，不在磁盘上留副本
        z.writestr(root + "/源码备份说明.txt",
                   manifest(a.version, len(files), raw))

    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
    (RELEASES / f"EdgeCat-源码-v{a.version}.sha256").write_text(
        f"{digest}  {name}\n", encoding="utf-8")

    with zipfile.ZipFile(zpath) as z:
        infos = z.infolist()
        bad = [i.filename for i in infos
               if any(ord(c) > 127 for c in i.filename)
               and not (i.flag_bits & 0x800)]
    print(f"[OK] {zpath}")
    print(f"     成员 {len(infos)} 个   压缩 {zpath.stat().st_size:,} B")
    print(f"     sha256 {digest}")
    if bad:
        print(f"[WARN] UTF-8 标志缺失 {len(bad)} 个：{bad[:3]}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
