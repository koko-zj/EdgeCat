#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""EdgeCat 安装动作 API（无交互版本）。

为什么需要它
------------
`ecat_setup.py` 是面向人的问答式脚本（input / confirm / choose），图形界面
无法复用它的控制流：一旦某个环节弹 `input()`，界面就会永久卡住。
本文件把同一批**底层函数**（Cloudflare API、Render 部署、配置写入）
重新编排成「一次调用做一件事」的动作，参数走命令行，结果走一行
``@@RESULT@@`` JSON。底层实现仍然共用，避免两份逻辑逐渐漂移。

动作一览
--------
    env                                              环境自检
    token-gen                                        生成隧道令牌
    cf-check      --token T [--account A]            Cloudflare 令牌校验（多账号返回 need_account + accounts）
    cf-subdomain  --token T --account A [--name N]   查询/创建 workers.dev 子域
    cf-deploy     --token T --account A --script S --tunnel-token K [--landing U]
    render        --render-key K --gh-token G --tunnel-token K [--name N]
    push-landing  --gh-token G [--repo R]              只准备落点 GitHub 私有仓库（Cloady / ClawCloud 等）
    write-config  --upstream U --token K [--landing L] [--no-landing] [--proxy-ip] [--port P]
    warmup        --url U                            预热落点（抗休眠唤醒）
    verify        [--port P]                         端到端实测

输出约定
--------
* 进度行：普通 stdout 文本，调用方逐行读取即可展示
* 结果行：``@@RESULT@@{"ok": true, ...}``，永远是最后一行
* 退出码：0 成功 / 1 业务失败 / 2 参数错误

敏感参数（token / tunnel-token / gh-token / render-key）可不放命令行：
图形界面把它们放进环境变量 ``ECAT_API_SECRETS``（JSON，键为参数名），
本脚本读完立刻 pop，命令行只留非敏感参数。命令行直接传仍然兼容。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ecat_setup as S  # noqa: E402  (需要在 sys.path 调整之后导入)

ROOT = S.ROOT

# 去掉 ANSI 颜色：颜色是给人看终端的，进了图形界面的文本框只会变成乱码方块
for _attr in ("E", "DIM", "B", "U", "R", "G", "Y", "C", "M", "W"):
    if hasattr(S.C, _attr):
        try:
            setattr(S.C, _attr, "")
        except (AttributeError, TypeError):
            pass


def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def emit(ok: bool, **payload) -> int:
    """输出唯一结果行并给出退出码。"""
    data = {"ok": bool(ok)}
    data.update(payload)
    print("@@RESULT@@" + json.dumps(data, ensure_ascii=False))
    return 0 if ok else 1


