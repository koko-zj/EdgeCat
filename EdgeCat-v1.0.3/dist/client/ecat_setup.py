#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""EdgeCat 安装引导（v1.0.3）。

设计原则
--------
1. 能自动的绝不让用户做：令牌生成、配置写入、部署调用、自启注册、启动验证全部自动。
2. 必须用户做的（注册账号、创建 API Token、授权）给出**精确到按钮**的路径，
   并在每一步立刻校验结果，避免"照着做完不知道对不对"。
3. 任何自动步骤失败都必须能降级到手动，且不丢失已填进度。
4. 全程可中断：进度写在 %LOCALAPPDATA%\EdgeCat\setup_state.json（不随程序目录），重新双击从断点继续。

为什么需要用户自己申请账号
--------------------------
本软件不内置任何公共节点。公共节点意味着别人的账号、别人的额度、别人的出口 IP，
共用会被限流、封禁，你的流量也经过他人的服务。因此分发包里不预置令牌与地址，
必须由使用者用自己名下的 Cloudflare（必需）和 Render（可选）资源搭建。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
import http.client
import urllib.error
import urllib.request
from pathlib import Path

from ecat_cfg import cfg_path, harden, user_dir   # 配置在本机数据目录，不随程序目录走

HERE = Path(__file__).resolve().parent          # .../dist/client
ROOT = HERE.parent.parent                       # 安装根
RUN = ROOT / ".run"
# 进度文件放本机用户数据目录，不再放程序目录的 .run：
# 中断时里面可能还留着令牌 / API Key，放在程序目录会随「压缩文件夹发给朋友」
# 一起被带走。这里与 config.json 同级（同一把 ACL），收尾清掉敏感键。
STATE = Path(user_dir()) / "setup_state.json"
_LEGACY_STATE = RUN / "setup_state.json"
CFG = Path(cfg_path())
EXAMPLE = HERE / "config.example.json"
LANDING_DIR = HERE.parent / "自建落点"
CONTROL = HERE / "ecat_control.py"
VERSION = (ROOT / "dist" / "VERSION.txt").read_text(encoding="utf-8").strip() \
    if (ROOT / "dist" / "VERSION.txt").is_file() else "1.0.3"

CF_API = "https://api.cloudflare.com/client/v4"
W = 66

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Windows 10+ 需要主动开启 VT 才能显示 ANSI 颜色；失败也无害
if os.name == "nt":
    os.system("")


# ============================ 输出 ============================

class C:
    OK = "\033[92m"
    WARN = "\033[93m"
    ERR = "\033[91m"
    INFO = "\033[96m"
    DIM = "\033[90m"
    B = "\033[1m"
    E = "\033[0m"


def line(ch="-"):
    print(ch * W)


def title(text: str) -> None:
    print()
    line("=")
    print(f"  {C.B}{text}{C.E}")
    line("=")


def step(no: int, total: int, text: str) -> None:
    print()
    print(f"{C.INFO}[{no}/{total}]{C.E} {C.B}{text}{C.E}")
    line("-")


def ok(text: str) -> None:
    print(f"  {C.OK}✔{C.E} {text}")


def warn(text: str) -> None:
    print(f"  {C.WARN}!{C.E} {text}")


def err(text: str) -> None:
    print(f"  {C.ERR}✘{C.E} {text}")


def info(text: str) -> None:
    print(f"  {C.DIM}{text}{C.E}")


def pause(text: str = "按回车继续…") -> None:
    try:
        input(f"\n  {text}")
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)


def ask(prompt: str, default: str = "", allow_empty: bool = False) -> str:
    while True:
        suffix = f" {C.DIM}[{default}]{C.E}" if default else ""
        try:
            v = input(f"  {prompt}{suffix}：").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if v:
            return v
        if default:
            return default
        if allow_empty:
            return ""
        warn("不能为空，请重新输入。")


