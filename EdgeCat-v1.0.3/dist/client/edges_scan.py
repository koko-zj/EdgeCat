# -*- coding: utf-8 -*-
"""边缘 IP 巡检：宽扫候选 -> WS 升级验证 -> 按 RTT 排序输出清单

为什么要它：DEFAULT_IPS 的地址是历史样本，CF anycast 的实际可用地址随网络与时间
变化。2026-12-04 本机实测：357 个候选里仅 6 个有响应，而硬编码池里唯一能握手的
那个边缘数据面已坏死（101 成功但零数据）。巡检的作用就是定期看清"当下谁真能用"。

注意（v1.19.8）：默认输出 edges_scanned.txt，**不覆盖** edges.txt。
  · edges.txt 是「人工临时置顶」清单，默认整份是注释，启动时完全按评分优选；
  · 巡检是每日参考数据，若直接写回 edges.txt，等于把扫描顺序变成隐形钦定，
    会悄悄推翻「启动完全按评分来」的设定。需要置顶时显式加 --apply。

用法：
    python -B edges_scan.py                  # 扫描并写 edges_scanned.txt（仅参考）
    python -B edges_scan.py --apply           # 同时写入 edges.txt（人工置顶）
    python -B edges_scan.py --dry-run        # 只打印，不写文件
    python -B edges_scan.py --min-ok 2 --max-keep 12

退出码：0 = 已更新；2 = 可用边缘不足，保留旧清单；1 = 异常
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
EDGES_FILE = os.path.join(HERE, "edges_scanned.txt")   # 巡检结果，不参与启动排序
PIN_FILE = os.path.join(HERE, "edges.txt")             # 人工置顶文件，默认仅注释


def _default_host() -> str:
    """从 config.json 的 upstream 推导 Worker 主机名。

    EdgeCat：不再硬编码任何人的 workers.dev 子域。未安装（config 缺失）时返回空串，
    由调用方提示先跑安装引导。
    """
    cfg_path = os.path.join(HERE, "config.json")
    try:
        from ecat_cfg import cfg_path as _resolve
        cfg_path = str(_resolve())
    except ImportError:
        pass
    try:
        with io.open(cfg_path, encoding="utf-8") as f:
            up = (json.load(f).get("upstream") or "").strip()
    except Exception:
        return ""
    m = re.match(r"^wss?://([^/:]+)", up)
    return m.group(1) if m else ""


# 当前线上 Worker 主机名：WS 升级与 Host 头都指向它（由 config.json 决定）
DEFAULT_HOST = _default_host()

SEED = [
    "104.16.151.1", "104.18.1.1", "104.18.229.1", "104.18.214.57",
    "104.17.4.1", "104.17.1.1", "104.18.229.151",
    "172.67.216.88", "172.67.142.208", "172.67.81.179",
    "104.16.114.36", "104.16.140.63", "104.16.52.174", "104.16.57.7",
    "104.17.111.60", "104.17.15.24", "104.17.216.9", "104.17.44.152",
    "104.18.101.184", "104.18.13.144", "104.21.22.187", "104.21.49.92",
    "162.159.150.213", "162.159.235.138",
    "188.114.96.159", "188.114.96.161", "188.114.96.221",
]


def build_candidates() -> list[str]:
    """种子 + 已知 CF 段抽样。抽样密度取"够用就好"，避免把巡检跑成扫描器。"""
    cands = list(SEED)
    for a in (16, 17, 18, 19, 20, 21, 22, 23, 24, 25):
        for b in (1, 4, 9, 13, 15, 22, 36, 44, 49, 52, 57, 63, 101, 111,
                  114, 140, 144, 151, 184, 214, 229, 248):
            cands.append("104.%d.%d.1" % (a, b))
    for a in (64, 65, 66, 67, 68, 69, 70, 71, 72):
        for b in (1, 9, 81, 142, 179, 208, 216, 88, 4):
            cands.append("172.%d.%d.1" % (a, b))
    for b in (96, 97, 98, 99):
        for c in (1, 60, 159, 161, 221):
            cands.append("188.114.%d.%d" % (b, c))
    for d in (128, 150, 192, 200, 213, 235, 244):
        cands.append("162.159.%d.1" % d)
    for base in ("103.21.244", "103.22.200", "103.31.4", "141.101.64",
                 "108.162.192", "190.93.240", "197.234.240", "198.41.128"):
        cands.append(base + ".1")
    cands.extend(read_edges())
    return list(dict.fromkeys(cands))


def read_edges() -> list[str]:
    try:
        with io.open(EDGES_FILE, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    except OSError:
        return []


def tcp_probe(ip: str, port: int, timeout: float) -> float | None:
    """TCP 建连耗时；连不上返回 None。"""
    t = time.time()
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        return (time.time() - t) * 1000.0
    except OSError:
        return None
    finally:
        s.close()


def ws_probe(ip: str, host: str, port: int, timeout: float) -> float | None:
    """完整 WS 升级验证（101 = 该边缘的数据面入口存在）。"""
    key = base64.b64encode(os.urandom(16)).decode()
    req = ("GET /tunnel2 HTTP/1.1\r\n"
           "Host: %s\r\n"
           "Upgrade: websocket\r\n"
           "Connection: Upgrade\r\n"
           "Sec-WebSocket-Key: %s\r\n"
           "Sec-WebSocket-Version: 13\r\n"
           "User-Agent: edges-scan/1.0\r\n\r\n" % (host, key)).encode()
    t = time.time()
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        s.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 4096:
            chunk = s.recv(1024)
            if not chunk:
                break
            buf += chunk
        head = buf.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " 101 " in head:
            return (time.time() - t) * 1000.0
        return None
    except OSError:
        return None
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--min-ok", type=int, default=2, help="少于该数量视为本次扫描无效")
    ap.add_argument("--max-keep", type=int, default=12)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true",
                    help="把结果写入 edges.txt（人工置顶，会覆盖原有注释）")
    args = ap.parse_args()

    cands = build_candidates()
    print("[scan] 候选 %d 个，阶段1 TCP+HTTP 探测 ..." % len(cands), flush=True)

    resp: list[tuple[str, float]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for ip, ms in zip(cands, ex.map(lambda i: tcp_probe(i, args.port, args.timeout), cands)):
            if ms is not None:
                resp.append((ip, ms))
    print("[scan] 阶段1 通过 %d 个" % len(resp), flush=True)

    ok: list[tuple[str, float]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for (ip, _), ms in zip(resp, ex.map(lambda t: ws_probe(t[0], args.host, args.port, args.timeout), resp)):
            if ms is not None:
                ok.append((ip, ms))
    ok.sort(key=lambda x: x[1])
    print("[scan] 阶段2 WS 升级通过 %d 个" % len(ok), flush=True)
    for ip, ms in ok[:args.max_keep]:
        print("        %-16s %6.0f ms" % (ip, ms))

    if len(ok) < args.min_ok:
        print("[scan] 可用边缘 %d < %d，保留旧清单不覆盖" % (len(ok), args.min_ok), flush=True)
        return 2
    if args.dry_run:
        return 0

    keep = [ip for ip, _ in ok[:args.max_keep]]
    out_file = PIN_FILE if args.apply else EDGES_FILE
    head = "# 由 edges_scan.py 生成 %s；按 WS 升级 RTT 升序"
    if args.apply:
        head += "（人工置顶：仍参与评分，非钦定）"
    body = (head + "\n%s\n") % (time.strftime("%Y-%m-%d %H:%M:%S"), "\n".join(keep))
    tmp = out_file + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(body)
    os.replace(tmp, out_file)
    print("[scan] 已写入 %s（%d 条）" % (out_file, len(keep)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
