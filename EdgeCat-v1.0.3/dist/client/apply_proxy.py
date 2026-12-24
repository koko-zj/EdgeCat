# -*- coding: utf-8 -*-
"""系统代理应用器

v1.0.1 变更（2026-12-16）：系统代理不再写 ProxyServer，改为指向本机 PAC：
    AutoConfigURL = http://127.0.0.1:<port>/edgecat.pac
    ProxyEnable   = 0（清掉手动代理）
PAC 由客户端自己的监听口应答（tunnel_client 的 GET /edgecat.pac），内容：
    return "PROXY 127.0.0.1:<port>; DIRECT";

为什么改成 PAC（解决「关机/强杀后整台机器断网」）：
  旧做法写 `ProxyEnable=1 + ProxyServer=127.0.0.1:<port>`。这是注册表里的持久项，
  而撤销代理的代码全在进程里（atexit / supervisor / watchdog）。遇到关机、强杀、
  断电时进程没机会执行，下次开机浏览器就把所有请求发向一个没人监听的端口，
  表现为整台机器没网，重启浏览器也没用。PAC 用两条 fail-open 路径替代它：
    · 客户端不在 → 浏览器取不到 PAC → Chromium/Edge 回落直连；
    · 浏览器已缓存 PAC → PAC 返回 `PROXY …; DIRECT` → 本机端口连接被拒 → 回退 DIRECT。
  任何一条都保证普通上网不受影响，最多是境外站点暂时打不开。

踩过的坑（别再试）：
  · file:// 形式的 PAC 不行：WinHTTP 的 WinHttpGetProxyForUrl 直接报 12006
    （ERROR_WINHTTP_INVALID_OPTION），Edge 实测也不生效；只有 http:// 托管才被
    WinINET/Chromium 接受，所以 PAC 必须由客户端用本地 HTTP 提供。
  · 只写 `PROXY host:port`（不带 `; DIRECT`）在端口没人听时不会回退，
    等同于旧的手动代理；回退后缀是这套方案的关键。
  · 客户端在、但 PAC 接口异常 → 同样取不到 PAC → 直连，代价只是暂时不走隧道。

分流仍在客户端内部完成（cn_domains.py 判定国内/内网则就地直连），
PAC 只负责「把流量交给本地代理 + 本地代理不可用时回退直连」，
以及把 config.direct_hosts 里的绕过项翻译成 PAC 的 DIRECT 规则。

两种模式在注册表层面完全相同，差别只在客户端 --bypass-cn：
  split  策略代理：客户端对国内/内网目标直连
  global 全局代理：客户端所有目标都走隧道
  off    关闭系统代理
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import sys
import time
import winreg
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

IE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _cfg_file() -> Path:
    """配置文件位置（本机数据目录优先，旧安装退回程序目录）。"""
    try:
        from ecat_cfg import cfg_path
        return Path(cfg_path())
    except ImportError:
        return Path(__file__).resolve().parent / "config.json"


def _port_from_config(default: int = 18888) -> int:
    """本地监听端口以 config.json 的 listen 为准。

    为什么默认 18888（原来写死 8888）：Windows 的 WinNAT/Hyper-V 会预留
    8000 段端口区间（本机实测 8872-8971 覆盖了 8888），此时客户端绑不上，而
    这里若把系统代理写向 8888，就退化成「代理开着 + 端口无人监听」的全网
    断网态。端口只认配置文件，才能保证系统代理与客户端指向同一个端口；
    18888 不在任何常见保留段里，作为兜底默认值。
    """
    try:
        cfg = json.loads(
            _cfg_file().read_text(encoding="utf-8")
        )
        addr = str(cfg.get("listen") or "")
        if ":" in addr:
            return int(addr.rsplit(":", 1)[1])
    except Exception:
        pass
    return default


PORT = _port_from_config(18888)
PROXY_SERVER = f"127.0.0.1:{PORT}"

# 内网/环回必须直连，否则本地服务会被代理绕死
_OVERRIDE_BASE = "localhost;127.*;10.*;192.168.*;172.16.*;172.17.*;172.18.*;172.19.*;<local>"

# 需要绕开隧道的站点（ProxyOverride 直连白名单）。
# 为什么需要它：Worker 受 CF 自指限制，无法连接托管在 CF 上的站点，
# 这类站点若本机可直连，让浏览器直连比走隧道更快也更稳。
# 可在 config.json 用 direct_hosts 覆盖；置空数组则只用内网白名单。
# hcaptcha 必须列入：js/api/newassets/imgs 四个子域全在 CF 上，走隧道会被自指
# 挡住，症状是登录/注册页报 "Unknown h-captcha error"。
# 直连白名单：命中的目标由浏览器直接连，不经过隧道。
#
# 直连白名单：**默认为空**，只保留内网/环回。
#
# 为什么默认空（2026-12-04 用户决策 + 实测支持）：
#   ProxyOverride 的语义是「浏览器绕过代理直连这些域」。它与客户端内部的
#   「先直连探测 → 不通走隧道 → 学习表记住」完全重叠，但代价更差：
#     · 客户端看不到这个请求，既不能学习、也不能降级；
#     · 名单依据是「当前环境直连可达」，而这个前提会过期——一旦某个域变得
#       不可直连，它就从「优化」变成「打不开」，且症状极难归因；
#     · 用 curl -x 测代理链路时还会被这层旁路骗过（它无视 ProxyOverride）。
#   实测：原名单 18 个域里 14 个已不可直连；唯一必须绕的 hCaptcha 走隧道
#   （落点出口）也能通（js/api/newassets 三个子域 200/302，首字节约 1.3s，
#   仅比直连慢 0.6s），所以没有保留的必要。
#
# 需要临时放行某个域时，在 config.json 写 direct_hosts 覆盖即可。
DIRECT_HOSTS_DEFAULT: list[str] = []


def _direct_hosts() -> list[str]:
    """直连白名单（ProxyOverride 语义：浏览器绕过代理直连这些域）。"""
    path = _cfg_file()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    hosts = cfg.get("direct_hosts")
    if not isinstance(hosts, list):
        hosts = list(DIRECT_HOSTS_DEFAULT)
    hosts = [str(h).strip() for h in hosts if str(h).strip()]
    return hosts


def proxy_override() -> str:
    parts = [_OVERRIDE_BASE] + _direct_hosts()
    # 保序去重，避免重复条目把注册表值撑长
    seen, out = set(), []
    for p in ";".join(parts).split(";"):
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return ";".join(out)


# ---- 本地 PAC（v1.0.1） ------------------------------------------------------
#
# 协议：系统 AutoConfigURL 指向 http://127.0.0.1:<port>/edgecat.pac，
# 由 tunnel_client 的监听口收到 `GET /edgecat.pac` 时现算现回。
# 本文件不落任何 PAC 文件——少一个需要清理的持久状态，也避免目录/权限问题。

PAC_NAME = "edgecat.pac"
PAC_URL_RE = re.compile(
    r"^https?://(?:127\.0\.0\.1|localhost):(\d+)/" + re.escape(PAC_NAME) + r"$",
    re.IGNORECASE,
)


def pac_url(port: int = 0) -> str:
    """本机 PAC 地址（写进 AutoConfigURL 的值）。"""
    return f"http://127.0.0.1:{int(port or PORT)}/{PAC_NAME}"


def pac_port(url: object) -> int | None:
    """若 url 是本软件的 PAC 地址则返回其端口，否则 None（不认别人的 PAC）。"""
    m = PAC_URL_RE.match(str(url or "").strip())
    return int(m.group(1)) if m else None


def _js_str(s: object) -> str:
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def _pac_host_conds(hosts: list[str]) -> list[str]:
    """把 direct_hosts 条目翻成 PAC 里的条件表达式（只支持精确域/通配符）。"""
    conds: list[str] = []
    for raw in hosts:
        h = str(raw).strip().lower().rstrip(".")
        if not h:
            continue
        if h.startswith("*."):
            # "*.example.com" 等价于「子域」；同时带上根域，避免用户误以为只配子域
            root = h[2:]
            conds.append(f'(host === "{_js_str(root)}" || shExpMatch(host, "*.{_js_str(root)}"))')
        elif "*" in h or "?" in h:
            conds.append(f'shExpMatch(host, "{_js_str(h)}")')
        else:
            conds.append(f'(host === "{_js_str(h)}" || shExpMatch(host, "*.{_js_str(h)}"))')
    return conds


def pac_script(port: int = 0, strict: bool = False) -> str:
    """生成 PAC 脚本：本机/内网/direct_hosts 直连，其余走本地代理。

    strict=False（默认）：末尾带 ``; DIRECT``，本地端口连不上时浏览器回退直连，
    保证「关掉软件不整机断网」（v1.0.1 起）。
    strict=True（严格出口开启时）：只返回 ``PROXY 127.0.0.1:<port>``，
    不带 ``; DIRECT``：本地端口连不上（客户端不在/异常）时浏览器不回退直连，
    直到看门狗/停止流程撤销系统代理才恢复上网。注意进程白名单的 403 是代理
    返回的明确响应，不是「连不上代理端口」，带不带 ``; DIRECT`` 都不会让被拒
    程序回退直连——白名单与严格出口各自独立生效。
    """
    p = int(port or PORT)
    bypass = [
        "isPlainHostName(host)",
        'host === "localhost"',
        'host === "127.0.0.1"',
        'host === "::1"',
        'host === "[::1]"',
        'shExpMatch(host, "127.*")',
        'shExpMatch(host, "10.*")',
        'shExpMatch(host, "192.168.*")',
        'shExpMatch(host, "172.16.*")',
        'shExpMatch(host, "172.17.*")',
        'shExpMatch(host, "172.18.*")',
        'shExpMatch(host, "172.19.*")',
    ]
    bypass += _pac_host_conds(_direct_hosts())
    cond = "\n      || ".join(bypass)
    fallback = "" if strict else "; DIRECT"
    head = ("// EdgeCat local PAC: strict egress (no DIRECT fallback).\n" if strict
            else "// EdgeCat local PAC: use local proxy, fall back to DIRECT when it is unreachable.\n")
    return (
        head +
        "function FindProxyForURL(url, host) {\n"
        '  host = (host || "").toLowerCase();\n'
        f"  if ({cond}) return \"DIRECT\";\n"
        f"  return \"PROXY 127.0.0.1:{p}{fallback}\";\n"
        "}\n"
    )


def pac_bytes(port: int = 0, strict: bool = False) -> bytes:
    return pac_script(port, strict=strict).encode("utf-8")


def pac_serving(request_target: str, host_header: str = "") -> bool:
    """判断一条 HTTP 请求是不是来取本地 PAC 的（只认本机 Host，避免被当开放代理）。

    两种形式都要认：
      · 浏览器直接取 PAC → origin-form  `/edgecat.pac`，Host: 127.0.0.1:port
      · 被当普通代理请求转发 → absolute-form `http://127.0.0.1:port/edgecat.pac`
    """
    tgt = str(request_target or "")
    try:
        from urllib.parse import urlsplit
        sp = urlsplit(tgt)
        path = sp.path or ""
        host = (sp.hostname or "").lower()
    except Exception:
        path = tgt.split("?", 1)[0]
        host = ""
    if path != "/" + PAC_NAME:
        return False
    if host:
        return host in ("127.0.0.1", "localhost", "::1")
    raw = str(host_header or "").strip().lower()
    if raw.startswith("["):
        hh = raw[1:raw.find("]")] if "]" in raw else raw
    else:
        hh = raw.split(":")[0]
    return hh in ("127.0.0.1", "localhost", "::1", "")


def _set_value(name: str, value, vtype=winreg.REG_SZ) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, vtype, value)


def _del_value(name: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except FileNotFoundError:
        pass


def _get_value(name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY) as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


INTERNET_OPTION_REFRESH = 37
INTERNET_OPTION_SETTINGS_CHANGED = 39

# ---- 用户原始代理配置快照 ----------------------------------------------------
#
# 为什么必须有快照（2026-12-12 事故复盘后的硬性要求）
# --------------------------------------------------
# 本软件只允许自己"借用"系统代理，绝不能"改写"用户的网络环境。改动前的做法
# 是 acquire 时删掉 AutoConfigURL、覆盖 ProxyServer/ProxyOverride，release 时
# 把 ProxyEnable 硬置 0 —— 这套动作是**不可逆**的：
#   · 用户原本有 PAC（公司/校园网下发）→ 被删掉，关掉软件后浏览器就没有分流
#     规则了，表现为"每次关闭都要断网，必须手工去设置里重建"；
#   · 用户原本有别的代理软件（Clash/v2rayN）→ ProxyOverride 被覆盖，ProxyServer
#     被顶成 127.0.0.1，关掉本软件后不会还原成对方的端口。
# 所以：acquire 之前把注册表这几项原样抄一份（含"原本不存在"这一状态），
# release 时逐项写回，才算真正"退出后恢复原状"。
#
# 快照只存用户的**原始**值，一旦写成就不再覆盖（否则第二次启动会把"我们自己的
# 端口"当成用户原始值记下来，退出时又还原成死端口，比现在更糟 —— 见 capture 里
# 的 ours 判断）。

SNAP_NAMES = ("AutoConfigURL", "AutoDetect", "ProxyEnable", "ProxyServer", "ProxyOverride")
SNAP_FILE = "proxy_orig.json"
SNAP_VERSION = 1


def data_dir() -> Path:
    """本机用户数据目录（与 config.json 同处，不随程序目录复制而移动）。"""
    try:
        from ecat_cfg import user_dir
        d = Path(user_dir())
    except Exception:
        d = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "EdgeCat"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def snapshot_path() -> Path:
    return data_dir() / SNAP_FILE


def _raw(name: str):
    """读注册表原始项：(类型, 值)；不存在返回 None（与"值为空"区分开）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY) as k:
            value, vtype = winreg.QueryValueEx(k, name)
            return {"type": int(vtype), "data": value}
    except OSError:
        return None


