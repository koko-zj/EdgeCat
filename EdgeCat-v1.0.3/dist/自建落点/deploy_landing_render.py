#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把落点一键部署到 Render；加 --push-only 时只建仓库并推落点文件（给其它容器平台用）。

流程：
  1. 校验 GitHub PAT，创建（或复用）仓库（默认私有；要公开用 --public），推 6 个落点文件
  2. 校验 Render API Key，取 ownerId，创建 Web Service（Docker / free / singapore）
  3. 写入 TUNNEL_TOKEN 环境变量，轮询部署状态直到 live
  4. 打印可直接填进 wrangler.worker.toml 的 LANDING_URL

只推仓库、不部署 Render（Back4App Web Deployment / Cloady / ClawCloud 等容器平台）：
  python deploy_landing_render.py --github-token-file gh.txt --push-only [--repo edgecat-landing]
  --push-only 不读 Render Key；推完后到平台的 Dashboard 选择该仓库（Dockerfile 构建），
  具体字段与平台限制（例如 Back4App 免费版的临时 URL 只有 60 分钟）见 docs/07-落点平台选择与备选.md。

用法（推荐：密钥走文件，不落进命令历史）：
  python deploy_landing_render.py \
      --github-token-file <含 GitHub PAT 的文件> \
      --render-key-file  <含 Render API Key 的文件> \
      [--repo edgecat-landing] [--name edgecat-landing] \
      [--runtime python|docker] [--region singapore] [--token <自定义落点令牌>]

  也支持环境变量 GITHUB_TOKEN / RENDER_API_KEY，优先级：
  命令行 > --xxx-file > 环境变量。

注意：
  * Render 免费实例 15 分钟无流量会休眠，冷启动 30–50 秒。
  * region 创建后不可改。测速数据支持 singapore / oregon；不要选香港（OpenAI 不认）。
  * 落点不需要中国大陆可达——只有 Cloudflare Worker 会连它。
  * 落点平台不限于 Render：其它 Docker 平台复用同一个 GitHub 仓库，部署时要点见 docs/07。
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ["tunnel_server.py", "ws.py", "aesgcm.py", "target_policy.py", "Dockerfile", "requirements.txt"]


def log(msg: str) -> None:
    print(msg, flush=True)


class NetError(RuntimeError):
    """重试到上限仍失败的网络中断（不是 HTTP 业务错误）。"""


# 这些东西不能在部署中途把整条流程打死
# ------------------------------------
# 实测：从国内直连 api.github.com 时，前 5 个文件能传完，第 6 个 PUT 突然
# `RemoteDisconnected: Remote end closed connection without response` —— 链路
# 被中途掐断，而不是 GitHub 返回错误（HTTPError）。用户看到的是整段 traceback，
# 而实际上再试一次就好了。所以：可重试的异常与可重试的状态码分开列出，
# 每个请求最多 5 次、间隔递增。
_RETRY_ERRORS = (
    http.client.RemoteDisconnected,   # 对端无响应直接关连接（最常见）
    http.client.BadStatusLine,
    http.client.IncompleteRead,
    ConnectionResetError,
    ConnectionAbortedError,
    socket.timeout,
    TimeoutError,
    urllib.error.URLError,            # 连接被拒/DNS 抖动/TLS 中断都会被包成它
)
_RETRY_STATUS = {429, 500, 502, 503, 504}


def _backoff(attempt: int) -> float:
    return min(8.0, 1.5 * (2 ** (attempt - 1)))       # 1.5 / 3 / 6 / 8 / 8


def api(method: str, url: str, token: str, body=None, timeout: int = 60,
        tries: int = 5):
    """最小 JSON 请求器。Render 用 Bearer，GitHub 用 token 头。

    网络类失败自动重试（见 `_RETRY_ERRORS`），耗尽后抛 `NetError` —— 调用方
    需要能看到"是网络断了"而不是一屏 traceback。
    """
    data = json.dumps(body).encode() if body is not None else None
    host = url.split("/")[2] if "//" in url else url
    last: Exception | None = None

    for attempt in range(1, tries + 1):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("Content-Type", "application/json")
        if "api.github.com" in url:
            req.add_header("Authorization", f"token {token}")
            req.add_header("User-Agent", "EdgeCat-deployer")
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
        else:
            req.add_header("Authorization", f"Bearer {token}")

        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status = r.status
                raw = r.read().decode("utf-8", "replace")
            return status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            if e.code in _RETRY_STATUS and attempt < tries:
                log(f"  [{host}] HTTP {e.code}，{_backoff(attempt):.1f}s 后重试"
                    f"（{attempt}/{tries - 1}）")
                time.sleep(_backoff(attempt))
                continue
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"raw": raw}
        except _RETRY_ERRORS as e:
            last = e
            if attempt < tries:
                log(f"  [{host}] 连接被中断（{type(e).__name__}），"
                    f"{_backoff(attempt):.1f}s 后重试（{attempt}/{tries - 1}）")
                time.sleep(_backoff(attempt))
                continue
            break

    raise NetError(f"{method} {host} 连续 {tries} 次失败："
                   f"{type(last).__name__}: {last}")


