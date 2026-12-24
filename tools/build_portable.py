#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""组装 EdgeCat 便携版（内置 Python 运行时 + 双击启动的 exe）。

与 build_pack.py 的区别
----------------------
build_pack.py 打的是「标准版」：只有 .py 与 bat，用户自己装 Python。
本脚本打的是「便携版」：把官方嵌入式 Python、cryptography、tkinter 一起装进去，
用户解压即可双击 EdgeCat.exe，机器上完全不需要装 Python。

产物
----
    portable/EdgeCat-Portable-<ver>/        组装好的目录
    release-packs/EdgeCat-Portable-<ver>.zip 压缩包
    release-packs/EdgeCat-Portable-<ver>.sha256

用法
----
    python tools/build_portable.py --version 1.0.3
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent          # EdgeCat/tools
PROJ = HERE.parent                              # EdgeCat
SRC = PROJ / "EdgeCat-v1.0.3"                 # 标准版源目录
STAGE = PROJ / "portable"                       # 组装舞台
RUNTIME = STAGE / "runtime"
EXE = STAGE / "EdgeCat.exe"
# onedir 模式：PyInstaller 把解释器与依赖放在 exe 旁的 _internal/ 里。
# 与旧的 onefile 相比，启动时不再每次解压 30MB 到临时目录（实测省约 1.2s）。
INTERNAL = STAGE / "_internal"
RELEASES = PROJ.parent / "发布包"
# 私有包（带令牌、免配置）的落点：与「发布包」物理隔离。
# 发布目录里只允许出现干净产物，令牌产物一律写到这里，避免哪天顺手把
# 发布包整个打包上传时连令牌一起带走。
PRIVATE = PROJ / "私有"

SKIP_DIRS = {"__pycache__", ".run", ".git", ".pytest_cache", ".mypy_cache",
             ".build", ".buildenv", ".cache"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".tmp", ".spec"}
# 运行期产物与含令牌的配置绝不能进包
# .ip_cache：客户端优选边缘 IP 的缓存，里面有 {"ip":..,"host":"xxx.workers.dev"}，
# 等于把子域名写进包里；每次在本机跑过一次客户端它就会出现，不跳过必然打包失败。
SKIP_NAMES = {"config.json", "config.seed.json", "stop.flag", "gui_selftest.txt",
              "我的令牌-勿外传.txt", "setup_state.json", ".ip_cache",
              ".exit_cache", "traffic.json", "guard.log",
              # 学习表是**用户运行期产物**：里面记着访问过哪些站，还可能带
              # workers.dev 子域（敏感扫描会直接中止打包）。开发机跑过一次
              # 客户端它就会出现，绝不能跟着包发出去。
              "学习表.txt", ".学习表_ts.json"}

CONSOLE_BAT = r"""@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
title EdgeCat console mode
cd /d "%~dp0"

rem ---------------------------------------------------------------
rem  Console fallback. Use this when the graphical window does not
rem  start, or when you need to read the raw output of a failure.
rem  It runs the bundled runtime, not a system Python.
rem ---------------------------------------------------------------

if not exist "runtime\python.exe" (
    echo.
    echo   [ERROR] runtime\python.exe is missing.
    echo   The package was not fully extracted. Re-extract the ZIP.
    echo.
    pause
    exit /b 1
)

"runtime\python.exe" -u "dist\client\ecat_control.py" start
echo.
echo   Service stopped. Press any key to close.
pause >nul
"""


def ignore(_dir: str, names: list[str]) -> set[str]:
    out = set()
    for n in names:
        p = Path(n)
        if n in SKIP_DIRS or n in SKIP_NAMES:
            out.add(n)
        elif p.suffix.lower() in SKIP_SUFFIX:
            out.add(n)
        elif ".bak-" in n:
            out.add(n)
    return out


def step(msg: str) -> None:
    print(f"[便携版] {msg}")


