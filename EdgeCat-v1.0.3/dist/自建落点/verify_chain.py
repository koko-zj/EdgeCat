# -*- coding: utf-8 -*-
"""体检「客户端 → Worker → 出口」这条链的能力声明

不打目标站、不发任何业务流量，只问 Worker 三个问题：

    GET /direct    能力声明（direct / proxyip / version）
    GET /health    落点是否配置、是否活着
    GET /          服务信息（版本、机房、反代候选数）

为什么不再做「目标站连通性」探测：旧的 /diag 端点（Worker 代连任意 host）
在 v1.21 已被删除 —— 它本质上是一个可对外的任意目标代理面。留着这份脚本
继续打 /diag 的结果是：Worker 的兜底 JSON 里也有 ok:true，脚本会报「链路可用」，
而实际一条连接都没建成。宁可只做能力体检，也不要给假阳性。

用法：
    python verify_chain.py --worker https://<你的worker名>.<你的子域>.workers.dev
    python verify_chain.py --worker ... --token <TUNNEL_TOKEN>   # 带令牌会多探一次鉴权

注意：分发包里不预置任何真实地址与令牌。地址形如
    https://<worker名>.<账号子域>.workers.dev
账号子域在 Cloudflare Dashboard → Workers & Pages → 概览页右侧可见；
用 deploy_worker.py 部署时会自动打印。令牌即部署时生成的 TUNNEL_TOKEN。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

# Windows 控制台编码兜底，避免中文输出乱码
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _get(worker: str, path: str, token: str | None, timeout: float) -> dict:
    """取一个 JSON 端点。404/403 也算结论，不当异常。"""
    url = f"{worker.rstrip('/')}{path}"
    headers = {"User-Agent": "EdgeCat-verify/1.1", "Accept": "application/json"}
    # 必须显式给 UA：默认的 Python-urllib/x.y 会被 Cloudflare 按指纹拦成
    # 403 error 1010，看起来像 Worker 鉴权失败，实际与 Worker 无关。
    if token:
        headers["x-tunnel-token"] = token
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            body = {}
        return {"_http": e.code, **body}
    except Exception as e:  # 超时 / 连接失败 / JSON 解析失败
        return {"_err": f"{type(e).__name__}: {e}"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker", required=True, help="Worker 地址，如 https://xxx.workers.dev")
    ap.add_argument("--token", default="", help="TUNNEL_TOKEN（可省略，省略则不探鉴权）")
    ap.add_argument("--timeout", type=float, default=20.0,
                    help="单次请求超时（落点冷启动需放宽）")
    args = ap.parse_args()

    root = _get(args.worker, "/", None, args.timeout)
    cap = _get(args.worker, "/direct", None, args.timeout)
    hp = _get(args.worker, "/health", None, args.timeout)

    print(f"Worker   {args.worker}")
    print("-" * 74)

    # ---- 版本与出口候选 ----
    ver = cap.get("version") or root.get("version") or "未知"
    print(f"版本      {ver}")
    print(f"机房      {root.get('colo', '-')} / {root.get('country', '-')}")

    direct_ok = cap.get("direct") is True
    proxyip_ok = cap.get("proxyip") is True
    print(f"/direct   {'可用' if direct_ok else '不可用（脚本太旧，需 v1.16.0+）'}")
    print(f"?proxy=1  {'支持' if proxyip_ok else '不支持（需 v1.18.0+）'}")

    # ---- 落点 ----
    relay = (root.get("relay") or {})
    landing_cfg = hp.get("_http") not in (400,) and hp.get("ok") is True
    if hp.get("_http") == 400:
        print(f"落点      LANDING_URL 未配置（{hp.get('error', '')}）")
    elif hp.get("_err"):
        print(f"落点      /health 探测失败：{hp['_err']}")
    else:
        print(f"落点      {'活着' if landing_cfg else '未响应'}  "
              f"status={hp.get('status', '-')} {hp.get('ms', '-')}ms")
    print(f"落点变量  tunnel={'已配' if relay.get('tunnel') else '未配'}")

    print()
    # ---- 结论：至少一条腿必须成立 ----
    legs = []
    if landing_cfg:
        legs.append("自建落点（CF 站点走落点出口，最可靠）")
    if direct_ok:
        legs.append("/direct 自连（非 CF 目标由 Worker 直接出站）")
    if direct_ok and proxyip_ok:
        legs.append("公用反代（?proxy=1；AI 站优先美国节点，可用性由第三方决定）")

    if not legs:
        print("[结论] 没有任何可用出口。")
        if not direct_ok and not landing_cfg:
            print("  症状：选「跳过落点」+ Worker 为旧脚本 → 境外站点全部超时。")
            print("  处理：重新上传 Worker 脚本（v1.18.0 以上），或补一个自建落点。")
        return 2

    print("[结论] 可用出口：")
    for i, l in enumerate(legs, 1):
        print(f"  {i}. {l}")

    if not landing_cfg and direct_ok and proxyip_ok:
        print()
        print("  注意：没有自建落点时，ChatGPT / Claude / Gemini 只能靠公用反代。")
        print("  反代是免费公共服务，出口 IP 共享，可能被目标站判为 VPN 而 403，")
        print("  也可能随时不可用。要稳定访问 AI 站点，请部署自建落点。")
    if not proxyip_ok and direct_ok:
        print()
        print("  注意：Worker 不支持 ?proxy=1，AI 站点（CF 托管）打不开 —— 请升级脚本。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