def _ours(port: int = 0) -> bool:
    """当前注册表里是否仍是我们写进去的那组值（PAC 地址或旧版 ProxyServer）。"""
    if not port:
        return False
    if pac_port(_get_value("AutoConfigURL")) == int(port):
        return True
    srv = str(_get_value("ProxyServer") or "")
    return f":{port}" in srv or srv.strip().endswith(str(port))


def capture_snapshot(port: int = 0) -> Path | None:
    """在改动注册表之前记录用户原有配置。幂等：已有快照不覆盖。

    当前已经指向本软件端口时（= 上次没还原干净的残留态），无法知道用户原本
    是什么，此时按"无代理"记账，才能保证下一次 release 不会把死端口写回去。
    """
    p = snapshot_path()
    if p.is_file():
        return p
    values = {name: _raw(name) for name in SNAP_NAMES}
    # 开关关着的时候，ProxyServer 只是上次关代理时留下的字符串，没有语义。
    # 若它是本机地址就按"没有代理"记账，免得下次还原又把一个死端口写回注册表。
    _en = (values.get("ProxyEnable") or {}).get("data") or 0
    _srv = str((values.get("ProxyServer") or {}).get("data") or "")
    if int(_en) == 0 and (_srv.startswith("127.0.0.1:") or _srv.startswith("localhost:")):
        values["ProxyServer"] = None
    if _ours(port):
        values = {
            "AutoConfigURL": None,
            "AutoDetect": None,
            "ProxyEnable": {"type": winreg.REG_DWORD, "data": 0},
            "ProxyServer": None,
            "ProxyOverride": None,
        }
    payload = {
        "v": SNAP_VERSION,
        "ts": int(time.time()),
        "note": "EdgeCat 接管系统代理之前的原始值；关掉软件时按此还原",
        "values": values,
    }
    try:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return p
    except OSError:
        return None