def build_tree(version: str, seed_src: Path | None = None) -> Path:
    out = STAGE / f"EdgeCat-Portable-v{version}"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    step("复制应用文件")
    for item in SRC.iterdir():
        if item.name in SKIP_DIRS or item.name in SKIP_NAMES:
            continue
        # 用户 bat 一并带进便携版：它们会优先探测包内的 runtime\python.exe，
        # 找不到时才回退系统 Python，因此与"免安装"定位不冲突。
        dst = out / item.name
        if item.is_dir():
            shutil.copytree(item, dst, ignore=ignore)
        else:
            if item.suffix.lower() in SKIP_SUFFIX or ".bak-" in item.name:
                continue
            shutil.copy2(item, dst)

    if seed_src:
        # 私有包：把调用方显式指定的一份**已配置** config.json 打成
        # config.seed.json，首次启动由 ecat_cfg.apply_seed 复制到
        # %LOCALAPPDATA%。种子常驻不删，同一个包可给多台机器用。
        #
        # 关键约束（2026-12-13 起）：令牌不再从源码目录取。源码树里必须
        # 保持零令牌，否则任何一次 build_pack 都可能把它带进发布包。
        # 调用方须用 --seed-file 指向本机私有位置（如 V 盘的存档目录）。
        if not seed_src.is_file():
            raise SystemExit(f"[FAIL] --seed-file 指向的文件不存在：{seed_src}")
        step(f"放入私有预置配置（含令牌）：{seed_src}")
        dst_seed = out / "dist" / "client" / "config.seed.json"
        dst_seed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_src, dst_seed)

    step("复制内置运行时")
    if not RUNTIME.is_dir():
        raise SystemExit("[FAIL] 缺少 portable/runtime，请先准备运行时")
    shutil.copytree(RUNTIME, out / "runtime",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    step("放入图形入口")
    if not EXE.is_file():
        raise SystemExit("[FAIL] 缺少 portable/EdgeCat.exe，请先运行 PyInstaller")
    shutil.copy2(EXE, out / "EdgeCat.exe")
    # onedir 依赖目录：必须与 exe 同级，缺了 exe 根本起不来。
    if INTERNAL.is_dir():
        shutil.copytree(INTERNAL, out / "_internal", dirs_exist_ok=True)
    else:
        raise SystemExit("[FAIL] 缺少 portable/_internal，请用 --onedir 重新打包")

    step("生成控制台后路脚本")
    bat = out / "EdgeCat-控制台模式.bat"
    bat.write_bytes(CONSOLE_BAT.encode("ascii").replace(b"\n", b"\r\n"))

    # 运行残留（.run/ 里的 stop.flag、日志）绝不能跟着目录走：
    # stop.flag 存在时客户端一启动就自停，用户会以为"软件坏了"。
    step("清理运行残留")
    for junk in (out / ".run",):
        if junk.exists():
            shutil.rmtree(junk, ignore_errors=True)

    return out


def _is_placeholder(host: str) -> bool:
    """把文档与 help 文本里的示例域名和真实凭证区分开。

    代码里到处都有 ``xxx.workers.dev`` 这类写法，它们出现在 docstring、
    命令行 help 与 ask() 的默认值里，是给人看的格式示例。真正需要拦截的是
    「某个具体子域」，而不是「子域这个概念」。
    """
    label = host.split(".")[0]
    return label in {"xxx", "your", "example", "demo", "abcd1234", "our"} \
        or label.startswith(("your-", "xxx-"))


def scan_sensitive(root: Path, exempt: set[str] | None = None) -> list[str]:
    """只扫应用代码与文档。运行时里是第三方库，其自带测试向量不算泄露。

    为什么把 `runtime/`、`_internal/` 排除在「全量跑四个正则」之外：
    这两个目录是 Python 运行时、PyInstaller 引导与 Tcl/Tk、cryptography 等
    第三方库。它们自带大量公开邮箱（OpenSSL 的 appro@openssl.org、
    Tcl 的 patthoyts@users.sourceforge.net、tkinter 的示例邮箱）与
    编码表里的十六进制串（big5.enc 之类），这些**全都是公开的第三方内容**，
    与产品是否泄露无关。按原样全会命中，导致构建永远中止。
    真正要防的是本项目自己的应用文件泄露令牌/真实域名——那部分
    （dist、路由表、docs、README、bat）照旧用全部四条规则扫；
    对运行时目录只保留「真实子域/落点地址」这两条高价值规则。

    ``exempt`` 是相对 posix 路径白名单，只用于「私有包」——那种包是刻意
    携带令牌的私人物件，必须由调用方显式开启（见 ``--seed-file``）。
    """
    exempt = exempt or set()
    app_dirs = [root / "dist", root / "路由表", root / "docs"]
    vendor_dirs = [root / "runtime", root / "_internal", root / ".run"]
    files: list[tuple[Path, bool]] = []      # (路径, 是否第三方运行时)
    for d in app_dirs:
        if d.is_dir():
            files += [(p, False) for p in d.rglob("*") if p.is_file()]
    for d in vendor_dirs:
        if d.is_dir():
            files += [(p, True) for p in d.rglob("*") if p.is_file()]
    for name in ("README.txt",):
        p = root / name
        if p.is_file():
            files.append((p, False))
    files += [(p, False) for p in root.glob("*.bat")]

    token_rx = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
    workers_rx = re.compile(r"[a-z0-9][a-z0-9-]*\.workers\.dev")
    onrender_rx = re.compile(r"[a-z0-9][a-z0-9-]*\.onrender\.com")
    email_rx = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    # 公开的 AES 测试向量与 Cloudflare 官方通知地址，都属于可公开值
    allow = {
        "0388dace60b6a392f328c2b971b2fe78",
        "ab6e47d42cec13bdf53a67b21257bddf",
        "noreply@notify.cloudflare.com",
    }
    hits: list[str] = []
    for f, vendor in files:
        rel = f.relative_to(root).as_posix()
        if rel in exempt:
            continue
        try:
            raw = f.read_bytes()
        except OSError:
            continue
        # 二进制文件不做文本模式扫描：`errors="ignore"` 解码 DLL 会产生大量
        # 伪命中（如 OpenSSL 的 appro@openssl.org 在 libcrypto-3.dll 里
        # 被反复读出），既误报又拖慢构建。只扫真正以文本存放的文件。
        if b"\x00" in raw[:8192]:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="ignore")
        checks = [("workers.dev 子域", workers_rx), ("onrender 地址", onrender_rx)]
        if not vendor:
            checks = [("32位十六进制令牌", token_rx), ("邮箱", email_rx)] + checks
        for label, rx in checks:
            for m in set(rx.findall(text)):
                if m in allow or "example.com" in m:
                    continue
                if label in ("workers.dev 子域", "onrender 地址") and _is_placeholder(m):
                    continue
                hits.append(f"{label}: {m}  <-  {rel}")
    return hits