def _slug(text: str, fallback: str, maxlen: int = 32) -> str:
    """Cloudflare / Render 的名字只接受小写字母、数字、连字符。"""
    s = re.sub(r"[^a-z0-9-]", "-", (text or "").strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-")[:maxlen]
    return s or fallback


# ============================ 动作：环境 ============================

def act_env(port: int = 0) -> int:
    py_ok = sys.version_info >= (3, 10)
    backend = "unknown"
    err = ""
    try:
        import aesgcm  # noqa: F401
        backend = getattr(aesgcm, "BACKEND", "unknown")
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"

    net = {}
    # 探针端口用独立名字：这里曾写成 `for ..., port in (...)`，循环变量把函数
    # 参数 port 遮蔽掉，循环结束它停在 443 —— 于是命令行传的端口被无视，
    # 界面反而多显示一行「端口 443」。
    for label, host, probe_port in (("cloudflare", "cloudflare.com", 80),
                                    ("pypi", "pypi.org", 443)):
        net[label] = S.tcp_ok(host, probe_port, 6)

    # 检测用户在「设置 → 本地端口」改过的端口，不再写死 18888。
    # 优先级：命令行显式传入 > 当前配置文件 > 默认值。显式传入时不读配置，
    # 免得把两个不同端口混在一行输出里让人困惑。
    wanted: list[int] = []
    if port:
        wanted.append(int(port))
    else:
        try:
            cfg = json.loads(Path(S.CFG).read_text(encoding="utf-8"))
            listen = str(cfg.get("listen", ""))
            if ":" in listen:
                wanted.append(int(listen.rsplit(":", 1)[1]))
        except (OSError, ValueError, TypeError):
            pass
    if not wanted:
        wanted.append(18888)

    ports = {}
    for p in dict.fromkeys(wanted):
        ports[str(p)] = S.port_free("127.0.0.1", p)

    print(f"  Python {sys.version.split()[0]}  ({sys.executable})")
    print(f"  加密后端 {backend}" + (f"  ({err})" if err else ""))
    for k, v in net.items():
        print(f"  网络 {k}: {'可连接' if v else '不可达'}")
    for p, free in ports.items():
        print(f"  端口 {p}: {'空闲' if free else '已被占用'}")

    # 硬门槛只有 Python 版本；加密后端不达标属于“能跑但慢”，交给界面提示
    return emit(py_ok,
                python=sys.version.split()[0],
                exe=sys.executable,
                backend=backend,
                backend_error=err,
                net=net,
                ports=ports,
                portable=bool((ROOT / "runtime" / "python.exe").is_file()),
                root=str(ROOT))


# ============================ 动作：令牌 ============================

def act_token_gen() -> int:
    tok = S.gen_token()
    print(f"  已生成令牌（{len(tok)} 位）")
    return emit(True, token=tok)


# ============================ 动作：Cloudflare ============================

def _cf_account_items(items: list[dict]) -> list[dict]:
    """把 Cloudflare /accounts 的原始条目整理成界面可点选的账号项。"""
    out: list[dict] = []
    for x in items:
        aid = str(x.get("id", "") or "")
        name = str(x.get("name", "") or "")
        out.append({"id": aid, "name": name,
                    "label": f"{name or '（未命名账号）'}  ({aid[:8]}…)"})
    return out


def act_cf_check(token: str, account: str = "") -> int:
    """校验令牌并确定部署账号（不交互）。

    令牌可见多个账号且未指定 --account 时，返回 need_account + accounts
    让图形向导展示列表点选；绝不能走 cf_account_id() 的 input() 分支 ——
    本脚本的标准输入是空串，input() 会直接抛 EOF 退出，界面只剩一行
    「请选择要部署的账号」却无处可输入。
    """
    if not token:
        return emit(False, error="令牌为空")
    print("  正在校验 Cloudflare 令牌…")
    if not S.cf_verify_token(token):
        return emit(False, error="令牌校验失败：权限不足、已失效，或不是 API Token")

    items = S.cf_list_accounts(token)
    if items is None:
        return emit(False, error="令牌有效，但读取账号列表失败（网络或账号权限不足）")
    if not items:
        return emit(False, error="令牌有效，但看不到任何账号（需包含 账户→账户设置→读取 权限）")

    accounts = _cf_account_items(items)
    want = (account or "").strip()
    picked = next((a for a in accounts if a["id"] == want), None) if want else None
    if want and picked is None:
        return emit(False, error="指定的 Cloudflare 账号不在该令牌可见的账号列表中",
                    accounts=accounts)
    if picked is None and len(accounts) == 1:
        picked = accounts[0]
    if picked is None:
        print(f"  检测到 {len(accounts)} 个 Cloudflare 账号，请选择要部署的账号：")
        for i, a in enumerate(accounts, 1):
            print(f"    {i}. {a['label']}")
        return emit(False, need_account=True, accounts=accounts,
                    error="检测到多个 Cloudflare 账号，请选择要部署的账号")

    aid = picked["id"]
    print(f"  账号：{picked['name']}  ({aid[:8]}…)")
    print(f"  账号 ID {aid}")
    code, r = S.cf_call("GET", f"/accounts/{aid}/workers/subdomain", token, timeout=30)
    sub = ((r.get("result") or {}).get("subdomain") or "").strip()
    if sub:
        print(f"  workers.dev 子域 {sub}")
    else:
        print("  该账号还没有 workers.dev 子域（下一步会自动创建）")
    return emit(True, account=aid, account_name=picked["name"],
                accounts=accounts, subdomain=sub)


def act_cf_subdomain(token: str, account: str, name: str) -> int:
    code, r = S.cf_call("GET", f"/accounts/{account}/workers/subdomain", token, timeout=30)
    sub = ((r.get("result") or {}).get("subdomain") or "").strip()
    if sub:
        print(f"  子域已存在：{sub}")
        return emit(True, subdomain=sub, created=False)

    want = _slug(name, "edgecat", 32)
    if len(want) < 3:
        return emit(False, error="子域名至少 3 位（小写字母、数字、连字符）")

    print(f"  正在创建子域 {want} …")
    code, r = S.cf_call("PUT", f"/accounts/{account}/workers/subdomain", token,
                        {"subdomain": want}, timeout=30)
    if code in (200, 201) and r.get("success"):
        print(f"  子域已创建：{want}")
        return emit(True, subdomain=want, created=True)

    detail = S.cf_errors(r)
    hint = "（该名称已被他人占用，换一个再试）" if "taken" in detail.lower() or "10007" in detail else ""
    return emit(False, error=f"创建失败（HTTP {code}）：{detail}{hint}")


def act_cf_deploy(token: str, account: str, script: str, tunnel_token: str,
                  landing: str) -> int:
    worker = S.LANDING_DIR / "tunnel-worker.js"
    if not worker.is_file():
        return emit(False, error=f"安装包缺少 Worker 脚本：{worker}")
    if not tunnel_token:
        return emit(False, error="缺少隧道令牌")

    script = _slug(script, "edgecat", 48)
    print(f"  脚本名 {script}")
    data = worker.read_bytes()
    print(f"  脚本大小 {len(data) / 1024:.1f} KB")

    if not S.cf_deploy_worker(token, account, script, data, tunnel_token, landing or ""):
        return emit(False, error="Worker 上传失败，详见上方输出")

    code, r = S.cf_call("GET", f"/accounts/{account}/workers/subdomain", token, timeout=30)
    sub = ((r.get("result") or {}).get("subdomain") or "").strip()
    if not sub:
        return emit(False, error="Worker 已上传，但账号没有 workers.dev 子域，无法生成访问地址")

    url = f"ws://{script}.{sub}.workers.dev/tunnel2"
    print(f"  访问地址 {url}")
    return emit(True, worker_url=url, script=script, subdomain=sub)


# ============================ 动作：Render 落点 ============================

def act_render(render_key: str, gh_token: str, tunnel_token: str, name: str) -> int:
    if not render_key or not gh_token:
        return emit(False, error="需要 Render API Key 与 GitHub Token")
    if not tunnel_token:
        return emit(False, error="缺少隧道令牌")

    svc = _slug(name, "edgecat-landing", 40)
    print(f"  服务名 {svc}（Render 上需全局唯一）")
    print("  部署通常需要 3–10 分钟，请勿关闭窗口…")
    ok, url = S.deploy_render(tunnel_token, gh_token, render_key, svc)
    if ok and url:
        return emit(True, landing_url=url.rstrip("/"), name=svc)
    return emit(False, error="落点部署未拿到地址，可稍后重试或手动部署", landing_url=url or "", name=svc)


def act_push_landing_repo(gh_token: str, repo: str) -> int:
    """只建/更新落点 GitHub 私有仓库（等价 deploy_landing_render.py --push-only）。

    Cloady / ClawCloud Run 等容器平台都从这个仓库构建镜像；向导里点「准备代码仓库」
    即可，用户不必自己敲命令。GitHub Token 走子进程环境变量，不出现在命令行。
    """
    if not gh_token:
        return emit(False, error="缺少 GitHub Token")
    script = S.LANDING_DIR / "deploy_landing_render.py"
    if not script.is_file():
        return emit(False, error=f"安装包缺少落点部署脚本：{script}")
    repo = _slug(repo, "edgecat-landing", 48)
    print(f"  仓库名 {repo}（不存在则新建私有仓库，已存在则更新落点文件）", flush=True)

    env = os.environ.copy()
    env["GITHUB_TOKEN"] = gh_token
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    repo_url = ""
    ok = False
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script), "--push-only", "--repo", repo],
            cwd=str(S.LANDING_DIR), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", bufsize=1, env=env)
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            print("  " + line, flush=True)
            m = re.search(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", line)
            if m:
                repo_url = m.group(0)
        rc = proc.wait()
        ok = rc == 0 and bool(repo_url)
    except Exception as exc:  # noqa: BLE001
        return emit(False, error=f"调用准备脚本失败：{exc}")

    if ok:
        print(f"  仓库已就绪：{repo_url}", flush=True)
        return emit(True, repo_url=repo_url, repo=repo)
    return emit(False, error="准备仓库失败，详见上方输出", repo=repo, repo_url=repo_url)


# ============================ 动作：写配置 ============================

def act_write_config(upstream: str, token: str, landing: str, port: int,
                     no_landing: bool = False, proxy_ip: bool = False,
                     landing_mode: str = "") -> int:
    if not upstream or not token:
        return emit(False, error="缺少 upstream 或 token")
    st = {"upstream": upstream, "token": token,
          "landing_url": "" if (no_landing or proxy_ip) else (landing or "").rstrip("/"),
          "landing_off": bool(no_landing or proxy_ip), "port": int(port or 18888),
          "proxy_ip": bool(proxy_ip),
          "landing_mode": landing_mode}
    if landing_mode == "proxyip" or proxy_ip:
        print("  落点策略：全走公用 PROXYIP（AI 站点优先美国节点，单流）")
    elif landing_mode == "off":
        print("  落点策略：跳过落点，只走 Worker 自连（/direct）")
    elif landing:
        print("  落点策略：自动分配（AI 站点走这个落点，其余按实测择优）")
    if not S.write_config(st):
        return emit(False, error="写配置失败，详见上方输出")
    return emit(True, path=str(S.CFG), port=int(port or 18888),
                landing_off=bool(no_landing or proxy_ip),
                proxy_ip=bool(proxy_ip),
                landing_health=("" if (no_landing or proxy_ip) else
                                (f"https://{landing.split('://', 1)[-1].split('/')[0]}/health"
                                 if landing else "")))


# ============================ 动作：预热与验证 ============================

def act_warmup(url: str) -> int:
    if not url:
        return emit(False, error="缺少落点地址")
    base = url.replace("wss://", "https://").replace("ws://", "http://").rstrip("/")
    target = base if base.endswith("/health") else base + "/health"

    print(f"  正在唤醒落点 {target}（冷启动最长约 50 秒）…")
    t0 = time.time()
    try:
        req = urllib.request.Request(target, headers={"User-Agent": "EdgeCat-warmup/1.0"})
        with urllib.request.urlopen(req, timeout=55) as resp:
            body = resp.read(300).decode("utf-8", "replace")
        dt = round(time.time() - t0, 2)
        print(f"  落点已响应（HTTP {resp.status}，{dt}s）")
        return emit(True, url=target, status=resp.status, seconds=dt, body=body)
    except Exception as exc:  # noqa: BLE001
        dt = round(time.time() - t0, 2)
        print(f"  预热失败（{dt}s）：{exc}")
        return emit(False, url=target, seconds=dt, error=str(exc))


# 站点实测的目标清单（v7：3 → 20）。
# 选站逻辑：国内 5 个用来验证"该直连的有没有被误送进隧道"，境外 15 个覆盖
# AI、开发、社交、视频、百科这几类用户最常撞墙的站。
# critical=True 的是判定"整条链路是否可用"的基准：
#   百度走直连 —— 分流规则是否生效；
#   Google 走隧道 —— 上游 Worker 是否活着；
#   ChatGPT / Claude / Gemini / OpenAI API 走 AI 分支 —— 落点或反代能不能出网。
# 2026-12-13 起把四个 AI 站全部升为基准站。此前只有 ChatGPT 是 critical，
# 于是 claude.ai 打不开时向导照样报"关键站点全部正常"，用户装完才发现。
# 其余的仍只作参考：Netflix、Telegram 这类站对机房 IP 有额外风控，
# 恒把它们算进 ok，会让每次实测都"红"，用户久而久之就不看这张表了。
VERIFY_TARGETS: list[tuple[str, str, bool]] = [
    ("百度", "https://www.baidu.com", True),
    ("哔哩哔哩", "https://www.bilibili.com", False),
    ("知乎", "https://www.zhihu.com", False),
    ("淘宝", "https://www.taobao.com", False),
    ("微博", "https://weibo.com", False),
    ("Google", "https://www.google.com/generate_204", True),
    ("YouTube", "https://www.youtube.com", False),
    ("ChatGPT", "https://chatgpt.com", True),
    ("Claude", "https://claude.ai", True),
    ("Gemini", "https://gemini.google.com", True),
    ("OpenAI API", "https://api.openai.com/v1/models", True),
    ("GitHub", "https://github.com", False),
    ("Hugging Face", "https://huggingface.co", False),
    ("X", "https://x.com", False),
    ("Reddit", "https://www.reddit.com", False),
    ("Wikipedia", "https://www.wikipedia.org", False),
    ("Netflix", "https://www.netflix.com", False),
    ("Spotify", "https://open.spotify.com", False),
    ("Telegram", "https://web.telegram.org", False),
    ("Cloudflare", "https://www.cloudflare.com", False),
]


def _wait_proxy_ready(port: int, deadline_s: float = 30.0) -> tuple[bool, float]:
    """等本地代理开始监听，返回 (是否就绪, 等待秒数)。

    为什么必须等：客户端冷启动要先优选边缘 IP。网络差时这段实测能跑 50 秒以上
    （2026-12-13 现场：spawn 后 56.2s 才监听），而向导在此之前就发出了 20 条探测。
    端口没开时每条探测都是**立刻**连接失败，于是拿到"20 站全灭、平均 2.06s"的结论，
    连走直连的百度都是红的 —— 这不是链路问题，是自己测早了。

    30 秒是"补漏"而不是主力等待：向导在上一步 `start --bg` 里已经最多等过 90 秒，
    走到这里还没监听，多半是真的起不来。给 30 秒兜住"刚起、差一点点"的情况，
    又不会让用户在一次失败后再干等一分多钟。
    """
    t0 = time.time()
    last_note = 0.0
    while time.time() - t0 < deadline_s:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=1.0):
                return True, round(time.time() - t0, 1)
        except OSError:
            pass
        waited = time.time() - t0
        if waited - last_note >= 5.0:
            last_note = waited
            print(f"  等待本地代理监听 127.0.0.1:{port} …（已等 {waited:.0f}s，"
                  f"冷启动首选边缘 IP 需要时间）", flush=True)
        time.sleep(0.4)
    return False, round(time.time() - t0, 1)