def read_snapshot() -> dict | None:
    try:
        return json.loads(snapshot_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_back(name: str, item) -> None:
    """按快照逐项写回；item 为 None 表示"原本没有这项"，要删掉。"""
    if item is None:
        _del_value(name)
        return
    try:
        _set_value(name, item.get("data"), int(item.get("type") or winreg.REG_SZ))
    except (OSError, TypeError, ValueError):
        pass


def restore_snapshot(port: int = 0, force: bool = False) -> bool:
    """把系统代理还原成用户原来的样子。返回是否真的动了注册表。

    安全阀（force=False 时生效）：只有在注册表仍指向本软件端口时才还原。
    用户中途换了别的代理软件（ProxyServer 已被别人改写）时，还原会把他刚设好
    的配置再顶掉一次 —— 那不是"恢复原状"，是制造新的破坏。
    """
    if not force and not _ours(port):
        return False
    snap = read_snapshot()
    if not snap:
        _minimal_off()
        notify_changed(times=3)
        return True
    values = snap.get("values") or {}
    for name in SNAP_NAMES:
        _write_back(name, values.get(name))
    notify_changed(times=3)
    return True


def release_stale(port: int = 0, unhealthy: tuple[int, ...] = ()) -> bool:
    """P0 稳定性：撤销任意指向本软件本地端点、但端点已不可用的系统代理。

    与 ``disable()`` 的区别：
      · 不依赖当前配置端口：用户改过 listen 后，旧 PAC（任意端口）指向的
        本地端点只要已死，也要按快照还原，否则浏览器会一直卡在旧端口；
      · ``unhealthy`` 里的端口即使 TCP 还能握手（事件循环卡死），也强制
        按“不可用”处理——这是看门狗在数据面探活失败后调用的路径。

    只处理本软件自己的端点：
      · AutoConfigURL 必须是 ``http://127.0.0.1:<p>/edgecat.pac``；
      · 旧版 ProxyServer 仅在本机地址且端口无人监听时才算残留（保留 disable
        的既有安全边界，不碰正在监听的其他本地代理）。
    返回是否真的写了注册表。
    """
    bad = {int(x) for x in (unhealthy or ()) if x}
    pt = pac_port(_get_value("AutoConfigURL"))
    if pt is not None:
        if pt in bad or not port_listening(pt):
            return restore_snapshot(pt, force=True)
    if (port and _ours(int(port))
            and (int(port) in bad or not port_listening(int(port)))):
        return restore_snapshot(int(port), force=True)
    srv = str(_get_value("ProxyServer") or "")
    srv_pt = local_port_of(srv)
    if srv_pt is not None and (srv_pt in bad or not port_listening(srv_pt)):
        return restore_snapshot(srv_pt, force=True)
    return False


def state() -> dict:
    """注册表 + 系统(WinHTTP)两侧的当前状态，供诊断与自证使用。"""
    pac = str(_get_value("AutoConfigURL") or "")
    return {
        "enable": _get_value("ProxyEnable"),
        "server": str(_get_value("ProxyServer") or ""),
        "override": str(_get_value("ProxyOverride") or ""),
        "pac": pac,
        "pac_port": pac_port(pac),
        "auto_detect": _get_value("AutoDetect"),
        "system": system_view(),
    }


def _minimal_off() -> None:
    """没有快照时的最小动作：只关开关 + 清 PAC，不碰 ProxyServer/Override。"""
    _del_value("AutoConfigURL")
    _set_value("ProxyEnable", 0, winreg.REG_DWORD)


class _IEProxyConfig(ctypes.Structure):
    _fields_ = [
        ("fAutoDetect", ctypes.c_int),
        ("lpszAutoConfigUrl", ctypes.c_wchar_p),
        ("lpszProxy", ctypes.c_wchar_p),
        ("lpszProxyBypass", ctypes.c_wchar_p),
    ]


def system_view() -> dict:
    """WinHTTP 眼中的当前用户代理配置 —— 这是浏览器实际读到的那一份。

    为什么不能只读注册表：注册表是"输入"，WinINET 内部还有一份缓存。写完注册表
    但没刷新时，两者会不一致，而用户感受到的永远是后者。用它做"关完到底生效没"
    的自证，比看着注册表猜可靠。
    """
    try:
        fn = ctypes.windll.winhttp.WinHttpGetIEProxyConfigForCurrentUser
        cfg = _IEProxyConfig()
        if not fn(ctypes.byref(cfg)):
            return {}
        out = {
            "auto_detect": bool(cfg.fAutoDetect),
            "pac": cfg.lpszAutoConfigUrl or "",
            "proxy": cfg.lpszProxy or "",
            "bypass": cfg.lpszProxyBypass or "",
        }
        # 三个字符串由系统分配，必须还回去；先取值再释放，顺序不能反。
        for name in ("lpszAutoConfigUrl", "lpszProxy", "lpszProxyBypass"):
            ptr = getattr(cfg, name)
            if ptr:
                try:
                    ctypes.windll.kernel32.GlobalFree(ctypes.c_void_p(ptr))
                except Exception:
                    pass
        return out
    except Exception:
        return {}


def notify_changed(times: int = 2) -> bool:
    """让系统与已运行的程序立刻感知代理变化。

    为什么刷三次：InternetSetOption 不是"写入即生效"——它只是往 WinINET 的
    通知队列里丢一个事件，队列忙（浏览器正在解析、系统在做网络位置检测）时会
    被合并甚至丢弃。实测只调一次时，Chrome/Edge 偶发仍按旧配置发请求，用户
    看到的就是"软件关了但浏览器还要几十秒才恢复"。多刷几次的成本是毫秒级。
    """
    ok = True
    for i in range(max(1, times)):
        try:
            wininet = ctypes.windll.wininet
            wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
            wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)
            # 95 = INTERNET_OPTION_PROXY_SETTINGS_CHANGED，专门告知"代理设置变了"。
            # 浏览器对它的反应比通用刷新更直接；老系统上它会返回 FALSE，无害。
            wininet.InternetSetOptionW(0, 95, 0, 0)
        except Exception:
            ok = False
        if i + 1 < times:
            time.sleep(0.06)
    try:
        HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x001A, 0x0002
        res = ctypes.c_ulong()
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0,
            ctypes.c_wchar_p("Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings"),
            SMTO_ABORTIFHUNG, 1000, ctypes.byref(res))
    except Exception:
        pass
    return ok