def make_zip(src: Path, version: str, name: str | None = None,
             dest: Path | None = None) -> tuple[Path, str]:
    target = dest or RELEASES
    target.mkdir(parents=True, exist_ok=True)
    zpath = target / (name or f"EdgeCat-Portable-v{version}.zip")
    if zpath.exists():
        zpath.unlink()

    root = f"EdgeCat-Portable-v{version}"
    count = 0
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                z.write(p, f"{root}/{p.relative_to(src).as_posix()}")
                count += 1

    # 注意：sha256 旁文件**不在这里写**。必须等 main() 里所有硬校验
    # （必需成员 / 无 config.json / 无 seed / 敏感信息）全部通过之后再写，
    # 否则校验失败删了 zip，却留下一个指向不存在 zip 的过期 sha256。
    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
    print(f"[便携版] {count} 个文件 -> {zpath.name}  {zpath.stat().st_size:,} B")
    return zpath, digest


def main() -> int:
    ap = argparse.ArgumentParser(description="组装 EdgeCat 便携版")
    ap.add_argument("--version", default="1.0.3")
    ap.add_argument("--seed-file", default="",
                    help="【私有包，发布勿用】指向一份已配置的 config.json（绝对路径），"
                         "它会被打成 config.seed.json 随包分发。产物写入 "
                         "私有/EdgeCat-Private-*.zip，不进 发布包。")
    a = ap.parse_args()

    seed_src = Path(a.seed_file) if a.seed_file else None
    t0 = time.time()
    out = build_tree(a.version, seed_src)
    print(f"[便携版] 目录就绪：{out}")

    seed_rel = "dist/client/config.seed.json"
    exempt = {seed_rel} if seed_src else set()
    hits = scan_sensitive(out, exempt)
    if hits:
        print("[便携版] 发现疑似敏感信息：")
        for h in hits[:20]:
            print("   ", h)
        raise SystemExit("[FAIL] 敏感信息检查未通过，已中止打包")
    if seed_src and (out / seed_rel).is_file():
        print("[便携版] 敏感检查放行 config.seed.json（私有包）")
        print("[便携版] 警告：此包含明文令牌，只放 私有/ 目录，不要上传或外发")
    else:
        print("[便携版] 敏感信息检查通过")

    total = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    n = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"[便携版] 未压缩 {n} 个文件 / {total / 1048576:.1f} MB")

    zpath, digest = make_zip(
        out, a.version,
        name=f"EdgeCat-Private-v{a.version}.zip" if seed_src else None,
        dest=PRIVATE if seed_src else None)
    sha_path = zpath.parent / (zpath.stem + ".sha256")

    def _fail(msg: str):
        """校验失败：删掉 zip 与可能残留的旧 sha256，不留过期产物。"""
        zpath.unlink(missing_ok=True)
        sha_path.unlink(missing_ok=True)
        raise SystemExit(msg)

    with zipfile.ZipFile(zpath) as z:
        infos = z.infolist()
        cn = [i for i in infos if any(ord(c) > 127 for c in i.filename)]
        bad_flag = [i.filename for i in cn if not (i.flag_bits & 0x800)]
        print(f"[便携版] 中文名成员 {len(cn)} 个，UTF-8 标志缺失 {len(bad_flag)} 个")
        if bad_flag:
            _fail(f"[FAIL] 中文名缺少 UTF-8 标志：{bad_flag[:4]}")
        must = ["EdgeCat.exe", "_internal/base_library.zip",
                "runtime/python.exe", "dist/client/ecat_gui.py",
                "dist/client/ecat_control.py", "dist/client/config.example.json",
                "路由表/白名单.txt", "README.txt",
                "EdgeCat-安装引导.bat", "EdgeCat-后台运行.bat", "EdgeCat-启动.bat",
                "EdgeCat-停止.bat", "EdgeCat-状态.bat", "EdgeCat-自检.bat",
                "EdgeCat-控制台模式.bat"]
        if seed_src:
            must.append(seed_rel)
        root = f"EdgeCat-Portable-v{a.version}/"
        missing = [m for m in must if root + m not in z.namelist()]
        if missing:
            _fail(f"[FAIL] 缺少必需成员：{missing}")
        if root + "dist/client/config.json" in z.namelist():
            _fail("[FAIL] 包内出现了 config.json（含令牌），必须排除")
        # 非私有包不许带 seed：发布目录里只允许干净产物
        if not seed_src and root + seed_rel in z.namelist():
            _fail("[FAIL] 发布包内出现了 config.seed.json（含令牌），必须排除")
        print("[便携版] 必需成员齐全，且未携带 config.json / config.seed.json")

    # 所有硬校验都过了才写 sha256 旁文件。
    sha_path.write_text(f"{digest}  {zpath.name}\n", encoding="utf-8", newline="\n")
    print(f"[便携版] sha256 {digest}")
    print(f"[便携版] 完成，用时 {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
