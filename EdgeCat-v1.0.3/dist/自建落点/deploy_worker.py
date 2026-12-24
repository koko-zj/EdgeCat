# -*- coding: utf-8 -*-
"""一键把落点部署到「使用者自己的」Cloudflare 账号

设计前提：分发包不内置任何公共节点。每个使用者必须有自己的落点，
否则就是共用作者账号的资源（会被限流、且流量对节点主可见）。
本脚本把「注册 → 登录 → 部署 → 生成令牌 → 回填配置」压成一条命令。

做四件事：
    1. 检查 node / npx，必要时引导安装
    2. 调 wrangler 登录（浏览器里点一次 Allow）
    3. 部署 Worker，并确保 workers.dev 子域已注册（新账号必需）
    4. 生成 32 字节随机令牌写入 secret，再把地址与令牌写入 client/config.json
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

# 控制台输出统一锁定 UTF-8，避免 Windows 下 chcp 与 Python 默认编码不一致导致中文乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_DIR = os.path.join(os.path.dirname(HERE), "client")
CONFIG = os.path.join(CLIENT_DIR, "config.json")
NPM_CMD = "npx.cmd" if os.name == "nt" else "npx"
WRANGLER = [NPM_CMD, "--yes", "wrangler@4"]


def log(msg: str) -> None:
    print(msg, flush=True)


def fail(msg: str, code: int = 1) -> None:
    print(f"\n[失败] {msg}", flush=True)
    raise SystemExit(code)


# ---------------- wrangler 辅助 ----------------

def wrangler_run(args: list[str], input_text: str | None = None,
                 timeout: int = 300, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["CI"] = "true"
    env["NO_COLOR"] = "1"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        WRANGLER + args,
        cwd=HERE,
        capture_output=True,
        text=True,
        input=input_text,
        timeout=timeout,
        env=env,
    )


def wrangler_config_path() -> str | None:
    """wrangler 把 OAuth token 存在这里，不同平台路径不同"""
    cands = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        cands.append(os.path.join(appdata, "xdg.config", ".wrangler", "config", "default.toml"))
    home = os.path.expanduser("~")
    cands += [
        os.path.join(home, ".config", ".wrangler", "config", "default.toml"),
        os.path.join(home, ".wrangler", "config", "default.toml"),
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


def read_oauth_token() -> str:
    path = wrangler_config_path()
    if not path:
        return ""
    try:
        text = open(path, encoding="utf-8").read()
    except Exception:
        return ""
    try:
        import tomllib
        return str(tomllib.loads(text).get("oauth_token") or "")
    except Exception:
        m = re.search(r'oauth_token\s*=\s*"([^"]+)"', text)
        return m.group(1) if m else ""


def cf_api(token: str, method: str, path: str, body: dict | None = None) -> dict:
    url = "https://api.cloudflare.com/client/v4" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"success": False, "errors": [{"message": f"HTTP {e.code}"}]}
    except Exception as e:
        return {"success": False, "errors": [{"message": str(e)}]}


def ensure_account_id(token: str) -> str:
    d = cf_api(token, "GET", "/accounts")
    if d.get("success") and d.get("result"):
        return str(d["result"][0]["id"])
    # 退化：从 wrangler whoami 的文本里抓
    p = wrangler_run(["whoami"], timeout=120)
    m = re.search(r"([0-9a-f]{32})", p.stdout or "")
    if m:
        return m.group(1)
    fail("无法获取账号 ID，请确认 Cloudflare 登录已完成。\n" + (p.stdout or p.stderr or "")[-400:])


def ensure_subdomain(token: str, account: str) -> str:
    """新账号必须注册 workers.dev 子域，否则 deploy 会报错"""
    d = cf_api(token, "GET", f"/accounts/{account}/workers/subdomain")
    cur = (d.get("result") or {}).get("subdomain") if d.get("success") else None
    if cur:
        log(f"    workers.dev 子域已存在：{cur}")
        return cur

    for _ in range(4):
        cand = "edgecat-" + secrets.token_hex(3)
        r = cf_api(token, "PUT", f"/accounts/{account}/workers/subdomain", {"subdomain": cand})
        if r.get("success"):
            got = (r.get("result") or {}).get("subdomain") or cand
            log(f"    已注册 workers.dev 子域：{got}")
            return got
        msg = str((r.get("errors") or [{}])[0].get("message", ""))
        if "already" in msg.lower() or "exist" in msg.lower():
            # 并发/已存在，再查一次
            d2 = cf_api(token, "GET", f"/accounts/{account}/workers/subdomain")
            if d2.get("success") and (d2.get("result") or {}).get("subdomain"):
                return d2["result"]["subdomain"]
        log(f"    子域 {cand} 不可用（{msg[:60]}），重试...")
        time.sleep(1)
    fail("无法注册 workers.dev 子域。可能是账号未验证邮箱，请先到 Cloudflare 邮箱完成验证后重试。")


# ---------------- 主流程 ----------------

def main() -> None:
    log("=" * 58)
    log("  落点自动部署 · Cloudflare Workers")
    log("=" * 58)
    log("")

    if shutil.which(NPM_CMD) is None:
        fail("未找到 npx。请先安装 Node.js 18+（https://nodejs.org），安装后重开本窗口。")

    log("[1/6] 检查 wrangler（首次运行会下载，约 1-2 分钟）...")
    p = wrangler_run(["--version"], timeout=420)
    if p.returncode != 0:
        fail("wrangler 不可用：\n" + (p.stdout or p.stderr or "")[-500:])
    log(f"    {(p.stdout or '').strip()[:60]}")

    token = read_oauth_token()
    if not token:
        log("[2/6] 需要登录你的 Cloudflare 账号")
        log("      即将在浏览器打开授权页；若未自动打开，请手动复制控制台里的链接。")
        log("      注意：授权链接约 2 分钟内有效，请提前准备好登录。")
        log("")
        try:
            p = subprocess.run(
                WRANGLER + ["login", "--browser=false"],
                cwd=HERE, text=True, timeout=300,
                env={**os.environ, "CI": "", "NO_COLOR": "1"},
            )
        except subprocess.TimeoutExpired:
            fail("登录超时。请重新运行本脚本。")
        token = read_oauth_token()
        if not token:
            fail("登录未完成（未取到授权令牌）。请重新运行本脚本。")
    else:
        log("[2/6] 检测到已登录的 Cloudflare 账号，跳过登录")
    log("    授权已就绪")

    log("[3/6] 读取账号信息...")
    account = ensure_account_id(token)
    log(f"    account_id = {account[:8]}...")
    sub = ensure_subdomain(token, account)

    log("[4/6] 写入部署配置...")
    name = "etunnel-" + secrets.token_hex(3)
    landing_url = ""
    for raw in os.environ.get("LANDING_URLS", "").split() + os.environ.get("LANDING_URL", "").split():
        if raw.strip():
            landing_url = raw.strip()
            break
    toml = (
        "# 由部署脚本自动生成\n"
        f'name = "{name}"\n'
        'main = "tunnel-worker.js"\n'
        'compatibility_date = "2025-09-01"\n\n'
        "[vars]\n"
        'RELAY_HW_BYTES = "25165824"\n'
        + (f'LANDING_URL = "{landing_url}"\n' if landing_url else "")
        + "\n[observability]\n"
        "enabled = false\n"
    )
    with open(os.path.join(HERE, "wrangler.toml"), "w", encoding="utf-8") as f:
        f.write(toml)
    log(f"    Worker 名称：{name}")

    log("[5/6] 部署 Worker...")
    p = wrangler_run(["deploy"], timeout=420)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        fail("部署失败：\n" + out[-1200:])
    m = re.search(r"https://[\w.-]+\.workers\.dev", out)
    url = m.group(0) if m else f"https://{name}.{sub}.workers.dev"
    log(f"    已上线：{url}")

    log("[6/6] 生成访问令牌并写入 secret...")
    tunnel_token = secrets.token_hex(16)
    p = wrangler_run(["secret", "put", "TUNNEL_TOKEN"], input_text=tunnel_token, timeout=300)
    if p.returncode != 0:
        fail("写入 secret 失败：\n" + ((p.stdout or "") + (p.stderr or ""))[-800:])

    # 回填客户端配置
    cfg = {}
    if os.path.exists(CONFIG):
        try:
            cfg = json.loads(open(CONFIG, encoding="utf-8").read())
        except Exception:
            cfg = {}
    cfg.update({
        "upstream": f"ws://{url.split('://', 1)[1]}/tunnel2",
        "token": tunnel_token,
        "encrypt": True,
        "listen": cfg.get("listen") or "127.0.0.1:18888",
        "auto_ip": True,
    })
    os.makedirs(CLIENT_DIR, exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)

    log("")
    log("=" * 58)
    log("  部署完成")
    log("=" * 58)
    log(f"  Worker 地址   ws://{url.split('://', 1)[1]}/tunnel2")
    log("               （第一跳客户端 -> Worker：ws:// 走 80 端口，国内网络抗 SNI 阻断）")
    log(f"  访问令牌   {tunnel_token[:6]}...（已同时写入 client/config.json）")
    log("")
    log("  传输已启用 AES-128-GCM 应用层加密：即使走 80 端口，")
    log("  你访问的域名与令牌也不会以明文出现在线路上。")
    log("  注意：落点侧（第二跳 Worker -> 落点）必须使用 wss://，")
    log("  在 Worker 环境变量 LANDING_URL 里填 wss://<落点主机>/tunnel2。")
    log("=" * 58)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消。")
