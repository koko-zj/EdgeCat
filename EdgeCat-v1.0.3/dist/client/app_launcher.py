# -*- coding: utf-8 -*-
"""单应用代理启动器 —— 只给指定程序注入 HTTP(S)_PROXY，不改全局环境变量。

为什么需要它
------------
「桌面应用接入」会把用户级 HTTP_PROXY / HTTPS_PROXY 写给之后启动的所有进程，
对大多数用户最省事；但它有两个代价：
  · 已经在运行的应用不会变，必须全部退出重开，甚至注销/重启 Explorer 才刷新；
  · 影响面是全局的，别的命令行工具、脚本也会看到这两个变量。

本模块生成一个很小的 .cmd 启动脚本：只在它拉起的子进程树里设置代理变量
（HTTP_PROXY / HTTPS_PROXY / NO_PROXY），不影响系统里的其它程序，也不需要
改注册表。适合单独给 Antigravity、ChatGPT Desktop、Claude Desktop 之类使用。

脚本只写 ASCII 注释与路径；编码跟随系统 ANSI（中文路径也能被 cmd 正确读取）。
系统 ANSI 表示不了目标路径时回退 UTF-8，并在脚本首行加 `chcp 65001`，
否则 cmd 会按 OEM 代码页读错路径。文件名在 ASCII 化后与原程序名不同
（例如中文程序名）时追加路径短哈希，避免多个中文 exe 都落到 app-EdgeCat.cmd
互相覆盖。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import env_proxy


def launcher_dir() -> Path:
    """启动脚本默认输出目录：%LOCALAPPDATA%\\EdgeCat\\launchers。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "EdgeCat" / "launchers"


def _safe_stem(exe_path: str) -> str:
    stem = Path(exe_path).stem.strip()
    stem = re.sub(r"[^0-9A-Za-z._-]+", "_", stem).strip("._-")
    return stem or "app"


def _cmd_path(path: str) -> str:
    """路径放进 `set "VAR=..."` 的安全形式：只转义 %（cmd 的变量展开符）。"""
    return os.path.abspath(path).replace("%", "%%")


def _launcher_name(exe: str) -> str:
    """脚本文件名：ASCII 名保留原样；被清洗过的（中文等）追加路径短哈希防撞名。"""
    raw = Path(exe).stem.strip()
    stem = _safe_stem(exe)
    if not raw or stem.lower() != raw.lower():
        digest = hashlib.md5(os.path.abspath(exe).lower().encode("utf-8")).hexdigest()[:4]
        stem = f"{stem}-{digest}"
    return f"{stem}-EdgeCat.cmd"


def build_launcher_script(exe_path: str, port: int = 18888,
                          no_proxy: str | None = None,
                          utf8: bool = False) -> str:
    """生成启动脚本内容（纯函数，不写盘，供测试）。

    utf8=True 时首行切到 65001 代码页；只在按系统 ANSI 编码写盘失败的
    回退路径里使用，目标路径含 ANSI 无法表示的字符时需要它。
    """
    target = _cmd_path(exe_path)
    proxy = f"http://127.0.0.1:{int(port)}"
    np = env_proxy.no_proxy_value() if no_proxy is None else str(no_proxy)
    lines = ["@echo off"]
    if utf8:
        lines.append("chcp 65001 >nul")
    lines += [
        "setlocal",
        "rem EdgeCat launcher: proxy variables for this app only.",
        f'set "TARGET={target}"',
        f'set "HTTP_PROXY={proxy}"',
        f'set "HTTPS_PROXY={proxy}"',
        f'set "http_proxy={proxy}"',
        f'set "https_proxy={proxy}"',
        f'set "NO_PROXY={np}"',
        f'set "no_proxy={np}"',
        'if not exist "%TARGET%" (',
        '  echo [EdgeCat] target not found: "%TARGET%"',
        '  pause',
        '  exit /b 1',
        ')',
        'start "" "%TARGET%" %*',
        "endlocal",
        "",
    ]
    return "\r\n".join(lines)