def confirm(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        try:
            v = input(f"  {prompt} [{d}]：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if not v:
            return default
        if v in ("y", "yes", "是", "1"):
            return True
        if v in ("n", "no", "否", "0"):
            return False
        warn("请输入 y 或 n。")


def choose(prompt: str, options: list[str], default: int = 1) -> int:
    print()
    for i, o in enumerate(options, 1):
        print(f"    {C.B}[{i}]{C.E} {o}")
    print()
    while True:
        raw = ask(prompt, str(default))
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw)
        warn(f"请输入 1–{len(options)} 之间的序号。")


def open_url(url: str) -> None:
    try:
        os.startfile(url)          # type: ignore[attr-defined]
    except Exception:
        print(f"    请手动在浏览器打开：{url}")


# ============================ 进度持久化 ============================

def load_state() -> dict:
    # 兼容旧版放在 .run\setup_state.json 的进度：迁到本机用户目录后删掉旧文件，
    # 避免旧版残留（可能含令牌）继续留在程序目录。
    if not STATE.is_file() and _LEGACY_STATE.is_file():
        try:
            st = json.loads(_LEGACY_STATE.read_text(encoding="utf-8"))
        except Exception:
            st = {}
        if isinstance(st, dict) and st:
            try:
                save_state(st)
            except OSError:
                pass
        try:
            _LEGACY_STATE.unlink()
        except OSError:
            pass
        if isinstance(st, dict):
            return st
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def mask_token(tok: str) -> str:
    """日志/终端只显示尾 4 位，完整令牌只落盘不进日志。"""
    tok = str(tok or "")
    return "…" + tok[-4:] if len(tok) > 4 else "…"


def save_state(st: dict) -> None:
    """原子写进度文件：先写 .tmp 再 os.replace，避免中断时留下半截 JSON。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_name(STATE.name + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)
    # 进度文件在安装中途含 API Key 等敏感值，先收紧权限
    harden(STATE)


# 进度文件里不该留到安装结束后的敏感键：令牌、账号标识与各类 API Key。
# 安装完成后 config.json 里已有必要内容，进度文件只留非敏感项便于排查。
_SENSITIVE_STATE_KEYS = (
    "cf_token", "cf_account", "token", "upstream",
    "gh_token", "render_key", "landing_url",
    "workers_subdomain", "script_name", "landing_name",
)


def clear_state_sensitive(st: dict) -> None:
    """安装收尾时把进度文件里的敏感键清掉并回写；清不掉也不影响结果。"""
    changed = False
    for k in _SENSITIVE_STATE_KEYS:
        if k in st:
            st.pop(k, None)
            changed = True
    if changed:
        try:
            save_state(st)
        except OSError:
            pass


# ============================ 探测工具 ============================

def tcp_ok(host: str, port: int = 80, timeout: float = 6.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def dns_ok(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 80)
        return True
    except OSError:
        return False


def port_free(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def gen_token() -> str:
    """32 位十六进制。与 Worker secret、落点 env 必须完全一致。"""
    return secrets.token_hex(16)


# ============================ 环境自检 ============================

def check_env(st: dict) -> bool:
    step(1, 9, "环境自检")
    ok(f"Python {sys.version.split()[0]}  ({sys.executable})")
    if sys.version_info < (3, 10):
        err("Python 版本过低，需要 3.10 或更高。请安装新版本后重新运行。")
        return False

    # 加密后端：native 才会用到 OpenSSL，纯 Python 回退吞吐只有约 1/30
    backend = "未知"
    try:
        sys.path.insert(0, str(HERE))
        import aesgcm  # noqa: WPS433
        backend = getattr(aesgcm, "BACKEND", "未知")
    except Exception as exc:
        warn(f"无法导入 aesgcm：{exc}")

    if backend == "native":
        ok("加密后端 native（cryptography 可用，性能正常）")
    else:
        warn(f"加密后端 {backend}（缺少 cryptography，吞吐会明显下降）")
        if confirm("是否现在自动安装 cryptography？"):
            r = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "cryptography"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            if r.returncode == 0:
                ok("cryptography 安装完成")
            else:
                warn("自动安装失败。可稍后手动执行：")
                info(f'    "{sys.executable}" -m pip install cryptography')
        else:
            info("已跳过。软件仍可运行，但大文件传输会变慢。")

    # 外网连通性：只测到 Cloudflare 的 80 端口（客户端实际使用 80）
    if tcp_ok("1.1.1.1", 80, 5) or tcp_ok("cloudflare.com", 80, 6):
        ok("可访问 Cloudflare 网络（80 端口）")
    else:
        warn("暂时无法连接 Cloudflare 80 端口。若你正在使用其他代理，请先关闭再继续。")

    st["env_checked"] = True
    save_state(st)
    return True


# ============================ Cloudflare API ============================

# 单地址的时间预算。为什么不是"一个总超时"：
# 一个黑洞地址会把整个 socket timeout 吃光，用户看到的是"传了 3 分钟然后
# 握手超时"，而他以为是 44 KB 太大 —— 实际一个字节都还没发出去。
_CONNECT_TIMEOUT = 4.0      # 单地址 TCP 建连（国内到 CF RTT 约 200ms，4s 已含 1 次重传）
_HANDSHAKE_TIMEOUT = 5.0    # 单地址 TLS 握手（TLS1.3 正常 0.2–1.5s）
_MAX_ADDRS = 4              # 最多试 4 个地址：再多只是把"全网不通"拖得更难等

_openers: dict[str, urllib.request.OpenerDirector] = {}
# 上次握手成功的地址：(family, sockaddr)。下次同一个 host 先用它 ——
# getaddrinfo 每次返回的地址顺序都可能变，而黑洞与否是按地址的。向导里
# "传 token → 列账号 → 查子域 → 上传脚本"是四次独立连接，前三次成功记录下的
# 地址能让最关键的 44 KB 上传直接命中好地址，而不是重新赌一次顺序。
_GOOD_ADDR: dict[str, tuple[int, tuple]] = {}


class _FastHTTPSConnection(http.client.HTTPSConnection):
    """IPv4 优先、每个地址独立短超时的 HTTPS 连接。

    为什么必须这么绕（2026-12-13 实测，api.cloudflare.com）：
    DNS 同时给出 6 个 IPv4 与 6 个 IPv6，Windows 默认 IPv6 优先。国内宽带常见
    "有 IPv6 地址、但到 Cloudflare 某些边缘是黑洞"：
       2606:4700:300a::6813:c0b1  TCP 通、TLS 握手无任何响应
       2606:4700:300a::6813:c0ae  TCP 通、TLS 1.4s 成功
    裸 urlopen 的语义是"TCP 连上就不换地址了，一直等到 socket timeout"，向导里
    上传用的是 180s —— 于是表现为卡 3 分钟，最后 `_ssl.c:993 handshake operation
    timed out`（HTTP 0）。这与上传体积毫无关系，却最容易被读成"脚本太大"。

    修法：自己遍历地址（IPv4 在前），每个地址给独立的建连/握手预算，第一个成功
    就收工；握手完成后把 socket 超时恢复成请求级 timeout，否则后续 44 KB 的上传
    会被 6s 的限制打断。
    """

    def connect(self) -> None:      # noqa: D401 —— 覆盖父类，签名保持
        # 走代理时（set_tunnel）交给父类：隧道路径要发 CONNECT 并读 200，
        # 自己实现容易漏掉代理认证与 header 解析。
        if self._tunnel_host:
            super().connect()
            return

        try:
            infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        except OSError:
            raise

        # 排序优先级：上次成功的地址 → 其它 IPv4 → IPv6。
        # IPv4 优先不是禁用 IPv6：国内宽带常"有 v6 地址但对 CF 某些边缘黑洞"，
        # 而同一个域名下另一族地址往往是好的。
        good = _GOOD_ADDR.get(self.host)

        def _rank(a) -> int:
            if good is not None and (a[0], a[4]) == good:
                return 0
            return 1 if a[0] == socket.AF_INET else 2

        infos.sort(key=_rank)
        last: OSError | None = None
        for af, socktype, proto, _canon, sockaddr in infos[:_MAX_ADDRS]:
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(_CONNECT_TIMEOUT)
                sock.connect(sockaddr)
                sock.settimeout(_HANDSHAKE_TIMEOUT)
                self.sock = self._context.wrap_socket(
                    sock, server_hostname=self.host)
                # 握手完成 —— 恢复请求级超时，上传大包时才不会被 6s 掐断
                self.sock.settimeout(self.timeout)
                _GOOD_ADDR[self.host] = (af, sockaddr)
                return
            except OSError as exc:
                last = exc
                if good is not None and (af, sockaddr) == good:
                    _GOOD_ADDR.pop(self.host, None)      # 好地址坏了，别再信它
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last or OSError(f"所有地址均不可用：{self.host}")


class _FastHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_FastHTTPSConnection, req, context=self._context)


def _opener(direct: bool) -> urllib.request.OpenerDirector:
    """direct=True：忽略 HTTP(S)_PROXY 环境变量，强制直连。

    向导要访问的是 Cloudflare API，不该被本软件自己的代理污染：客户端半启动时
    18999 可能还没监听，握手必然失败，用户会以为是"网络坏了"。企业网络里直连
    不通时，第二次尝试换回默认（读环境代理）的 opener 兜底。
    直连 opener 缓存复用；代理 opener 每次新建 —— ProxyHandler 在构造时读环境
    变量，缓存会让"用户中途关了代理"这类变化失效。
    """
    key = "direct" if direct else "proxy"
    if direct and key in _openers:
        return _openers[key]
    proxy = urllib.request.ProxyHandler({} if direct else None)
    op = urllib.request.build_opener(
        proxy, _FastHTTPSHandler(context=ssl.create_default_context()))
    if direct:
        _openers[key] = op
    return op


def _explain(exc: BaseException) -> str:
    """把底层异常翻成用户能据此行动的短句。"""
    txt = str(exc)
    low = txt.lower()
    if "handshake" in low and "timed out" in low:
        return "TLS 握手超时：该地址被阻断或丢包（会自动换地址重试）"
    if "timed out" in low:
        return "连接超时"
    if "connection refused" in low or "10061" in txt:
        return "连接被拒绝：端口被防火墙拦了"
    if "certificate" in low or "ssl" in low and "verify" in low:
        return "证书校验失败：可能有中间人代理在拦截"
    if "name or service not known" in low or "getaddrinfo" in low:
        return "域名解析失败：检查 DNS"
    if "eof occurred" in low or "reset" in low:
        return "连接被重置"
    return txt[:120]


def cf_call(method: str, path: str, token: str, body=None, raw: bytes | None = None,
            ctype: str | None = None, timeout: int = 90,
            attempts: int = 2) -> tuple[int, dict]:
    url = CF_API + path
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if raw is not None:
        data = raw
        headers["Content-Type"] = ctype or "application/octet-stream"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)

    last: BaseException | None = None
    for attempt in range(attempts):
        # 第一次直连（避开本软件代理），最后一次退回环境代理兜底
        direct = attempt < attempts - 1
        try:
            with _opener(direct).open(req, timeout=timeout) as r:
                payload = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(payload) if payload.strip() else {})
        except urllib.error.HTTPError as exc:
            # 有状态码 = 连接是通的，是业务错误，重试没有意义
            body_txt = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body_txt)
            except Exception:
                return exc.code, {"raw": body_txt[:400]}
        except Exception as exc:        # noqa: BLE001
            last = exc
            if attempt + 1 < attempts:
                time.sleep(0.8 if attempt == 0 else 1.6)
                info(f"  连接中断（{_explain(exc)}），正在换一条路重试…")
    return 0, {"error": _explain(last) if last else "未知网络错误"}


def cf_errors(payload: dict) -> str:
    errs = payload.get("errors") or []
    if not errs:
        return str(payload.get("raw") or payload.get("error") or payload)[:300]
    return "；".join(f"{e.get('code')}: {e.get('message')}" for e in errs if isinstance(e, dict))


def cf_verify_token(token: str) -> bool:
    code, r = cf_call("GET", "/user/tokens/verify", token, timeout=30)
    if code == 200 and r.get("success"):
        ok("Cloudflare API Token 校验通过")
        return True
    err(f"Token 校验失败（HTTP {code}）：{cf_errors(r)}")
    return False


def cf_list_accounts(token: str) -> list[dict] | None:
    """查询令牌可见的 Cloudflare 账号列表（纯只读、绝不 input）。

    失败返回 None（原因已打印），成功返回账号列表（可能为空）。
    图形向导（ecat_setup_api）与命令行向导共用；这里曾把「多账号选择」
    塞进 cf_account_id 里调 input()，图形向导的 stdin 为空会直接退出，
    表现为校验卡住、没有可操作的账号选择 —— 查询与交互必须分开。
    """
    code, r = cf_call("GET", "/accounts?per_page=50", token, timeout=30)
    if code != 200 or not r.get("success"):
        err(f"读取账号列表失败（HTTP {code}）：{cf_errors(r)}")
        return None
    items = r.get("result") or []
    return [x for x in items if isinstance(x, dict) and x.get("id")]


def cf_account_id(token: str, account: str = "", allow_prompt: bool = True) -> str:
    """确定要部署的 Cloudflare 账号 ID（已选定的 account 优先）。

    account 非空时先核对它仍在当前令牌可见的列表内；allow_prompt=False
    或 stdin 不是交互终端时绝不调 input()，只报错并列出账号返回空串。
    """
    items = cf_list_accounts(token)
    if items is None:
        return ""
    if not items:
        err("该 Token 看不到任何账号。请确认 Token 的账号资源权限包含 Account。")
        return ""
    want = (account or "").strip()
    picked = next((x for x in items if str(x.get("id", "")) == want), None) if want else None
    if picked is None and want:
        warn("之前选择/指定的 Cloudflare 账号已不在当前令牌可见的账号列表中，请重新选择。")
    if picked is None and len(items) == 1:
        picked = items[0]
    if picked is not None:
        aid = str(picked.get("id", ""))
        ok(f"账号：{picked.get('name', '')}  ({aid[:8]}…)")
        return aid
    stdin = getattr(sys, "stdin", None)
    if not allow_prompt or not (stdin is not None and stdin.isatty()):
        err("检测到多个 Cloudflare 账号，但当前无法交互选择；"
            "请在图形向导的账号列表里点击选择，或改用命令行安装引导。")
        for i, x in enumerate(items, 1):
            info(f"  {i}. {x.get('name', '')}  ({x.get('id', '')})")
        return ""
    print()
    names = [f"{x.get('name', '')}  ({x.get('id', '')[:8]}…)" for x in items]
    idx = choose("检测到多个 Cloudflare 账号，请选择要部署的账号", names, 1)
    return str(items[idx - 1].get("id", ""))


def cf_ensure_subdomain(token: str, account_id: str, preferred: str) -> str:
    code, r = cf_call("GET", f"/accounts/{account_id}/workers/subdomain", token, timeout=30)
    sub = ((r.get("result") or {}).get("subdomain") or "").strip()
    if sub:
        ok(f"workers.dev 子域：{sub}")
        return sub

    print()
    info("该账号还没有 workers.dev 子域，需要创建一个（全局唯一，创建后不可改）。")
    info("建议用「你的名字 + 随机串」，例如：")
    info(f"    {preferred}")
    while True:
        want = ask("子域名（小写字母/数字/连字符，3–32 位）", preferred)
        want = re.sub(r"[^a-z0-9-]", "", want.lower())
        if len(want) < 3:
            warn("太短了，至少 3 位。")
            continue
        code, r = cf_call("PUT", f"/accounts/{account_id}/workers/subdomain", token,
                          {"subdomain": want}, timeout=30)
        if code in (200, 201) and r.get("success"):
            ok(f"子域已创建：{want}")
            return want
        err(f"创建失败（HTTP {code}）：{cf_errors(r)}")
        if "taken" in cf_errors(r).lower() or "10007" in cf_errors(r):
            warn("这个名字已被占用，换一个再试。")
        if not confirm("换个名字重试？"):
            return ""


def cf_deploy_worker(token: str, account_id: str, script: str, script_bytes: bytes,
                     token_value: str, landing_url: str) -> bool:
    meta = {
        "main_module": "worker.js",
        "compatibility_date": "2025-09-01",
        # 三条部署路径统一关掉 Workers 可观测性：wrangler.worker.toml 与
        # deploy_worker.py 生成的 toml 都是 enabled=false，向导走 API 部署
        # 这条路径此前却是 true，语义不一致。关掉可最小化日志留存；
        # 日志本来也只落在用户自己的 Cloudflare 账号里，不涉及第三方。
        "observability": {"enabled": False},
        "bindings": [{"type": "secret_text", "name": "TUNNEL_TOKEN", "text": token_value}],
    }
    if landing_url:
        meta["bindings"].append(
            {"type": "plain_text", "name": "LANDING_URL", "text": landing_url})

    boundary = "----EdgeCat" + secrets.token_hex(8)
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="metadata"\r\n'
        "Content-Type: application/json\r\n\r\n"
        + json.dumps(meta, ensure_ascii=False)
        + "\r\n"
    ).encode("utf-8")
    mid = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
        "Content-Type: application/javascript+module\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")

    # 大小按实际字节算：脚本 53 KB、压缩后仍是同样的 multipart 体积，
    # 写死"44 KB"会让用户在"脚本大小 53.3 KB"旁边看到另一个数字而对不上。
    info(f"正在上传 Worker 脚本（{len(script_bytes) // 1024} KB，需要 10–40 秒）…")
    code, r = cf_call("PUT", f"/accounts/{account_id}/workers/scripts/{script}",
                      token, raw=head + mid + script_bytes + tail,
                      ctype=f"multipart/form-data; boundary={boundary}", timeout=180)
    if code not in (200, 201) or not r.get("success"):
        err(f"上传失败（HTTP {code}）：{cf_errors(r)}")
        if code == 0:
            info("这通常是到 api.cloudflare.com 的连接/握手被阻断，不是脚本大小的问题。")
            info("可以直接重跑本向导（已填的内容都保留在原处），或先临时关掉其它代理再试。")
        return False
    ok(f"Worker 已部署：{script}")

    # 启用 workers.dev 路由（新脚本默认未暴露时访问会 404）
    code, r = cf_call("POST", f"/accounts/{account_id}/workers/scripts/{script}/subdomain",
                      token, {"enabled": True, "previews_enabled": False}, timeout=30)
    if code in (200, 201):
        ok("workers.dev 路由已启用")
    else:
        warn(f"启用 workers.dev 路由返回 HTTP {code}：{cf_errors(r)}（可忽略，通常已默认启用）")
    return True


# ============================ Render 落点 ============================

def deploy_render(token_value: str, gh: str, rk: str, name: str) -> tuple[bool, str]:
    script = LANDING_DIR / "deploy_landing_render.py"
    if not script.is_file():
        err(f"缺少落点部署脚本：{script}")
        return False, ""

    cmd = [sys.executable, "-u", str(script),
           "--github-token", gh, "--render-key", rk,
           "--token", token_value, "--name", name, "--repo", name,
           "--region", "singapore", "--runtime", "python"]
    print()
    info("正在创建 GitHub 仓库并部署 Render 服务，通常需要 3–10 分钟…")
    info("（Render 首次构建会安装依赖，请耐心等待，不要关闭窗口）")
    print()

    url = ""
    try:
        p = subprocess.Popen(cmd, cwd=str(LANDING_DIR), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", bufsize=1)
        assert p.stdout is not None
        for raw in p.stdout:
            txt = raw.rstrip()
            if txt:
                print(f"    {C.DIM}{txt}{C.E}")
            m = re.search(r"(wss?://[A-Za-z0-9.\-]+\.onrender\.com\S*)", txt)
            if m:
                url = m.group(1).rstrip("/")
        p.wait()
    except Exception as exc:
        err(f"调用部署脚本异常：{exc}")
        return False, url

    if p.returncode == 0 and url:
        ok(f"落点已就绪：{url}")
        return True, url
    if url:
        warn("脚本以非零码退出，但已拿到地址，稍后可再验证。")
        return True, url
    err(f"落点部署失败（退出码 {p.returncode}）")
    return False, ""


# ============================ 步骤：账号与地址采集 ============================

def guide_cloudflare_token() -> str:
    print()
    info("接下来需要你在 Cloudflare 创建一个 API Token。这是**你自己的**权限凭证，")
    info("只保存在本机，不会上传到任何地方（放在 %LOCALAPPDATA%\\EdgeCat）。")
    print()
    print(f"  {C.B}操作路径（约 2 分钟）{C.E}")
    print("    1. 登录 https://dash.cloudflare.com/")
    print("    2. 右上角头像 → My Profile → 左侧 API Tokens")
    print("    3. 点 Create Token → 找到 Custom token → Get started")
    print("    4. Token name 填：EdgeCat")
    print("    5. Permissions 加两条：")
    print(f"         {C.B}Account{C.E} · Workers Scripts · {C.B}Edit{C.E}")
    print(f"         {C.B}Account{C.E} · Account Settings · {C.B}Read{C.E}")
    print("    6. Account Resources 选：Include · 你的账号")
    print("    7. Continue → Create token → 复制那串字符！")
    print()
    info("注意：Token 只在创建后显示一次，关掉页面就再也看不到。")
    print()
    if confirm("打开了创建页面（会自动弹出浏览器）？", True):
        open_url("https://dash.cloudflare.com/profile/api-tokens")
    print()
    info("粘贴后按回车。输入的内容不会显示在屏幕上（防止被录屏/截图泄露）。")
    import getpass
    while True:
        try:
            tok = getpass.getpass("  API Token：").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if not tok:
            warn("不能为空。")
            continue
        if len(tok) < 20:
            warn("看起来太短了，Cloudflare Token 通常 40 位左右。确认后重试。")
            continue
        return tok


def guide_github_render() -> tuple[str, str]:
    print()
    info("落点部署需要两个凭证：GitHub（用来存放落点代码）与 Render（用来运行落点）。")
    print()
    print(f"  {C.B}一、GitHub Token（约 2 分钟）{C.E}")
    print("    1. 登录 https://github.com/")
    print("    2. 头像 → Settings → 左侧最下 Developer settings")
    print("    3. Personal access tokens → Tokens (classic) → Generate new token (classic)")
    print("    4. Note 填 EdgeCat，Expiration 选 90 days")
    print(f"    5. 勾选 {C.B}repo{C.E} 整个大类（会连带勾选子项）")
    print("    6. Generate token → 复制 ghp_ 开头的那串")
    print("       （不要用 Fine-grained Token：它不能新建仓库，下一步会失败）")
    print()
    if confirm("打开 GitHub Token 创建页？", True):
        open_url("https://github.com/settings/tokens/new?scopes=repo&description=EdgeCat")
    import getpass
    while True:
        gh = getpass.getpass("  GitHub Token（ghp_ 开头，输入不回显）：").strip()
        if gh.startswith("ghp_"):
            break
        if gh.startswith("github_pat_"):
            warn("这是 Fine-grained Token，不能新建仓库；请改用 Tokens (classic) 的 ghp_ 令牌。")
            continue
        warn("格式不对，应以 ghp_ 开头（classic Token）。")

    print()
    print(f"  {C.B}二、Render API Key（约 1 分钟）{C.E}")
    print("    1. 登录 https://dashboard.render.com/")
    print("    2. 右上角头像 → Account Settings → 左侧 API Keys → Create API key")
    print("    3. Name 填 EdgeCat；Workspace 选要部署落点的那个")
    print(f"    4. 权限至少勾 {C.B}Services：Read & write{C.E}（建服务、写环境变量、触发部署），")
    print(f"       {C.B}Workspaces：Read{C.E}（旧界面没有逐项权限时保留默认即可）")
    print("    5. Generate API key → 复制 rnd_ 开头的字符（只显示一次，部署完可撤销）")
    print()
    info("提示：多数账号无需绑卡即可创建免费实例。")
    info("      只有提示 402 时，才说明该账号被要求验证付款方式（$0 扣款，仅验证）。")
    print()
    if confirm("打开 Render API Keys 页面？", True):
        open_url("https://dashboard.render.com/u/settings#api-keys")
    while True:
        rk = getpass.getpass("  Render API Key（rnd_ 开头，输入不回显）：").strip()
        if len(rk) >= 20:
            break
        warn("看起来太短，请重新输入。")
    return gh, rk


def normalize_worker_url(raw: str) -> str:
    """把用户输入的各种写法统一成 ws://host/tunnel2 形式。"""
    s = raw.strip()
    s = re.sub(r"^https?://", "ws://", s, flags=re.I)
    s = re.sub(r"^wss://", "ws://", s, flags=re.I)
    if not s.startswith("ws://"):
        s = "ws://" + s
    host = s[len("ws://"):].split("/")[0]
    # 允许用户只填域名
    if "/" not in s[len("ws://"):]:
        return f"ws://{host}/tunnel2"
    path = s[len("ws://") + len(host):]
    if path.rstrip("/") in ("", "/tunnel", "/tunnel2"):
        return f"ws://{host}/tunnel2"
    return s


def normalize_landing_url(raw: str) -> str:
    """把用户输入的落点地址归一成 wss://host/tunnel2。

    2026-12-13 修：这里原本一律补 `/tunnel`，而落点（tunnel_server.py）从 v1.13
    起只认加密路径 `/tunnel2`，明文 `/tunnel` 会被当场拒绝。用户照界面上显示的
    地址去填 Worker 环境变量，落点就永远连不上 —— 表现为「AI 站点打不开」，
    但错误信息全指向令牌，极难排查。Worker 侧虽有自动纠正，但不能依赖它。
    """
    s = raw.strip()
    s = re.sub(r"^https?://", "wss://", s, flags=re.I)
    s = re.sub(r"^ws://", "wss://", s, flags=re.I)
    if not s.startswith("wss://"):
        s = "wss://" + s
    host = s[len("wss://"):].split("/")[0]
    if "/" not in s[len("wss://"):]:
        return f"wss://{host}/tunnel2"
    path = s[len("wss://") + len(host):]
    # /tunnel 与 /tunnel/ 都归到 /tunnel2；其它路径（自建落点等）原样保留
    if path.rstrip("/") in ("", "/tunnel"):
        return f"wss://{host}/tunnel2"
    return s


# ============================ 配置写入 ============================

def write_config(st: dict) -> bool:
    upstream = st.get("upstream", "")
    token = st.get("token", "")
    landing = st.get("landing_url", "")
    port = int(st.get("port") or 18888)

    if not upstream or not token:
        err("缺少 upstream 或 token，无法写入配置。")
        return False

    # 以示例模板为底，再叠加现有配置：重跑向导（换账号/换节点）不该把用户
    # 在界面里设过的严格出口、进程白名单、桌面接入开关等一并抹回默认值。
    cfg: dict = {}
    if EXAMPLE.is_file():
        cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    if CFG.is_file():
        try:
            _old = json.loads(CFG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _old = None
        if isinstance(_old, dict):
            cfg.update(_old)

    cfg["upstream"] = upstream
    cfg["token"] = token
    cfg["listen"] = f"127.0.0.1:{port}"
    no_landing = bool(st.get("landing_off"))
    cfg["landing_off"] = no_landing
    if landing and not no_landing:
        host = landing.split("://", 1)[-1].split("/")[0]
        cfg["landing_health"] = f"https://{host}/health"
    else:
        cfg["landing_health"] = ""

    # v1.21：公用中转（向导第 5 步「公用中转」）。一次点击就写完，不用任何输入。
    # 两个键必须一起落，少一个就会"点了但没用"：
    #   proxy_ip    -> 客户端在 /direct 入口带上 proxy=1
    #   landing_off -> 没有落点，选路别再去找一条不存在的隧道
    # v1.0.1 起 mux 已从 Worker 移除，客户端固定单流，不再写 mux 键。
    proxy_on = bool(st.get("proxy_ip"))
    cfg["proxy_ip"] = proxy_on
    cfg.pop("mux", None)
    if proxy_on:
        cfg["landing_off"] = True
        cfg["landing_health"] = ""
        # 公用中转全靠 /direct 这条腿；谁把 l2 设成 off，整条链就只剩一个不存在的
        # 落点，表现为"什么都打不开"。这里强制打开，避免开关与旧配置打架。
        cfg["l2"] = "auto"

    # v5：落点策略（三选一）+ 落点池。向导只产生一个落点，多落点由设置页追加。
    mode = str(st.get("landing_mode") or "").strip().lower()
    if mode not in ("landing", "proxyip", "auto", "off"):
        # 老调用方没传：按落点/中转的既有键推导，行为与 v4 一致
        mode = ("proxyip" if proxy_on
                else ("auto" if cfg.get("landing_health") else "off"))
    cfg["landing_mode"] = mode
    if mode == "off":
        # 明确跳过：不建落点，也不借公用反代。CF 站点打不开，这是用户的选择。
        cfg["proxy_ip"] = False
        cfg["landing_off"] = True
        cfg["landing_health"] = ""
    if cfg.get("landing_health"):
        cfg["landings"] = [cfg["landing_health"]]
        cfg["landing_primary"] = 0
    else:
        cfg.pop("landings", None)
        cfg["landing_primary"] = 0

    if CFG.is_file():
        bak = CFG.with_name(f"config.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(CFG, bak)
        info(f"原配置已备份：{bak.name}")

    # 数据目录可能还不存在（全新机器、或用户手动清空过 %LOCALAPPDATA%\EdgeCat）。
    # 不建目录直接写会抛 FileNotFoundError，向导此时已经备份完旧配置、看起来像
    # "写配置失败"，而磁盘上只留下一个 .bak —— 2026-12-13 线上就撞到过这一幕。
    CFG.parent.mkdir(parents=True, exist_ok=True)
    tmp_cfg = CFG.with_name(CFG.name + ".tmp")
    tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_cfg, CFG)
    harden(CFG)
    ok(f"配置已写入：{CFG}")

    # 令牌另存一份，便于用户换机/核对（仅本地）。
    # 2026-12-13 修：原来写在**程序目录**（ROOT）。用户跑完向导，程序目录里就多一个
    # 明文令牌文件；而"把便携版文件夹压缩发给朋友"是最常见的分享方式，等于连令牌
    # 一起发出去 —— 与本次清理的 config.seed.json 泄漏是同一个坑。改到本机数据目录。
    try:
        tokfile = user_dir() / "我的令牌-勿外传.txt"
        tokfile.parent.mkdir(parents=True, exist_ok=True)
        tokfile.write_text(
            "EdgeCat 令牌（敏感，勿分享/勿上传网盘）\n"
            f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"TUNNEL_TOKEN = {token}\n"
            "用途：客户端 config.json 的 token / Worker 的 TUNNEL_TOKEN / 落点的 TUNNEL_TOKEN\n"
            "三处必须完全一致，任何一处不同都会握手失败。\n",
            encoding="utf-8")
        harden(tokfile)
        info(f"令牌已另存：{tokfile}")
    except OSError as exc:
        # 存不下不影响主流程：配置已经写好了，用户仍可从设置页查看
        warn(f"令牌未能另存（{exc}），配置已写入，不影响使用")
    return True


# ============================ 启动与验证 ============================

def start_and_verify(st: dict) -> bool:
    port = int(st.get("port") or 18888)
    r = subprocess.run([sys.executable, "-u", str(CONTROL), "start", "--bg"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    for ln in (r.stdout or "").splitlines():
        print(f"    {C.DIM}{ln}{C.E}")

    deadline = time.time() + 50
    ready = False
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                ready = True
                break
        except OSError:
            time.sleep(1)

    if not ready:
        err(f"端口 127.0.0.1:{port} 在 50 秒内未就绪。")
        info(f"请查看日志：{RUN / 'live.log'}")
        return False
    ok(f"本地代理已监听 127.0.0.1:{port}")

    # 预热落点：Render 免费实例休眠后，首个请求要 20–40 秒唤醒，
    # 而客户端首字节预算是 15 秒——直接测站会失败一次，很容易被误判成"装坏了"。
    # 这里先单独把落点叫醒（保活请求允许等 50 秒），再跑真实站点测试。
    health = ""
    try:
        health = str(json.loads(CFG.read_text(encoding="utf-8")).get("landing_health") or "")
    except Exception:
        health = ""

    if health:
        info("预热落点（免费实例可能正在休眠，最长等 50 秒）…")
        t0 = time.time()
        try:
            req = urllib.request.Request(health, headers={"User-Agent": f"EdgeCat-setup/{VERSION}"})
            with urllib.request.urlopen(req, timeout=50) as resp:
                ok(f"落点已唤醒（HTTP {resp.status}，耗时 {time.time() - t0:.1f}s）")
        except Exception as exc:
            warn(f"落点预热未成功（{type(exc).__name__}）。首次访问 AI 站点可能需要重试一次。")

    # 走本地代理发真实请求，验证端到端链路
    proxy = f"http://127.0.0.1:{port}"
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    opener = urllib.request.build_opener(handler)

    tests = [
        ("https://www.baidu.com", "国内直连"),
        ("https://www.google.com/generate_204", "境外隧道"),
    ]
    all_ok = True
    for url, label in tests:
        try:
            req = urllib.request.Request(url, method="GET",
                                         headers={"User-Agent": f"EdgeCat-setup/{VERSION}"})
            with opener.open(req, timeout=30) as resp:
                ok(f"{label}：HTTP {resp.status}  ({url})")
        except urllib.error.HTTPError as exc:
            if exc.code in (204, 200, 301, 302):
                ok(f"{label}：HTTP {exc.code}  ({url})")
            else:
                warn(f"{label}：HTTP {exc.code}  ({url})")
                all_ok = False
        except Exception as exc:
            warn(f"{label}：失败（{type(exc).__name__}）  {url}")
            all_ok = False
    return all_ok


# ============================ 主流程 ============================

def main() -> int:
    st = load_state()

    title(f"EdgeCat v{VERSION}  安装引导")
    print("""
  这个软件把「本机 → Cloudflare Worker → 目标网站」串成一条加密隧道，
  再在本地开一个标准 HTTP 代理，让浏览器直接走它。

  你需要准备的账号：
    必需  · Cloudflare（免费）：提供 Worker，负责中转
    建议  · Render（免费）：提供落点，ChatGPT/Claude/Gemini 这类站必须经过它
            （只部署 Worker 也能用，但访问 AI 网站大多会失败）

  你的令牌和地址全部由本机生成/保存，不经过任何第三方服务器。
""")
    line()

    if CFG.is_file():
        print()
        warn("检测到已完成安装的 config.json。")
        mode = choose("要如何处理？", [
            "重新配置（保留原配置为备份）",
            "只重新启动并验证",
            "退出",
        ], 3)
        if mode == 3:
            return 0
        if mode == 2:
            start_and_verify(st)
            return 0
        if not confirm("确认重新配置？原配置会自动备份。", False):
            return 0

    if st.get("upstream") and st.get("token"):
        print()
        info(f"发现上次的进度：{st['upstream']}")
        if not confirm("沿用上次填写的令牌与地址？", True):
            st = {}

    # ---------- 1 环境 ----------
    if not check_env(st):
        return 1

    # ---------- 2 令牌 ----------
    step(2, 9, "隧道令牌")
    if st.get("token"):
        info(f"沿用已有令牌：{mask_token(st['token'])}（共 32 位）")
        if confirm("要重新生成一个新的令牌吗？", False):
            st["token"] = gen_token()
            ok(f"新令牌：{mask_token(st['token'])}（完整值已写入本机配置与令牌文件）")
    else:
        st["token"] = gen_token()
        ok(f"已自动生成令牌：{mask_token(st['token'])}（完整值已写入本机配置与令牌文件）")
    print()
    info("这是你自己设定的口令，同时写入客户端、Worker、落点三处。")
    info("不需要告诉任何人，也不要用别人的令牌。")
    save_state(st)

    # ---------- 3 Worker ----------
    step(3, 9, "Cloudflare Worker（必需）")
    wmode = st.get("worker_mode") or ""
    if not wmode:
        pick = choose("你的 Worker 打算怎么来？", [
            "自动部署到我的 Cloudflare 账号（推荐，全程自动）",
            "我已经有 Worker 地址，直接填写",
            "我先看手动部署步骤，稍后回来",
        ], 1)
        wmode = {1: "auto", 2: "manual_url", 3: "later"}[pick]
        st["worker_mode"] = wmode
        save_state(st)

    if wmode == "auto":
        if not st.get("cf_token"):
            st["cf_token"] = guide_cloudflare_token()
            save_state(st)
        if not cf_verify_token(st["cf_token"]):
            warn("Token 不可用。请重新创建，或改用手动填写地址。")
            st["worker_mode"] = "manual_url"
            save_state(st)
        else:
            # 已记录的账号也先核对（换过令牌或账号被移出后不能沿用旧 ID）
            aid = cf_account_id(st["cf_token"], st.get("cf_account") or "")
            if aid != (st.get("cf_account") or ""):
                st["cf_account"] = aid
                save_state(st)
            if not st.get("cf_account"):
                return 1
            if not st.get("script_name"):
                st["script_name"] = ask("Worker 名称（小写字母/数字/连字符）", "edgecat") \
                    .lower()
                st["script_name"] = re.sub(r"[^a-z0-9-]", "", st["script_name"]) or "edgecat"
                save_state(st)

    if wmode == "manual_url":
        cur = st.get("upstream", "")
        while True:
            raw = ask("Worker 地址（可只填域名，自动补 /tunnel2）", cur or "xxx.workers.dev")
            st["upstream"] = normalize_worker_url(raw)
            host = st["upstream"].split("://", 1)[1].split("/")[0]
            if tcp_ok(host, 80, 8):
                ok(f"域名可达：{host}")
                save_state(st)
                break
            if not dns_ok(host):
                warn("域名解析失败。若你的网络存在 DNS 污染，这属于正常现象，")
                warn("客户端启动时会直接连边缘 IP，不依赖 DNS。")
                if confirm("仍然使用这个地址？", True):
                    save_state(st)
                    break
            else:
                warn("80 端口连不上。请确认 Worker 已部署且地址正确。")
                if not confirm("重新输入？", True):
                    return 1

    if wmode == "later":
        print()
        info("手动部署命令（需要 Node.js）：")
        print(f'      cd "{LANDING_DIR}"')
        print("      npx wrangler@4 login")
        print(f'      npx wrangler@4 secret put TUNNEL_TOKEN -c wrangler.worker.toml')
        print(f'      npx wrangler@4 deploy -c wrangler.worker.toml')
        print()
        info("部署完成后重新运行本向导，选择「我已经有 Worker 地址」。")
        save_state(st)
        return 0

    # ---------- 4 落点 ----------
    step(4, 9, "Render 落点（强烈建议）")
    info("落点的作用：替你在境外发起最终连接。ChatGPT / Claude / Gemini 这类")
    info("Cloudflare 托管的站点，Worker 无法自己连过去，必须经过落点。")
    info("其它自建落点（Cloady / ClawCloud Run / Oracle ARM / VPS）可在图形安装向导")
    info("第 5 步切换平台查看分步指引，或按 docs/07 部署后回来选「我已有落点地址」。")
    print()
    lmode = st.get("landing_mode") or ""
    if not lmode:
        pick = choose("落点怎么来？", [
            "自动部署到我的 Render 账号（推荐）",
            "我已有落点地址，直接填写",
            "跳过（不建落点，AI 站点不保证能用）",
        ], 1)
        lmode = {1: "auto", 2: "manual_url", 3: "skip"}[pick]
        st["landing_mode"] = lmode
        save_state(st)

    if lmode == "auto":
        if not st.get("gh_token") or not st.get("render_key"):
            gh, rk = guide_github_render()
            st["gh_token"], st["render_key"] = gh, rk
            save_state(st)
        if not st.get("landing_name"):
            st["landing_name"] = f"edgecat-{secrets.token_hex(3)}"
            save_state(st)

    if lmode == "manual_url":
        cur = st.get("landing_url", "")
        raw = ask("落点地址（可只填域名，自动补 /tunnel2）", cur or "xxx.onrender.com")
        st["landing_url"] = normalize_landing_url(raw)
        ok(f"落点：{st['landing_url']}")
        save_state(st)

    if lmode == "skip":
        # 2026-12-13：与图形界面的「跳过」统一。以前 CLI 的跳过落到 landing_mode=off，
        # 而界面落到 proxyip —— 同一个词在两套向导里给出不同结果，用户按文档操作会对不上。
        # 统一为 proxyip：Worker 侧保留公用反代这条兜底腿，CF 站点至少有一线机会；
        # 但公用反代是第三方免费服务，AI 站点**不保证**能用，要稳只能建落点。
        st["proxy_ip"] = True
        st["landing_mode"] = "proxyip"
        print()
        warn("已跳过落点。可访问性说明：")
        info("  · 普通境外网站、YouTube、Google 搜索：正常")
        info("  · ChatGPT / Claude / Gemini / OpenAI API：走第三方公用反代（美国节点优先），")
        info("    能打开，但出口 IP 由大量用户共用，登录与风控类操作不保证")
        info("  · 前提：Worker 脚本需 v1.18.0 以上；旧脚本没有这个入口，境外站点会全超时")
        info("  · 要稳定访问 AI 站点：重新运行向导，选「自动部署」建落点")
    save_state(st)

    # ---------- 5 端口 ----------
    step(5, 9, "本地监听端口")
    port = int(st.get("port") or 18888)
    if port_free("127.0.0.1", port):
        ok(f"端口 {port} 可用")
    else:
        warn(f"端口 {port} 已被占用。")
        while True:
            p = ask("换一个端口（1024–65535）", "18889")
            if not p.isdigit() or not (1024 <= int(p) <= 65535):
                warn("端口号不合法。")
                continue
            if port_free("127.0.0.1", int(p)):
                port = int(p)
                ok(f"端口 {port} 可用")
                break
            warn(f"端口 {p} 也被占用。")
    st["port"] = port
    save_state(st)

    # ---------- 6 执行部署 ----------
    step(6, 9, "执行部署")
    need_landing = (lmode == "auto" and not st.get("landing_url"))
    need_worker = (wmode == "auto" and not st.get("upstream"))

    if need_landing:
        okr, url = deploy_render(st["token"], st["gh_token"], st["render_key"],
                                 st["landing_name"])
        if okr and url:
            st["landing_url"] = normalize_landing_url(url)
            save_state(st)
        else:
            warn("落点自动部署失败。可选择稍后手动补：")
            info("  1) 重新运行本向导选「已有落点地址」")
            info(f"  2) 或参考文档：docs/02-账号与凭证申请.md")
            if not confirm("继续（先只用 Worker 自连）？", True):
                return 1

    if need_worker:
        script_file = LANDING_DIR / "tunnel-worker.js"
        if not script_file.is_file():
            err(f"缺少 Worker 脚本：{script_file}")
            return 1
        landing_for_worker = st.get("landing_url", "")
        if cf_deploy_worker(st["cf_token"], st["cf_account"], st["script_name"],
                            script_file.read_bytes(), st["token"], landing_for_worker):
            sub = cf_ensure_subdomain(st["cf_token"], st["cf_account"],
                                      f"{st['script_name']}-{secrets.token_hex(2)}")
            if not sub:
                err("未能取得 workers.dev 子域，无法拼出访问地址。")
                return 1
            st["workers_subdomain"] = sub
            st["upstream"] = f"ws://{st['script_name']}.{sub}.workers.dev/tunnel2"
            ok(f"访问地址：{st['upstream']}")
            save_state(st)
        else:
            warn("自动部署未成功。请改用手动方式：")
            info("  重新运行本向导，选择「我已经有 Worker 地址」。")
            return 1

    if st.get("landing_url") and wmode == "auto" and st.get("upstream"):
        info("提示：若之后更换落点地址，需要在 Cloudflare 控制台把 LANDING_URL 变量改成新地址。")

    # ---------- 7 写配置 ----------
    step(7, 9, "生成配置文件")
    if not write_config(st):
        return 1

    auto = True
    if st.get("autostart") is None:
        print()
        auto = confirm("是否设置开机自动启动（登录 Windows 后在后台运行，无窗口）？", True)
        st["autostart"] = auto
        save_state(st)
    else:
        auto = bool(st["autostart"])

    if auto:
        r = subprocess.run([sys.executable, "-u", str(CONTROL), "autostart", "on"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        for ln in (r.stdout or "").strip().splitlines():
            ok(ln.strip())
    else:
        info("已跳过开机自启。需要时运行：EdgeCat-状态.bat 查看，或手动注册。")

    # ---------- 8 启动验证 ----------
    step(8, 9, "启动并验证")
    if not confirm("现在启动 EdgeCat 并做一次真实访问测试？", True):
        info("已跳过。稍后双击「EdgeCat-后台运行.bat」启动。")
        st["verified"] = False
        save_state(st)
        return 0
    good = start_and_verify(st)
    st["verified"] = good
    save_state(st)

    # ---------- 9 完成 ----------
    step(9, 9, "完成")
    if good:
        ok("安装完成，链路已验证可用。")
    else:
        warn("安装完成，但有项目未通过验证。请运行 EdgeCat-自检.bat 排查，")
        info("或查看 docs/09-故障排查.md。")

    print()
    print(f"  {C.B}日常使用只需要两个文件{C.E}")
    print("    EdgeCat-后台运行.bat   启动（无窗口）")
    print("    EdgeCat-停止.bat       停止并恢复代理")
    print("    EdgeCat-状态.bat       随时查看运行状态")
    print()
    print(f"  {C.B}配置与数据{C.E}")
    print(f"    {CFG}")
    print(f"    {ROOT / '路由表'}   （白名单 / 学习表，可手工编辑，3 秒生效）")
    print(f"    {RUN / 'live.log'}   （运行日志）")
    print()
    print(f"  {C.B}接下来建议阅读{C.E}")
    print("    docs/01-快速开始.md        五分钟上手")
    print("    docs/04-完整使用说明.md    原理、配置项、路由与落点")
    print("    docs/09-故障排查.md        打不开网站时按顺序自查")
    print()
    if st.get("upstream"):
        info(f"你的 Worker 地址：{st['upstream']}")
    if st.get("landing_url"):
        info(f"你的落点地址：  {st['landing_url']}")
    clear_state_sensitive(st)
    print()
    line("=")
    print(f"  {C.OK}EdgeCat v{VERSION} 安装流程结束{C.E}")
    line("=")
    return 0 if good else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n\n  已中断。进度已保存，可重新运行本向导继续。")
        sys.exit(130)