def _diagnose_upstream() -> dict:
    """诊断上游 Worker 域名本身是否可达 —— 与落点是否冷启动无关的那一层。

    为什么单独做：向导的失败文案此前只有一句"常见原因是落点仍在冷启动"。
    但 2026-12-13 的现场是另一回事 —— `xxx.workers.dev` 的 SNI 在所有
    Cloudflare 边缘都被 RST（同一 IP 上 `www.cloudflare.com` 却能握手），
    域名还被解析到 162.125.32.2 / 31.13.71.19 这类无关地址。
    这种时候无论重跑多少次向导、等多久落点，都不可能通，得换域名或等封锁缓解。
    把它测出来写进结论，用户才不会在错误的假设上反复折腾。
    """
    out: dict = {"host": "", "dns": [], "dns_ok": False, "tls_ok": False, "note": ""}
    try:
        cfg = _load_cfg_for_diag()
        raw = str(cfg.get("upstream") or "")
        host = re.sub(r"^wss?://", "", raw).split("/")[0].split(":")[0]
        if not host:
            out["note"] = "配置里没有 upstream"
            return out
        out["host"] = host
        try:
            infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            out["dns"] = sorted({i[4][0] for i in infos if ":" not in i[4][0]})[:6]
            out["dns_ok"] = bool(out["dns"])
        except OSError as exc:
            out["note"] = f"域名解析失败：{type(exc).__name__}"
            return out

        # 先用系统 DNS 的地址试，再挑两个 Cloudflare 公共边缘试 ——
        # 前者验"解析有没有被污染"，后者验"SNI 有没有被阻断"。
        trial: list[tuple[str, str]] = [(ip, host) for ip in out["dns"][:3]]
        trial += [("104.18.32.7", host), ("172.64.155.1", host)]
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        reasons: list[str] = []
        for ip, sni in trial:
            try:
                with socket.create_connection((ip, 443), timeout=6) as raw_sock:
                    with ctx.wrap_socket(raw_sock, server_hostname=sni):
                        out["tls_ok"] = True
                        out["note"] = f"经 {ip} 握手成功"
                        return out
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"{ip}:{type(exc).__name__}")
        out["note"] = "全部失败（" + "，".join(reasons[:4]) + "）"
        return out
    except Exception as exc:  # noqa: BLE001
        out["note"] = f"诊断本身出错：{type(exc).__name__}: {exc}"
        return out