def enable(quiet: bool = False, port: int | None = None) -> int:
    """把系统代理指向本机 PAC（策略/全局两种模式在这层没有区别）

    第一步必须是 capture_snapshot：先记住用户原本是什么样，后面的每一次
    release 才有可能"恢复原状"。顺序反了（先写再记）就会把我们自己的值
    当成用户原始值存下来。

    v1.0.1：只写 AutoConfigURL 与 ProxyEnable=0，删掉 ProxyServer——不再有
    「手动代理指向一个会消失的本地端口」这种持久坏态。
    """
    p = int(port or PORT)
    capture_snapshot(p)
    # 清掉旧版残留的手动代理：部分程序只读 ProxyServer、不读 PAC，
    # 若保留旧值，它们会在客户端退出后仍指着一个死端口。
    _del_value("ProxyServer")
    _set_value("AutoConfigURL", pac_url(p))
    _set_value("ProxyEnable", 0, winreg.REG_DWORD)
    notify_changed(times=2)
    if not quiet:
        print(f"[proxy] 系统代理已指向本地 PAC {pac_url(p)}（代理不可达时自动回退直连）")
        extra = _direct_hosts()
        if extra:
            print(f"[proxy] 直连白名单（绕开隧道）：{', '.join(extra)}")
    return 0


