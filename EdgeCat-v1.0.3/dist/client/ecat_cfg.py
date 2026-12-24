# -*- coding: utf-8 -*-
"""运行期配置放在哪 —— 一个地方说了算。

为什么不在程序目录
------------------
`config.json` 里带着隧道令牌（明文）。而程序目录是要被复制、打包、重装、
拷到另一台电脑的，令牌放在里面就等于跟着走。所以运行期配置一律放**本机
用户数据目录**：

    Windows : %LOCALAPPDATA%\\EdgeCat\\config.json
    其它    : ~/.config/EdgeCat/config.json

由此得到三条想要的性质：

* 拷贝/重新解压程序 → 不会带走令牌，新机器上是干净的「尚未安装」状态；
* 升级替换程序目录   → 令牌还在，不必重新申请、重填；
* 想手改             → 界面上「设置 → 打开配置文件夹」，或直接记事本打开。

程序目录里的 `config.json` 只在**旧版本兼容**时被读取：本机数据目录里没有
配置、程序目录里有，就读旧的（并可由界面一键搬到本机数据目录）。

本模块只依赖标准库，且被多个脚本 import，不要在这里引入任何项目内模块。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

APP_DIR = "EdgeCat"
CONFIG_NAME = "config.json"
# 预置配置模板：随程序目录一起分发。新机器上首次启动时自动就位，
# 省掉「装好还要再跑一遍向导」这一步。种子**常驻不删**——同一个压缩包
# 要能给多台机器用，搬走就等于只能用一次。
SEED_NAME = "config.seed.json"


def program_dir() -> Path:
    """程序里放代码的那个目录（dist/client）。"""
    return Path(__file__).resolve().parent


def user_dir() -> Path:
    """本机用户数据目录（不随程序目录复制而移动）。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / APP_DIR
        return Path.home() / "AppData" / "Local" / APP_DIR
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / APP_DIR


def legacy_cfg(legacy_dir: Path | None = None) -> Path:
    """旧版位置：程序目录里的 config.json。

    打包成 exe 后 ``__file__`` 指向临时解压目录，调用方应显式传入安装目录
    （界面就是这么做的），否则这里找不到旧配置。
    """
    return (Path(legacy_dir) if legacy_dir else program_dir()) / CONFIG_NAME


def cfg_path(create_dir: bool = False, legacy_dir: Path | None = None) -> Path:
    """当前生效的 config.json 路径。

    读取顺序：本机数据目录 → 程序目录（旧版）。两者都没有时返回本机
    数据目录下的路径，作为**新建**配置的落点。
    """
    target = user_dir() / CONFIG_NAME
    if target.exists():
        return target
    old = legacy_cfg(legacy_dir)
    if old.exists():
        return old
    if create_dir:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def ensure_local(legacy_dir: Path | None = None) -> tuple[Path, bool]:
    """把留在程序目录里的旧配置搬到本机数据目录（一次性）。
    返回 (生效路径, 是否发生了搬迁)。搬到一半失败时保留旧文件，
    宁可多留一份也不要把用户唯一的配置弄丢。
    """
    old = legacy_cfg(legacy_dir)
    new = user_dir() / CONFIG_NAME
    if new.exists() or not old.is_file():
        return cfg_path(legacy_dir=legacy_dir), False
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old, new)
        # 复制成功且内容一致才删旧文件
        if new.stat().st_size == old.stat().st_size:
            try:
                old.unlink()
            except OSError:
                pass
        return new, True
    except OSError:
        return old, False


def seed_path(legacy_dir: Path | None = None) -> Path:
    """预置配置模板的位置（与程序放在同一层）。"""
    return (Path(legacy_dir) if legacy_dir else program_dir()) / SEED_NAME


def apply_seed(legacy_dir: Path | None = None) -> tuple[Path, bool]:
    """本机还没有配置时，用程序目录的 config.seed.json 初始化一份。

    与 ``ensure_local`` 的差别只有一条：**不删除种子**。种子是随包分发的，
    同一个包可能被拷给多台机器，搬走一次就废了。

    返回 (生效路径, 是否做了初始化)。任何失败都退回原逻辑，不阻断启动。
    """
    target = user_dir() / CONFIG_NAME
    if target.exists():
        return cfg_path(legacy_dir=legacy_dir), False
    seed = seed_path(legacy_dir)
    if not seed.is_file():
        return cfg_path(legacy_dir=legacy_dir), False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed, target)
        return target, True
    except OSError:
        return cfg_path(legacy_dir=legacy_dir), False


def read_cfg() -> dict:
    p = cfg_path()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    # 顶层不是对象（手工改成数组/null 等）时同样退化成空配置，调用方才能安全 .get。
    return data if isinstance(data, dict) else {}


def harden(path: Path | str) -> None:
    """把含令牌的文件收紧到仅当前 Windows 用户可访问（icacls）。失败静默，不影响主流程。

    做法：去掉继承的 ACL（/inheritance:r），再只授予当前用户完全控制。
    非 Windows 或 icacls 不可用时不做事。
    """
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, creationflags=flags, check=False,
        )
    except Exception:
        pass


def write_cfg(cfg: dict) -> Path:
    """写入（必要时创建目录）。返回实际写入路径。"""
    p = cfg_path(create_dir=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, p)
    harden(p)
    return p


if __name__ == "__main__":  # 手工排查用：python ecat_cfg.py
    print("程序目录 :", program_dir())
    print("用户目录 :", user_dir())
    print("生效配置 :", cfg_path(), "(存在)" if cfg_path().exists() else "(不存在)")