# ---------------- GitHub ----------------

def gh_push(token: str, repo: str, public: bool = False) -> str:
    code, me = api("GET", "https://api.github.com/user", token)
    if code != 200:
        sys.exit(f"GitHub 令牌无效（HTTP {code}）：{me}")
    owner = me["login"]
    log(f"[github] 已认证：{owner}")

    # 默认建**私有**仓库：落点文件会带 TUNNEL_TOKEN（Render 环境变量由部署写入，
    # 仓库本身不该公开）。确实需要公开供他人查看时显式传 --public。
    code, r = api("POST", "https://api.github.com/user/repos", token,
                  {"name": repo, "private": not public,
                   "description": "egress landing for cloudflare worker tunnel",
                   "auto_init": True})
    if code == 201:
        log(f"[github] 已创建仓库 {owner}/{repo}")
    elif code == 422:
        log(f"[github] 仓库已存在，复用 {owner}/{repo}")
    else:
        sys.exit(f"创建仓库失败（HTTP {code}）：{r}")

    # 新建仓库默认分支可能是 main，等一秒让 auto_init 的提交落库
    time.sleep(2)

    for name in FILES:
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            sys.exit(f"缺少文件：{path}")
        with open(path, "rb") as f:
            content = base64.b64encode(f.read()).decode()
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{name}"
        # 已存在则先取 sha，再带 sha 更新，否则新建
        c0, cur = api("GET", url, token)
        body = {"message": f"add {name}", "content": content, "branch": "main"}
        if c0 == 200 and isinstance(cur, dict) and cur.get("sha"):
            body["sha"] = cur["sha"]
        c1, res = api("PUT", url, token, body)
        if c1 not in (200, 201):
            sys.exit(f"上传 {name} 失败（HTTP {c1}）：{res}")
        log(f"[github] 已上传 {name}")
    return f"https://github.com/{owner}/{repo}"


# ---------------- Render ----------------

def _find_service(key: str, name: str) -> str:
    """按名字找已有服务，返回 id；没有就返回空串。"""
    code, data = api("GET", "https://api.render.com/v1/services?limit=100", key)
    if code != 200 or not isinstance(data, list):
        return ""
    want = name.strip().lower()
    for item in data:
        svc = (item.get("service") if isinstance(item, dict) else None) or item
        if (svc.get("name") or "").strip().lower() == want:
            return svc.get("id") or ""
    return ""


def _set_env(key: str, sid: str, landing_token: str) -> None:
    """整表替换环境变量。PUT /env-vars 是"以本次提交为准"，正好用来纠错令牌。"""
    code, r = api("PUT", f"https://api.render.com/v1/services/{sid}/env-vars", key,
                  [{"key": "TUNNEL_TOKEN", "value": landing_token},
                   {"key": "PORT", "value": "10000"},
                   {"key": "PYTHON_VERSION", "value": "3.12.6"}])
    if code not in (200, 201):
        sys.exit(f"更新服务环境变量失败（HTTP {code}）：{r}")