def write_launcher(exe_path: str, port: int = 18888,
                   out_dir: str | os.PathLike | None = None,
                   no_proxy: str | None = None) -> Path:
    """把启动脚本写到 launchers 目录（同名覆盖），返回脚本路径。"""
    exe = os.path.abspath(str(exe_path))
    if not exe.lower().endswith(".exe"):
        raise ValueError("请选择 .exe 程序")
    if not os.path.isfile(exe):
        raise FileNotFoundError(exe)
    out = Path(out_dir) if out_dir is not None else launcher_dir()
    out.mkdir(parents=True, exist_ok=True)
    dst = out / _launcher_name(exe)
    script = build_launcher_script(exe, port=port, no_proxy=no_proxy)
    # cmd.exe 按系统 ANSI 代码页读批处理；Windows 下用 mbcs 保证中文路径不乱码。
    enc = "mbcs" if os.name == "nt" else "utf-8"
    try:
        dst.write_text(script, encoding=enc, newline="")
    except UnicodeEncodeError:
        # ANSI 装不下路径：改用 UTF-8，并加 chcp 65001 让 cmd 按 UTF-8 读。
        script = build_launcher_script(exe, port=port, no_proxy=no_proxy, utf8=True)
        dst.write_text(script, encoding="utf-8", newline="")
    return dst


def _read_script_text(script_path: str | os.PathLike) -> str:
    """读启动脚本：写盘时按系统 ANSI（必要时 UTF-8+chcp），读回两种都试。"""
    raw = Path(script_path).read_bytes()
    for enc in ("mbcs" if os.name == "nt" else "utf-8", "utf-8", "utf-8-sig"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", "replace")


def parse_launcher_target(script_path: str | os.PathLike) -> str | None:
    """从生成的 .cmd 里还原目标 exe 路径（读 `set "TARGET=..."` 那一行）。"""
    try:
        text = _read_script_text(script_path)
    except OSError:
        return None
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith('set "target='):
            val = s[len('set "target='):].rstrip('"')
            if val:
                return val.replace("%%", "%")
    return None


def list_launchers(out_dir: str | os.PathLike | None = None) -> list[dict]:
    """枚举 launchers 目录里由本软件生成的启动脚本。

    返回按脚本名排序的列表，每项：
    ``{"script": Path, "target": str, "name": str, "exists": bool}``
    （读不出 TARGET 的 .cmd 不是本软件生成的，跳过。）
    """
    d = Path(out_dir) if out_dir is not None else launcher_dir()
    out: list[dict] = []
    try:
        if not d.is_dir():
            return []
        files = sorted(d.glob("*.cmd"), key=lambda p: p.name.lower())
    except OSError:
        return []
    for p in files:
        target = parse_launcher_target(p)
        if not target:
            continue
        # 显示名取目标程序名（"微信" / "Demo App"），而不是带哈希后缀的脚本名，
        # 总览快捷访问的小字才好看、也才能按宽度正常截断。
        try:
            shown = Path(target).stem or p.stem
        except (OSError, ValueError):
            shown = p.stem
        out.append({
            "script": p,
            "target": target,
            "name": shown,
            "exists": os.path.isfile(target),
        })
    return out


def custom_icon_path(script_path: str | os.PathLike) -> Path:
    """某个启动脚本的自定义图标位置（launchers/icons/<脚本名>.png）。"""
    p = Path(script_path)
    return p.parent / "icons" / (p.stem + ".png")


def set_custom_icon(script_path: str | os.PathLike, png_bytes: bytes) -> Path:
    """保存自定义图标（已验证的 PNG 字节）。"""
    dst = custom_icon_path(script_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(png_bytes)
    return dst


def clear_custom_icon(script_path: str | os.PathLike) -> None:
    try:
        custom_icon_path(script_path).unlink()
    except OSError:
        pass


def delete_launcher(script_path: str | os.PathLike) -> bool:
    """删除一个由本软件生成的启动脚本及其自定义图标。

    只接受位于默认 launchers 目录、扩展名为 .cmd 且含 `TARGET=` 的脚本，
    避免误删用户放在同目录的其它文件。返回是否真的删掉了脚本。
    """
    p = Path(script_path).resolve()
    base = launcher_dir().resolve()
    if p.suffix.lower() != ".cmd" or base not in p.parents:
        return False
    if not parse_launcher_target(p):
        return False
    clear_custom_icon(p)
    try:
        p.unlink()
        return True
    except OSError:
        return False
