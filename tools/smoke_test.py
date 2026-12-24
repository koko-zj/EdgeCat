# -*- coding: utf-8 -*-
"""EdgeCat 发布前冒烟测试（纯标准库，离线可跑）。

设计目标
--------
不依赖 pytest / 网络 / 任何账号，在「刚拉到源码、还没部署节点」的状态下
也能跑。分五组检查，任何一组 FAIL 都以退出码 1 结束，方便接 CI：

  1. 语法：所有项目 Python 文件 py_compile 通过；Worker JS 通过 node --check
  2. 残留：审核整改项（stealth / ai_exit / mux_landing 等）零命中
  3. 端口：兜底端口统一为 18888，不再落在 WinNAT 保留段 8888
  4. 传输：第一跳默认 ws://、第二跳强制 wss://（ normalize_* 纯函数单测）
  5. 产物：发布包 zip 的 sha256、必需成员、bat 数量、无泄露文件/真实子域

用法：
    python tools/smoke_test.py            # 全跑
    python tools/smoke_test.py --no-zip   # 只跑源码级检查（未构建时）

退出码：0 全通过；1 有 FAIL；2 仅 SKIP 之外无检查项（理论上不会出现）。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent       # 源码/
APP = ROOT / "EdgeCat-v1.0.3"
# 版本只从 VERSION.txt 读一处：升级版本时不必再在测试里到处找 1.0.3。
try:
    VERSION = (APP / "dist" / "VERSION.txt").read_text(encoding="utf-8").strip() or "0.0.0"
except OSError:
    VERSION = "0.0.0"
# 软件版本、发布包文件名与解压根目录统一为 1.0.3（PKG_VERSION），
# exe 版本资源仍断言 VERSION。
PKG_VERSION = "1.0.3"
RELEASES = ROOT.parent / "发布包"
WORKER_JS = APP / "dist" / "自建落点" / "tunnel-worker.js"

PASS = 0
FAIL = 0
SKIP = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(("  [PASS] " if cond else "  [FAIL] ") + label + (("  | " + detail) if detail else ""))


def skip(label: str, detail: str = "") -> None:
    global SKIP
    SKIP += 1
    print("  [SKIP] " + label + (("  | " + detail) if detail else ""))


def section(title: str) -> None:
    print("\n== " + title + " ==")


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def iter_project_py():
    """项目自己的 py 文件（排除第三方运行时、构建缓存）。"""
    for base in (APP, ROOT / "tools"):
        for dp, dn, fn in os.walk(base):
            dn[:] = [d for d in dn if d not in ("__pycache__", ".build", ".buildenv")]
            for f in fn:
                if f.endswith(".py"):
                    yield Path(dp) / f


def read_text(p: Path) -> str:
    b = p.read_bytes()
    if b"\x00" in b[:8192]:
        return ""
    return b.decode("utf-8", "ignore")


def get_default(path: Path, func: str, arg: str):
    """用 AST 取函数某个位置参数的默认值，避免 import 模块触发副作用。"""
    try:
        tree = ast.parse(read_text(path))
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
            args = node.args.args
            defaults = node.args.defaults
            shift = len(args) - len(defaults)
            for i, a in enumerate(args):
                if a.arg == arg and i >= shift:
                    try:
                        return ast.literal_eval(defaults[i - shift])
                    except Exception:
                        return None
    return None


def extract_func(path: Path, name: str, namespaces: dict | None = None):
    """从源码里抽出单个纯函数并在隔离命名空间 exec，避免 import 整个模块。"""
    try:
        tree = ast.parse(read_text(path))
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            ns = {"re": re, "os": os, "json": json}
            if namespaces:
                ns.update(namespaces)
            try:
                exec(compile(mod, str(path), "exec"), ns)
            except Exception:
                return None
            return ns[name]
    return None


PLACEHOLDER_LABELS = {"xxx", "your", "example", "demo", "abcd1234", "our", "myworker"}


def is_placeholder(host: str) -> bool:
    label = host.split(".", 1)[0].lower()
    return label in PLACEHOLDER_LABELS or label.startswith(("your-", "xxx-"))


# --------------------------------------------------------------------------
# 1. 语法
# --------------------------------------------------------------------------
def test_syntax() -> None:
    section("1. 语法编译")
    pys = list(iter_project_py())
    check("发现项目 Python 文件", len(pys) > 0, f"n={len(pys)}")
    bad = []
    for p in pys:
        try:
            py_compile.compile(str(p), doraise=True, cfile=os.path.join(
                tempfile.gettempdir(), "_ecat_smoke_%d.pyc" % abs(hash(str(p)))))
        except Exception as e:
            bad.append(f"{p.relative_to(ROOT)}: {e}")
    check("全部 Python 文件可编译", not bad, "; ".join(bad[:5]))

    if not WORKER_JS.is_file():
        check("Worker 脚本存在", False, str(WORKER_JS))
    elif shutil.which("node") is None:
        skip("Worker JS 语法检查", "本机无 node")
    else:
        tmp = Path(tempfile.gettempdir()) / "_ecat_smoke_worker.mjs"
        tmp.write_bytes(WORKER_JS.read_bytes())
        r = subprocess.run(["node", "--check", str(tmp)],
                           capture_output=True, text=True, timeout=60)
        check("Worker JS node --check 通过", r.returncode == 0,
              (r.stderr or "")[:160])
        try:
            tmp.unlink()
        except OSError:
            pass

    cfg = APP / "dist" / "client" / "config.example.json"
    try:
        json.loads(read_text(cfg))
        check("config.example.json 可解析", True)
    except Exception as e:
        check("config.example.json 可解析", False, str(e))


# --------------------------------------------------------------------------
# 2. 残留标记
# --------------------------------------------------------------------------
def test_residuals() -> None:
    section("2. 整改残留")
    patterns = {
        "stealth（B8）": re.compile(r"stealth", re.I),
        "ai_exit（B8）": re.compile(r"ai_exit", re.I),
        "privacy-policies（B8）": re.compile(r"privacy[-_]policies", re.I),
        "LANDING_MUX_URL（B4）": re.compile(r"LANDING_MUX_URL"),
        "mux_landing（B4）": re.compile(r"mux_landing"),
        "mux_v2（B4）": re.compile(r"mux_v2"),
    }
    texts = {}
    for p in APP.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".py", ".js", ".md", ".txt", ".json", ".toml", ".bat"):
            texts[p] = read_text(p)
    for label, rx in patterns.items():
        hits = [f"{p.relative_to(APP)}" for p, t in texts.items() if rx.search(t)]
        check(f"{label} 零命中", not hits, ", ".join(hits[:4]))

    # mux 客户端固定关闭：配置不再读取 mux 键
    tc = APP / "dist" / "client" / "tunnel_client.py"
    t = read_text(tc)
    check("tunnel_client 固定 MUX_ENABLED = False", "MUX_ENABLED = False" in t)
    check("tunnel_client 不再读 cfg['mux']", 'cfg.get("mux")' not in t)

    # 三条部署路径的可观测性必须一致为关（docs/10 无遥测承诺）
    setup = APP / "dist" / "client" / "ecat_setup.py"
    toml = APP / "dist" / "自建落点" / "wrangler.worker.toml"
    dw = APP / "dist" / "自建落点" / "deploy_worker.py"
    check("向导 API 部署 observability=false",
          '"observability": {"enabled": False}' in read_text(setup))
    check("wrangler.worker.toml observability=false",
          'enabled = false' in read_text(toml))
    check("deploy_worker 生成的 toml observability=false",
          '"enabled = false' in read_text(dw))


# --------------------------------------------------------------------------
# 3. 端口
# --------------------------------------------------------------------------
def test_ports() -> None:
    section("3. 端口统一（18888）")
    cfg = APP / "dist" / "client" / "config.example.json"
    try:
        data = json.loads(read_text(cfg))
        check("config.example.json listen=18888",
              data.get("listen") == "127.0.0.1:18888", str(data.get("listen")))
    except Exception as e:
        check("config.example.json listen=18888", False, str(e))

    cases = [
        (APP / "dist" / "client" / "apply_proxy.py", "_port_from_config", "default", 18888),
        (APP / "dist" / "client" / "env_proxy.py", "enable", "port", 18888),
    ]
    for path, func, arg, want in cases:
        got = get_default(path, func, arg)
        check(f"{path.name}:{func} 默认端口={want}", got == want, f"实际={got}")

    ls = APP / "dist" / "client" / "launch_silent.py"
    check("launch_silent 兜底端口 18888",
          'return "127.0.0.1", 18888' in read_text(ls))
    # 单实例锁必须在 port_open 之前
    t = read_text(ls)
    i_guard = t.find("guard = _single_instance()")
    i_port = t.find("if port_open(host, port)")
    check("单实例锁前置到 port_open 之前",
          i_guard > 0 and i_port > 0 and i_guard < i_port,
          f"guard@{i_guard} port_open@{i_port}")


# --------------------------------------------------------------------------
# 4. 传输层（纯函数）
# --------------------------------------------------------------------------
def test_transport() -> None:
    section("4. 传输层（第一跳 ws / 第二跳 wss）")
    setup = APP / "dist" / "client" / "ecat_setup.py"
    nw = extract_func(setup, "normalize_worker_url")
    nl = extract_func(setup, "normalize_landing_url")
    if nw is None or nl is None:
        check("抽出 normalize_* 纯函数", False, "AST 抽取失败")
        return
    check("抽出 normalize_* 纯函数", True)
    cases_w = [
        ("https://xxx.workers.dev", "ws://xxx.workers.dev/tunnel2"),
        ("xxx.workers.dev", "ws://xxx.workers.dev/tunnel2"),
        ("wss://xxx.workers.dev/tunnel", "ws://xxx.workers.dev/tunnel2"),
    ]
    cases_l = [
        ("https://example.onrender.com", "wss://example.onrender.com/tunnel2"),
        ("ws://example.onrender.com/tunnel", "wss://example.onrender.com/tunnel2"),
        ("example.onrender.com", "wss://example.onrender.com/tunnel2"),
    ]
    for raw, want in cases_w:
        try:
            got = nw(raw)
        except Exception as e:
            got = f"ERR:{e}"
        check(f"worker_url({raw}) == {want}", got == want, f"实际={got}")
    for raw, want in cases_l:
        try:
            got = nl(raw)
        except Exception as e:
            got = f"ERR:{e}"
        check(f"landing_url({raw}) == {want}", got == want, f"实际={got}")

    # Worker 侧第二跳必须强制 wss（回环除外）
    js = read_text(WORKER_JS) if WORKER_JS.is_file() else ""
    check("Worker landingUrl 强制 wss://",
          'u.protocol !== "wss:"' in js and 'isLoopback(u.hostname)' in js)


# --------------------------------------------------------------------------
# 5. 发布产物
# --------------------------------------------------------------------------
LEAK_NAMES = ("live.log", "watchdog.state", "stop.flag", "config.json",
              "config.seed.json", ".pyc", "__pycache__", ".run/")


def verify_zip(zp: Path, portable: bool) -> None:
    name = zp.name
    sf = zp.with_suffix(".zip.sha256")
    # sha256 旁文件名形如 EdgeCat-*.zip.sha256? 实际是 <stem>.sha256
    sf = zp.parent / (zp.stem + ".sha256")
    if not sf.is_file():
        check(f"{name}: 存在 .sha256", False)
    else:
        line = sf.read_text(encoding="utf-8").strip()
        parts = line.split()
        ok_fmt = len(parts) == 2 and parts[1] == name
        digest = parts[0] if parts else ""
        actual = hashlib.sha256(zp.read_bytes()).hexdigest()
        check(f"{name}: sha256 一致", ok_fmt and digest == actual,
              f"期望={digest[:12]} 实际={actual[:12]}")

    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
        root = name[:-4] + "/"
        bats = [n for n in names if n.lower().endswith(".bat")]
        want_bats = 7 if portable else 6
        check(f"{name}: bat 数量={want_bats}", len(bats) == want_bats, f"实际={len(bats)}")
        check(f"{name}: 无 .ps1", not any(n.lower().endswith(".ps1") for n in names))
        leaks = [n for n in names if any(k in n.lower() for k in LEAK_NAMES)]
        check(f"{name}: 无运行残留/配置泄露", not leaks, ", ".join(leaks[:4]))

        # build_portable / build_pack 按 --version 命名压缩包与解压根目录，
        # 目录名就是压缩包名去掉 .zip（软件版本仍由 VERSION 断言）。
        r = name[:-4] + "/"
        if portable:
            must = [r + m for m in (
                "EdgeCat.exe", "runtime/python.exe", "dist/client/config.example.json",
                "README.txt", "EdgeCat-安装引导.bat", "EdgeCat-停止.bat", "EdgeCat-自检.bat")]
        else:
            must = [r + m for m in (
                "dist/client/tunnel_client.py", "dist/client/ecat_gui.py",
                "dist/client/config.example.json", "README.txt", "EdgeCat-安装引导.bat")]
        missing = [m for m in must if m not in names]
        check(f"{name}: 必需成员齐全", not missing, ", ".join(missing))

        # 便携版 exe 必须带版本资源：VS_VERSION_INFO 里的字符串以 UTF-16LE
        # 存放，直接扫 exe 字节里的 VERSION。没有它说明构建忘了加
        # --version-file，Windows「详细信息」里版本号会是空的。
        if portable and r + "EdgeCat.exe" in names:
            exe_bytes = z.read(r + "EdgeCat.exe")
            has_ver = VERSION.encode("utf-16le") in exe_bytes
            check(f"{name}: exe 含版本资源 {VERSION}", has_ver)

        # 真实子域扫描（占位符不算泄露）
        rx = re.compile(r"[a-z0-9][a-z0-9-]*\.(?:workers\.dev|onrender\.com)")
        real = set()
        for n in names:
            if not n.lower().endswith((".py", ".js", ".md", ".txt", ".json", ".toml", ".bat")):
                continue
            t = z.read(n).decode("utf-8", "ignore")
            for host in rx.findall(t):
                if not is_placeholder(host):
                    real.add(host)
        check(f"{name}: 无真实子域", not real, ", ".join(sorted(real)[:4]))


def test_artifacts() -> None:
    section("5. 发布产物")
    if not RELEASES.is_dir():
        skip("发布包检查", "未找到发布目录（先跑 构建-便携版.bat）")
        return
    portable_zip = RELEASES / f"EdgeCat-Portable-v{PKG_VERSION}.zip"
    standard_zip = RELEASES / f"EdgeCat-v{PKG_VERSION}.zip"
    if not portable_zip.is_file():
        skip("便携版 zip 检查", "未构建")
    else:
        verify_zip(portable_zip, portable=True)
    if not standard_zip.is_file():
        skip("标准版 zip 检查", "未构建")
    else:
        verify_zip(standard_zip, portable=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=f"EdgeCat v{VERSION} 发布前冒烟测试")
    ap.add_argument("--no-zip", action="store_true", help="跳过发布产物检查")
    args = ap.parse_args()

    print(f"EdgeCat v{VERSION}（发布包 v{PKG_VERSION}）冒烟测试  ROOT=" + str(ROOT))
    test_syntax()
    test_residuals()
    test_ports()
    test_transport()
    if not args.no_zip:
        test_artifacts()
    else:
        skip("发布产物检查", "--no-zip")

    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}  SKIP={SKIP}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