def _load_cfg_for_diag() -> dict:
    """读本机 config.json；失败就返回空字典，绝不因诊断把验证搞崩。"""
    try:
        from ecat_cfg import cfg_path          # 延迟导入：验证不必依赖配置模块
        p = cfg_path()
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def act_verify(port: int) -> int:
    proxy = f"http://127.0.0.1:{int(port)}"

    # 先等端口：端口没开就探测，等于拿"20 站全灭"去冤枉链路。
    # 注意 `_wait_proxy_ready` 返回的是 (是否就绪, 等待秒数) 元组 —— 直接
    # `if not 元组` 会永远为假（非空元组恒真），必须解包。
    ready, waited = _wait_proxy_ready(port)
    if not ready:
        diag = _diagnose_upstream()
        print(f"  ✗ 本地代理在 {waited:.0f} 秒内没有开始监听 127.0.0.1:{port}", flush=True)
        print("    客户端可能仍在优选边缘 IP，也可能已退出；请看「诊断维护 → 运行日志」",
              flush=True)
        if diag.get("host"):
            print(f"    上游 Worker：{diag['host']}  解析 {diag['dns'] or '失败'}  "
                  f"TLS {diag['note']}", flush=True)
        return emit(False, reason="proxy_not_listening", port=int(port),
                    upstream=diag, results=[], passed=0, total=len(VERIFY_TARGETS),
                    critical_failed=[], average=0.0)

    def probe(target: tuple[str, str, bool]) -> dict:
        """单个站点：走本地代理访问一次，记下通/不通与耗时。

        每条探测单独建 opener —— 5 个线程共用同一个 opener 时，
        ProxyHandler 背后的连接与重定向状态是共享的，实测会互相串。
        """
        label, url, critical = target
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        t0 = time.time()
        item: dict = {"label": label, "url": url, "critical": critical}
        # 关键站点给更长的容忍：ChatGPT 首访要唤醒落点，15 秒常常不够
        timeout = 25 if critical else 15
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "EdgeCat-verify/1.0"})
            with opener.open(req, timeout=timeout) as resp:
                item.update(ok=True, status=resp.status)
        except urllib.error.HTTPError as exc:
            # 401/403/405 同样说明链路已通，只是目标拒绝匿名请求
            item.update(ok=True, status=exc.code)
        except Exception as exc:  # noqa: BLE001
            item.update(ok=False, error=str(exc)[:120])
        item["seconds"] = round(time.time() - t0, 2)
        return item

    print(f"  并发探测 {len(VERIFY_TARGETS)} 个站点（5 路并发，参考站 15 秒 / "
          f"关键站 25 秒）…", flush=True)
    # 先报清单：图形界面据此校准网格，两边清单将来不一致也不会错位
    print("@@SITES@@" + json.dumps([t[0] for t in VERIFY_TARGETS], ensure_ascii=False),
          flush=True)

    results: list[dict] = []
    # 5 路并发：20 个站串行跑，最坏 20×15 秒，用户会以为界面卡死。
    # 并发跑、按清单顺序印 —— 输出稳定，用户不用在乱序里找站点。
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(probe, t) for t in VERIFY_TARGETS]
        for fut in futures:
            item = fut.result()
            results.append(item)
            flag = "✓" if item["ok"] else "✗"
            print(f"  {flag} {item['label']:<12s} {item['seconds']:>6.2f}s"
                  f"  {item.get('status', '-')!s:>4}"
                  + ("" if item["ok"] else f"  {item.get('error', '')}"), flush=True)
            # 结构化行：图形界面靠它把结果填进「站点测速」网格
            print("@@SITE@@" + json.dumps(item, ensure_ascii=False), flush=True)

    ok_n = sum(1 for r in results if r["ok"])
    avg = round(sum(r["seconds"] for r in results) / max(1, len(results)), 2)
    critical_bad = [r["label"] for r in results if r["critical"] and not r["ok"]]
    print(f"  合计 {len(results)} 站：通 {ok_n}、不通 {len(results) - ok_n}，"
          f"平均 {avg}s；"
          + (f"关键站点失败：{'、'.join(critical_bad)}" if critical_bad
             else "关键站点全部正常"), flush=True)

    # 一站都不通时必须分开归因，否则用户只会收到"落点还在冷启动"这一句
    # 与事实无关的猜测。两种完全不同的病：
    #   ① 百度也不通 —— 本地代理在端口上但没在服务，或系统到 CF 的路整段断了；
    #   ② 只有境外站不通 —— 上游 Worker 域名本身连不上（被墙/被污染）。
    reason = ""
    diag: dict = {}
    if critical_bad:
        baidu = next((r for r in results if r["label"] == "百度"), None)
        all_dead = ok_n == 0
        if all_dead and baidu is not None and not baidu.get("ok"):
            reason = "proxy_not_serving"
            print("  ✗ 连百度都不通：问题在本地代理自身，不在落点。"
                  "详情见「诊断维护 → 运行日志」", flush=True)
        # 关键站失败就测上游：百度通、Google/ChatGPT 不通时，最可能的原因仍是
        # Worker 域名连不上，而这一点不测就说不清，用户只能反复重跑向导。
        de = _diagnose_upstream()
        diag = de
        if de.get("host"):
            print(f"  上游 Worker：{de['host']}  解析 {de['dns'] or '失败'}  "
                  f"TLS {de['note']}", flush=True)
        if not de.get("tls_ok") and not reason:
            reason = "upstream_unreachable"
            print("  ✗ 上游 Worker 域名握手失败：这不是落点冷启动的问题。"
                  "workers.dev 域名在境内常被按 SNI 阻断，"
                  "建议在 Cloudflare 上给它绑定自有域名后重新部署。", flush=True)
    return emit(not critical_bad, results=results, proxy=proxy, passed=ok_n,
                total=len(results), average=avg, critical_failed=critical_bad,
                reason=reason, upstream=diag)