def local_port_of(server: str) -> int | None:
    """从 ProxyServer 里取出"本机回环端口"；不是本机形式就返回 None。

    只认 127.0.0.1:x / localhost:x 这类单值写法。ProxyServer 也可能是
    "http=...;https=..." 的复合形式，那种不在这里猜，交给调用方按端口比对。
    """
    s = str(server or "").strip()
    for host in ("127.0.0.1:", "localhost:"):
        if s.startswith(host):
            try:
                return int(s[len(host):].split(";")[0].split("/")[0])
            except ValueError:
                return None
    return None


def port_listening(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def disable(quiet: bool = False) -> int:
    """关闭系统代理 —— 优先还原用户原始配置，而不是一律硬置 0。

    区别很重要：用户原本有 PAC 或别的代理软件时，"置 0 + 删 PAC" 会把他原有的
    网络环境一并抹掉，关掉本软件后浏览器就再也不知道该往哪走。还原快照才是
    "退出后回到你打开我之前的样子"。

    第二条判据（本机回环 + 无人监听）是 2026-12-12 补的兜底：只看"是否指向
    config.json 里那个端口"会漏掉一种真实故障 —— config 的 listen 改过、或者
    端口是从命令行传进来的，此时系统代理指的仍是上一个端口号，归属判断为
    False，代理就撤不掉，进程一死浏览器立刻全网断。而"指向一个没人监听的本机
    端口"本身就是坏态，无论号码对不对都该还原；反过来，别家代理（Clash 等）
    的端口是在监听的，不会被这条误伤。
    """
    if _ours(PORT):
        restore_snapshot(PORT, force=True)
        if not quiet:
            print("[proxy] 系统代理已还原为接管前的原始配置")
        return 0

    stale_port = local_port_of(str(_get_value("ProxyServer") or ""))
    if stale_port and not port_listening(stale_port):
        restore_snapshot(stale_port, force=True)
        if not quiet:
            print(f"[proxy] 发现残留：代理指向无人监听的 {stale_port}，已还原")
        return 0

    # v1.0.1：旧式残留兜底。PAC 指向本机端口但该端口无人监听（另一个端口号的
    # 旧残留、或配置改过端口）同样是坏态，按快照还原。别人的 PAC 不碰。
    pac_pt = pac_port(_get_value("AutoConfigURL"))
    if pac_pt is not None and not port_listening(pac_pt):
        restore_snapshot(pac_pt, force=True)
        if not quiet:
            print(f"[proxy] 发现残留 PAC：指向无人监听的 {pac_pt}，已还原")
        return 0

    if _get_value("ProxyEnable") == 1 or _get_value("AutoConfigURL"):
        if not quiet:
            print("[proxy] 当前代理指向别处（不是本软件，且端口在服务），保持不变")
        return 0
    if not quiet:
        print("[proxy] 系统代理本就未启用，无需处理")
    return 0


def show() -> int:
    acu = _get_value("AutoConfigURL")
    en = _get_value("ProxyEnable")
    srv = _get_value("ProxyServer")
    if acu:
        _pp = pac_port(acu)
        extra = f"（EdgeCat 本地 PAC，端口 {_pp}；代理不可达自动回退直连）" if _pp is not None else ""
        state_text = f"PAC 自动配置（{acu}）{extra}"
    elif en == 1:
        state_text = f"已指向本地代理 {srv}"
    else:
        state_text = "未启用（直连）"
    print(f"[proxy] 系统代理 = {state_text}")
    sv = system_view()
    if sv:
        print(f"[proxy] 系统视角 = 自动检测{int(sv.get('auto_detect', False))}"
              f" PAC={sv.get('pac') or '<空>'} 代理={sv.get('proxy') or '<空>'}")
    snap = read_snapshot()
    if snap:
        vals = snap.get("values") or {}
        orig = "无代理" if not (vals.get("ProxyEnable") or {}).get("data") else "有代理"
        print(f"[proxy] 原始快照 = {orig}（{snapshot_path()}）")
    return 0


def mode_from_config() -> str:
    path = _cfg_file()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return "split"
    m = (cfg.get("proxy_mode") or "split").lower()
    if m in ("off", "disable", "none"):
        return "off"
    return "global" if m == "global" else "split"


def spawn_guard(port: int = 0) -> None:
    """关代理之后顺手起一个 60 秒的守夜进程。

    为什么挂在 apply_proxy 里而不是每个调用方各自去起：调用方有很多（停止
    脚本、控制中枢、界面关窗、supervisor 收尾），漏掉任何一个就少一层兜底。
    挂在"关闭代理"这个动作本身上，所有入口自动获得同一套保险。
    已经在跑的守夜进程会被 proxy_guard 自己的 pid 文件挡住，不会越积越多。
    """
    import subprocess
    try:
        guard = Path(__file__).resolve().parent / "proxy_guard.py"
        if not guard.is_file():
            return
        flags = 0
        if os.name == "nt":
            flags = 0x08000000 | 0x00000008      # CREATE_NO_WINDOW | DETACHED_PROCESS
        args = [sys.executable, "-u", str(guard)]
        if port:
            args += ["--port", str(port)]
        subprocess.Popen(args, cwd=str(guard.parent), creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except Exception:
        pass


def main() -> int:
    global PORT, PROXY_SERVER

    ap = argparse.ArgumentParser(description="启用/关闭系统代理")
    ap.add_argument("--mode", choices=["split", "global", "pac", "off"], required=False,
                    help="split/global 都写同一个本地代理；off 关闭。pac 为旧别名")
    ap.add_argument("--from-config", action="store_true", help="按 config.json 的 proxy_mode 决定")
    ap.add_argument("--show", action="store_true", help="只打印当前状态")
    ap.add_argument("--restore", action="store_true",
                    help="把系统代理还原成接管前的原始配置（用户手动修网用）")
    ap.add_argument("--snapshot", action="store_true",
                    help="只把当前配置记成原始快照，不改注册表")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()

    if args.port != PORT:
        PORT = args.port
        PROXY_SERVER = f"127.0.0.1:{PORT}"

    if args.show:
        return show()
    if args.snapshot:
        p = capture_snapshot(PORT)
        print(f"[proxy] 已记录原始配置 -> {p or '写入失败'}")
        return 0 if p else 1
    if args.restore:
        ok = restore_snapshot(PORT, force=True)
        print("[proxy] 已按原始快照还原" if ok else "[proxy] 还原失败（无快照或写入被拒）")
        if ok:
            spawn_guard(PORT)
        return 0 if ok else 1

    mode = mode_from_config() if args.from_config else args.mode
    if not mode:
        return show()
    if mode == "off":
        rc = disable()
        if rc == 0:
            spawn_guard(PORT)
        return rc
    return enable()


if __name__ == "__main__":
    raise SystemExit(main())