def render_deploy(key: str, repo_url: str, landing_token: str, region: str,
                  name: str, runtime: str = "python") -> str:
    code, owners = api("GET", "https://api.render.com/v1/owners?limit=20", key)
    if code != 200:
        sys.exit(f"Render Key 无效（HTTP {code}）：{owners}")
    try:
        owner_id = owners[0]["owner"]["id"]
    except (KeyError, IndexError, TypeError):
        sys.exit(f"取 ownerId 失败，原始返回：{owners}")
    log(f"[render] ownerId = {owner_id}")

    body = {
        "type": "web_service",
        "name": name,
        "ownerId": owner_id,
        "repo": repo_url,
        "branch": "main",
        "autoDeploy": "yes",
        # PORT 必须显式给：Render 默认注入 10000（Dockerfile 里是 8080 兜底）。
        # 钉成 10000 让平台健康检查与进程监听一致，避免服务一直 502。
        "envVars": [
            {"key": "TUNNEL_TOKEN", "value": landing_token},
            {"key": "PORT", "value": "10000"},
            {"key": "PYTHON_VERSION", "value": "3.12.6"},
        ],
        "serviceDetails": {
            "env": runtime,
            "plan": "free",
            "region": region,
            "healthCheckPath": "/",
        },
    }
    if runtime == "docker":
        body["serviceDetails"]["envSpecificDetails"] = {
            "dockerfilePath": "./Dockerfile",
            "dockerContext": "./",
        }
    else:
        # 必须 native AES：纯 Python AES-GCM 吞吐只有 0.12 MB/s（实测），
        # 因此 build 必须装 cryptography；自检须返回 {"crypto":"native"}
        body["serviceDetails"]["envSpecificDetails"] = {
            "buildCommand": "pip install --no-cache-dir -r requirements.txt",
            "startCommand": "python -u tunnel_server.py --listen 0.0.0.0 --port $PORT",
        }
    code, svc = api("POST", "https://api.render.com/v1/services", key, body)
    if code == 402:
        sys.exit("Render 拒绝创建免费服务（HTTP 402）："
                 "该账号被要求先验证付款方式（Render 的账号策略，不是本软件要求）。\n"
                 "可选三条路：\n"
                 "  ① 换一个能建免费实例的 Render 账号，用它的 API Key 重跑；\n"
                 "  ② 到 Render → Billing 添加付款方式（免费实例 $0 扣款，仅验证）；\n"
                 "  ③ 用已有落点：重跑向导的落点步骤选「我已有落点地址」，填 wss://主机/tunnel2；\n"
                 "     或改用 Cloady / ClawCloud 等容器平台（见 docs/07）。")
    if code not in (200, 201):
        # 同名服务已存在时 Render 会拒绝创建。过去这里直接 sys.exit 让用户改名，
        # 于是"部署失败后重跑"永远卡在同一处，而且旧服务里可能还留着上次的令牌。
        # 现在改成复用：更新环境变量（令牌以本次为准）+ 触发一次新部署。
        sid = _find_service(key, name)
        if not sid:
            sys.exit(f"创建服务失败（HTTP {code}）：{svc}\n"
                     f"若提示名称重复，请加 --name 换一个名字后重试。")
        log(f"[render] 服务 {name} 已存在（id={sid}），复用并更新环境变量")
        _set_env(key, sid, landing_token)
        api("POST", f"https://api.render.com/v1/services/{sid}/deploys", key,
            {"clearCache": "do_not_clear"})
        log("[render] 已触发重新部署")
    else:
        sid = svc.get("service", {}).get("id") or svc.get("id")
        url = (svc.get("service") or svc).get("serviceDetails", {}).get("url") or ""
        log(f"[render] 服务已创建 id={sid}")

    # 轮询部署状态：live 才算成功；build_failed / canceled 立刻退出
    deadline = time.time() + 15 * 60
    last = ""
    while time.time() < deadline:
        time.sleep(15)
        c, d = api("GET", f"https://api.render.com/v1/services/{sid}/deploys?limit=1", key)
        status = ""
        if c == 200 and d:
            status = ((d[0].get("deploy") or {}).get("status")) or ""
        if status != last:
            log(f"[render] 部署状态：{status or '等待中'}")
            last = status
        if status == "live":
            break
        if status in ("build_failed", "update_failed", "canceled", "pre_deploy_failed"):
            sys.exit(f"部署失败（{status}），请在 Render 控制台看构建日志。")
    else:
        sys.exit("15 分钟内未变为 live，请到 Render 控制台确认。")

    # live 之后 url 才有值
    c, cur = api("GET", f"https://api.render.com/v1/services/{sid}", key)
    if c == 200:
        url = ((cur.get("serviceDetails") or {}).get("url")) or url
    return url.rstrip("/")