# ============================ 入口 ============================

def main() -> int:
    _force_utf8_stdio()
    # 任何残留的 input() 都不该让图形界面挂死：给一个空的 stdin
    sys.stdin = io.StringIO("")

    ap = argparse.ArgumentParser(prog="ecat_setup_api", description="EdgeCat 安装动作 API")
    sub = ap.add_subparsers(dest="action", required=True)

    p = sub.add_parser("env")
    p.add_argument("--port", type=int, default=0)
    sub.add_parser("token-gen")

    p = sub.add_parser("cf-check")
    p.add_argument("--token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--account", default="", help="多账号时指定要部署的账号 ID")

    p = sub.add_parser("cf-subdomain")
    p.add_argument("--token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--account", required=True)
    p.add_argument("--name", default="")

    p = sub.add_parser("cf-deploy")
    p.add_argument("--token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--account", required=True)
    p.add_argument("--script", default="edgecat")
    p.add_argument("--tunnel-token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--landing", default="")

    p = sub.add_parser("render")
    p.add_argument("--render-key", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--gh-token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--tunnel-token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--name", default="edgecat-landing")

    p = sub.add_parser("push-landing")
    p.add_argument("--gh-token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--repo", default="edgecat-landing")

    p = sub.add_parser("write-config")
    p.add_argument("--upstream", required=True)
    p.add_argument("--token", default=None, help="可经 ECAT_API_SECRETS 传入")
    p.add_argument("--landing", default="")
    p.add_argument("--no-landing", action="store_true",
                   help="无落点模式：只走 Worker 自连，不写 landing_health")
    p.add_argument("--proxy-ip", action="store_true",
                   help="不建落点时的兜底：直连失败改走公用反代（proxy_ip=true）")
    p.add_argument("--landing-mode", default="",
                   choices=["", "landing", "proxyip", "auto", "off"],
                   help="落点策略：landing 全走落点 / proxyip 全走反代 / auto 自动分配"
                        " / off 跳过落点")
    p.add_argument("--port", type=int, default=18888)

    p = sub.add_parser("warmup")
    p.add_argument("--url", required=True)

    p = sub.add_parser("verify")
    p.add_argument("--port", type=int, default=18888)

    a = ap.parse_args()

    # 敏感参数：命令行没传就从环境变量取，并立刻从进程环境里清掉，避免被
    # 它再继承到任何孙进程。
    raw_sec = os.environ.pop("ECAT_API_SECRETS", "")
    if raw_sec:
        try:
            sec = json.loads(raw_sec)
        except Exception:
            sec = {}
        if isinstance(sec, dict):
            for _k in ("token", "tunnel_token", "gh_token", "render_key"):
                if not getattr(a, _k, None) and sec.get(_k):
                    setattr(a, _k, str(sec[_k]))

    def _need(v, flag: str) -> str:
        if v is None or not str(v).strip():
            ap.error(f"{flag} 缺失（命令行未传，也未经 ECAT_API_SECRETS 传入）")
        return str(v).strip()

    if a.action == "env":
        return act_env(a.port)
    if a.action == "token-gen":
        return act_token_gen()
    if a.action == "cf-check":
        return act_cf_check(_need(a.token, "--token"), (a.account or "").strip())
    if a.action == "cf-subdomain":
        return act_cf_subdomain(_need(a.token, "--token"), a.account.strip(), a.name)
    if a.action == "cf-deploy":
        return act_cf_deploy(_need(a.token, "--token"), a.account.strip(), a.script,
                             _need(a.tunnel_token, "--tunnel-token"), a.landing.strip())
    if a.action == "render":
        return act_render(_need(a.render_key, "--render-key"),
                          _need(a.gh_token, "--gh-token"),
                          _need(a.tunnel_token, "--tunnel-token"), a.name)
    if a.action == "push-landing":
        return act_push_landing_repo(_need(a.gh_token, "--gh-token"), a.repo)
    if a.action == "write-config":
        return act_write_config(a.upstream.strip(), _need(a.token, "--token"),
                                a.landing.strip(), a.port, a.no_landing, a.proxy_ip,
                                a.landing_mode)
    if a.action == "warmup":
        return act_warmup(a.url.strip())
    if a.action == "verify":
        return act_verify(a.port)
    return 2


if __name__ == "__main__":
    sys.exit(main())