def _read_secret(value: str, path: str, env_name: str, label: str) -> str:
    """密钥来源优先级：命令行 --xxx > --xxx-file > 环境变量

    走文件是为了不把密钥写进命令历史 / 对话记录（argv 会被日志完整留存）。
    """
    if value:
        return value.strip()
    if path:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                got = f.read().strip()
        except OSError as e:
            sys.exit(f"读取{label}文件失败：{e}")
        if not got:
            sys.exit(f"{label}文件是空的：{path}")
        return got
    got = os.environ.get(env_name, "").strip()
    if got:
        return got
    sys.exit(f"缺少{label}。两种给法任选其一：\n"
             f"  1) 用对应的 --xxx-file 参数指向存有该密钥的文件（推荐）\n"
             f"  2) 设置环境变量 {env_name}\n"
             f"  3) 直接命令行传参（会留在历史里，不推荐）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--github-token", default="", help="GitHub PAT（repo 权限）")
    ap.add_argument("--github-token-file", default="", help="存放 GitHub PAT 的文件")
    ap.add_argument("--render-key", default="", help="Render API Key")
    ap.add_argument("--render-key-file", default="", help="存放 Render API Key 的文件")
    ap.add_argument("--repo", default="edgecat-landing")
    ap.add_argument("--name", default="edgecat-landing", help="Render 服务名（全局唯一）")
    ap.add_argument("--runtime", default="python", choices=["python", "docker"],
                    help="python=原生运行时（快），docker=自建镜像")
    ap.add_argument("--region", default="singapore",
                    choices=["singapore", "oregon", "ohio", "virginia", "frankfurt"])
    ap.add_argument("--token", default="", help="落点令牌，留空则自动生成")
    ap.add_argument("--public", action="store_true",
                    help="把新建的 GitHub 仓库设为公开（默认私有）")
    ap.add_argument("--push-only", action="store_true",
                    help="只创建/更新 GitHub 仓库并推落点文件，不部署 Render（供 Back4App / Cloady 等容器平台使用）")
    a = ap.parse_args()

    gh_token = _read_secret(a.github_token, a.github_token_file, "GITHUB_TOKEN", "GitHub 令牌")
    landing_token = a.token or secrets.token_hex(16)

    repo_url = gh_push(gh_token, a.repo, public=a.public)
    if a.push_only:
        print("\n" + "=" * 66)
        log(f"GitHub 仓库已就绪：{repo_url}")
        log("下一步（任选其一，均为 Dockerfile 构建）：")
        log("  Back4App：Dashboard → New Web Deployment → GitHub 选该仓库 →")
        log("            Port 填 8080、健康检查 /、环境变量 TUNNEL_TOKEN=<落点令牌>")
        log("            （免费版 URL 为临时地址、仅 60 分钟；限制见 docs/07）")
        log("  Cloady / ClawCloud / 其它容器平台：同样选该仓库，")
        log("            Port 8080、健康检查路径 /、环境变量 TUNNEL_TOKEN=<落点令牌>")
        log("验收：python landing_doctor.py --landing wss://<平台分配域名>/tunnel2 --landing-token <落点令牌>")
        log("       根路径 / 必须返回 {\"crypto\":\"native\"}（镜像已装 cryptography）")
        log("注意：--push-only 不部署 Render；要部署 Render 请去掉该参数并补 --render-key-file。")
        print("=" * 66)
        return

    rd_key = _read_secret(a.render_key, a.render_key_file, "RENDER_API_KEY", "Render Key")
    base = render_deploy(rd_key, repo_url, landing_token, a.region, a.name, a.runtime)

    host = base.replace("https://", "").replace("http://", "")
    print("\n" + "=" * 66)
    log(f"落点地址   https://{host}")
    # 令牌只在结尾提示里显示尾 4 位，避免日志/录屏/工单把完整令牌带出去。
    masked = f"…{landing_token[-4:]}" if len(landing_token) > 4 else "…"
    log(f"落点令牌   {masked}（完整值在 Render 的 TUNNEL_TOKEN 环境变量里）")
    log(f"LANDING_URL  wss://{host}/tunnel2     （落点只认 /tunnel2）")
    print("-" * 66)
    log("接着在 Worker 侧操作（只有一步）：")
    log("  把 wrangler.worker.toml 里的 LANDING_URL 填成上面那行，然后")
    log("  npx wrangler@4 deploy -c wrangler.worker.toml")
    log("最后验收：python verify_chain.py --worker <Worker 地址> --token <隧道令牌>")
    print("=" * 66)


if __name__ == "__main__":
    try:
        main()
    except NetError as e:
        print()
        log(f"✘ {e}")
        log("  这通常是链路被中途掐断，不是令牌或权限问题。仓库与 Render 服务都是")
        log("  幂等的：原样再跑一次即可，不会产生重复仓库或重复服务。")
        sys.exit(1)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:  # noqa: BLE001  界面上的 traceback 只会让人以为软件坏了
        print()
        log(f"✘ 部署中断：{type(e).__name__}: {e}")
        if os.environ.get("EDGECAT_DEBUG") == "1":
            import traceback
            traceback.print_exc()
        else:
            log("  设 EDGECAT_DEBUG=1 重跑可看到完整堆栈。")
        sys.exit(1)
