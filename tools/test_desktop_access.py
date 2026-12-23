# -*- coding: utf-8 -*-
"""v1.0.2 桌面应用接入：离线自测（不联网、不写注册表、不改系统环境变量）。

用法：python tools/test_desktop_access.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "EdgeCat-v1.0.2" / "dist" / "client"
sys.path.insert(0, str(CLIENT))

import env_proxy  # noqa: E402
import app_launcher  # noqa: E402

PASS = FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(("  [PASS] " if cond else "  [FAIL] ") + label + (("  | " + detail) if detail else ""))


def main() -> int:
    print("== 1. NO_PROXY ==")
    np = env_proxy.no_proxy_value()
    for item in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                 "169.254.0.0/16", "localhost", "127.0.0.1", "::1",
                 "deepseek.com", ".cn"):
        check(f"NO_PROXY 含 {item}", item in np.split(","))
    check("NO_PROXY 仍为 .local 放行", ".local" in np.split(","))

    print("== 2. 环境变量备份 / 还原（纯内存替身，不碰注册表）==")
    real = {k: getattr(env_proxy, k) for k in
            ("_get", "_set", "_del", "_broadcast", "backup_path", "configured_port")}
    real_windows = env_proxy._WINDOWS
    try:
        env_proxy._WINDOWS = True
        casts: list[int] = []
        env_proxy._broadcast = lambda: casts.append(1)
        env_proxy.configured_port = lambda default=18888: 18888
        with tempfile.TemporaryDirectory() as td:
            env_proxy.backup_path = lambda: Path(td) / "env_proxy_backup.json"

            # (a) 用户原有设置：开启后覆盖，关闭后按原值恢复
            store: dict[str, str] = {"http_proxy": "http://corp:8080", "no_proxy": "corp.local"}
            env_proxy._get = lambda name: store.get(str(name).lower(), "")
            env_proxy._set = lambda name, val: store.__setitem__(str(name).lower(), str(val))
            env_proxy._del = lambda name: store.pop(str(name).lower(), None)

            env_proxy.enable(18888, quiet=True)
            check("enable 写入 HTTP_PROXY",
                  store.get("http_proxy") == "http://127.0.0.1:18888", str(store.get("http_proxy")))
            check("enable 写入 HTTPS_PROXY",
                  store.get("https_proxy") == "http://127.0.0.1:18888")
            check("enable 写入 NO_PROXY", "10.0.0.0/8" in store.get("no_proxy", ""))
            bpath = env_proxy.backup_path()
            check("enable 生成原值备份", bpath.is_file())
            if bpath.is_file():
                snap = json.loads(bpath.read_text(encoding="utf-8"))
                check("备份保留了用户原 HTTP_PROXY", snap.get("http_proxy") == "http://corp:8080")
                check("备份未把 EdgeCat 自己写入的值当原值",
                      snap.get("https_proxy", "") == "")

            env_proxy.enable(18888, quiet=True)          # 重复开启不应覆盖备份
            snap2 = json.loads(bpath.read_text(encoding="utf-8"))
            check("重复 enable 不覆盖原值备份", snap2.get("http_proxy") == "http://corp:8080")

            env_proxy.disable(quiet=True)
            check("disable 还原用户原 HTTP_PROXY",
                  store.get("http_proxy") == "http://corp:8080", str(store.get("http_proxy")))
            check("disable 还原用户原 NO_PROXY", store.get("no_proxy") == "corp.local")
            check("disable 删除原本不存在的 HTTPS_PROXY", "https_proxy" not in store)
            check("disable 删除备份文件", not bpath.is_file())

            # (b) 原本没有变量：开启再关闭应回到空
            store.clear()
            env_proxy.enable(18999, quiet=True)
            env_proxy.disable(quiet=True)
            check("无原值时 enable→disable 完全清空", store == {}, str(store))

            # (c) 无备份但用户自己设了代理：disable 不得误删
            store.clear()
            store["http_proxy"] = "http://user:pass@proxy.example:8080"
            env_proxy._del("HTTP_PROXY") if False else None
            # 直接调用 disable（备份不存在）
            if env_proxy.backup_path().exists():
                env_proxy.backup_path().unlink()
            env_proxy.disable(quiet=True)
            check("无备份时不误删用户自己的 HTTP_PROXY",
                  store.get("http_proxy") == "http://user:pass@proxy.example:8080")

            # (d) 无备份但存在旧版 EdgeCat 残留（指向本机回环）：应清理
            store.clear()
            store["http_proxy"] = "http://127.0.0.1:18888"
            store["https_proxy"] = "http://127.0.0.1:18888"
            store["no_proxy"] = "localhost,127.0.0.1"
            env_proxy.disable(quiet=True)
            check("无备份时清理旧版本机代理残留", store == {}, str(store))

            # (e) 无备份但用户自己用了别的本地代理（Clash 7890）：不得误删
            store.clear()
            store["http_proxy"] = "http://127.0.0.1:7890"
            store["https_proxy"] = "http://127.0.0.1:7890"
            store["no_proxy"] = "localhost,192.168.0.0/16"
            env_proxy.disable(quiet=True)
            check("无备份时不误删用户自己的本地代理(7890)",
                  store.get("http_proxy") == "http://127.0.0.1:7890"
                  and store.get("https_proxy") == "http://127.0.0.1:7890",
                  str(store))
            check("无备份时不误删用户的 NO_PROXY",
                  store.get("no_proxy") == "localhost,192.168.0.0/16", str(store))

            # (f) 备份文件损坏：enable 应重建，且不把残留的本机地址当成原值
            store.clear()
            bpath = env_proxy.backup_path()
            bpath.write_text("{not json", encoding="utf-8")
            store["http_proxy"] = "http://127.0.0.1:18888"
            env_proxy.enable(18888, quiet=True)
            snap = json.loads(bpath.read_text(encoding="utf-8"))
            check("损坏备份被重建", isinstance(snap, dict), str(snap))
            check("重建备份不会记下指向本端口的旧值", "http_proxy" not in snap, str(snap))
            env_proxy.disable(quiet=True)
            check("损坏备份还原后不留死端口", store == {}, str(store))

            # (g) 旧版把 EdgeCat 地址写进了备份：还原时丢弃而不是恢复死端口
            store.clear()
            bpath.write_text(json.dumps({"http_proxy": "http://127.0.0.1:18888",
                                         "https_proxy": "http://127.0.0.1:18888"}),
                             encoding="utf-8")
            store["http_proxy"] = "http://127.0.0.1:18888"
            env_proxy.enable(18888, quiet=True)
            snap = json.loads(bpath.read_text(encoding="utf-8"))
            check("enable 会清洗备份里的本机地址", "http_proxy" not in snap, str(snap))
            env_proxy.disable(quiet=True)
            check("备份含本机地址时还原后清空", store == {}, str(store))

            # (h) 仅真实写入/删除时才广播
            store.clear()
            casts.clear()
            env_proxy.enable(18888, quiet=True)
            check("enable 首次写入广播一次", len(casts) == 1, str(len(casts)))
            casts.clear()
            env_proxy.enable(18888, quiet=True)
            check("重复 enable 值未变则不广播", len(casts) == 0, str(len(casts)))
            casts.clear()
            env_proxy.disable(quiet=True)
            check("disable 还原时广播一次", len(casts) == 1, str(len(casts)))
            casts.clear()
            env_proxy.disable(quiet=True)
            check("无残留时 disable 不广播", len(casts) == 0, str(len(casts)))

            # (i) needs_cleanup / inspect
            store.clear()
            check("无痕迹时 needs_cleanup=False", env_proxy.needs_cleanup(18888) is False)
            check("无痕迹时 inspect.active=False", env_proxy.inspect(18888)["active"] is False)
            env_proxy.enable(18888, quiet=True)
            ins = env_proxy.inspect(18888)
            check("enable 后 inspect.active=True 且 backup=True",
                  ins["active"] is True and ins["backup"] is True, str(ins))
            check("enable 后 needs_cleanup=True", env_proxy.needs_cleanup(18888) is True)
            check("inspect 对其它端口 active=False", env_proxy.inspect(18999)["active"] is False)
            env_proxy.disable(quiet=True)
    finally:
        for k, v in real.items():
            setattr(env_proxy, k, v)
        env_proxy._WINDOWS = real_windows

    print("== 3. 单应用启动脚本 ==")
    with tempfile.TemporaryDirectory() as td:
        exe = Path(td) / "Demo App.exe"
        exe.write_bytes(b"MZ")
        script = app_launcher.build_launcher_script(str(exe), port=18999)
        check("脚本含 HTTP_PROXY 端口", "set \"HTTP_PROXY=http://127.0.0.1:18999\"" in script)
        check("脚本含 HTTPS_PROXY", "HTTPS_PROXY=http://127.0.0.1:18999" in script)
        check("脚本含 NO_PROXY", "10.0.0.0/8" in script and "127.0.0.1" in script)
        check("脚本只启动目标 exe", f'start "" "%TARGET%" %*' in script and str(exe) in script)
        check("脚本不调用 setx / 写注册表", "setx" not in script.lower() and "reg add" not in script.lower())
        out = app_launcher.write_launcher(str(exe), port=18999, out_dir=td)
        check("启动脚本已落盘", out.is_file() and out.name.endswith("-EdgeCat.cmd"), str(out))
        body = out.read_text(encoding="mbcs" if os.name == "nt" else "utf-8")
        check("落盘内容与模板一致", "HTTP_PROXY=http://127.0.0.1:18999" in body)
        # 中文名会 ASCII 化成 app，必须带路径哈希防两个中文程序互相覆盖
        (Path(td) / "微信.exe").write_bytes(b"MZ")
        (Path(td) / "钉钉.exe").write_bytes(b"MZ")
        o1 = app_launcher.write_launcher(str(Path(td) / "微信.exe"), out_dir=td)
        o2 = app_launcher.write_launcher(str(Path(td) / "钉钉.exe"), out_dir=td)
        check("中文程序名生成不同脚本不互相覆盖", o1.name != o2.name, f"{o1.name} / {o2.name}")
        u = app_launcher.build_launcher_script(str(exe), port=18999, utf8=True)
        check("UTF-8 回退脚本首行切 65001", "chcp 65001 >nul" in u.splitlines()[:3])
        try:
            app_launcher.write_launcher(str(Path(td) / "nope.exe"), port=18999, out_dir=td)
            check("不存在/非 exe 拒绝生成", False)
        except Exception:
            check("不存在/非 exe 拒绝生成", True)

    print("== 4. 配置 / 启动链 / 界面 / 文档 ==")
    cfg = json.loads((CLIENT / "config.example.json").read_text(encoding="utf-8"))
    check("config.example.json 含 env_proxy_on=false", cfg.get("env_proxy_on") is False)
    check("config.example.json 含 strict_egress=false", cfg.get("strict_egress") is False)

    tc = (CLIENT / "tunnel_client.py").read_text(encoding="utf-8")
    check("tunnel_client 读取 env_proxy_on", 'cfg.get("env_proxy_on")' in tc)
    # 环境变量写入必须晚于监听建立：cleaner 以「端口不通 + 变量存在」当残留还原
    i_listen_fn = tc.find("async def _listen_forever")
    i_bind = tc.find("server = await asyncio.start_server", i_listen_fn)
    i_act = tc.find("_activate_env_proxy(port)", i_listen_fn)
    check("环境变量在监听成功后才写入", 0 < i_bind < i_act, f"bind@{i_bind} act@{i_act}")
    check("main 不再提前写环境变量", "_apply_env_proxy" not in tc
          and "env_proxy.enable(port, quiet=True)" in tc)
    check("严格出口传给 PAC 生成", "strict=bool(STRICT_EGRESS)" in tc)
    i_pac = tc.find("_ap.pac_serving(target, _host_hdr)")
    i_acl = tc.find("proxy_acl.check_peer(\n                    _peer, _lport", i_pac)
    check("ACL 校验位于 PAC 放行之后", i_pac > 0 and i_acl > i_pac,
          f"pac@{i_pac} acl@{i_acl}")
    check("403 日志提示加入进程白名单", "加入「访问控制 → 进程白名单」" in tc)

    ls = (CLIENT / "launch_silent.py").read_text(encoding="utf-8")
    check("launch_silent 传递 --env-proxy on", 'cmd += ["--env-proxy", "on"]' in ls
          and 'cfg.get("env_proxy_on")' in ls or '_cfg.get("env_proxy_on")' in ls)

    gui = (CLIENT / "ecat_gui.py").read_text(encoding="utf-8")
    check("界面含「桌面应用接入」卡片", 'Card(box, "桌面应用接入"' in gui)
    check("桌面应用接入用分段控件区分两种方式",
          '("global", "全局环境变量")' in gui and '("launcher", "单应用启动脚本")' in gui
          and "def _on_env_mode" in gui and "self.env_pane_launcher" in gui)
    check("桌面应用接入状态按真实环境变量显示",
          "env_proxy.inspect(self._current_port())" in gui)
    check("界面含「严格出口」卡片", 'Card(box, "严格出口"' in gui)
    check("界面写入 env_proxy_on", 'write_cfg_keys({"env_proxy_on": want})' in gui)
    check("界面写入 strict_egress", 'write_cfg_keys({"strict_egress": want})' in gui)
    check("界面提供单应用启动脚本入口", "def _make_launcher" in gui and "app_launcher.write_launcher" in gui)
    settings_body = gui[gui.find("class SettingsPage"):gui.find("class AclPage")]
    acl_body = gui[gui.find("class AclPage"):gui.find("class EditorWindow")]
    check("开关未放进设置页", "env_proxy_on" not in settings_body)
    check("访问令牌已移入设置页", 'Card(box, "访问令牌"' in settings_body)
    check("访问控制页不再放访问令牌", 'Card(box, "访问令牌"' not in acl_body)
    i_strict = acl_body.find('Card(box, "严格出口"')
    i_env = acl_body.find('Card(box, "桌面应用接入"')
    i_allow = acl_body.find('Card(box, "进程白名单"')
    check("访问控制卡片顺序：严格出口→桌面应用接入→进程白名单",
          0 <= i_strict < i_env < i_allow, f"{i_strict}/{i_env}/{i_allow}")
    check("关于页升级说明为 v1.0.2 且只列严格出口与桌面应用接入",
          "v1.0.2 两项新增：严格出口、桌面应用接入" in gui
          and "v1.0.1 四项改进" not in gui
          and "入口重排" not in gui)
    check("总览访问控制显示三项",
          '("严格出口", "进程白名单", "全局环境变量")' in gui
          and "def _paint_acl_flag" in gui)
    check("总览访问控制状态用指示灯：绿点亮、灰点灭",
          "dot.configure(fg=T.TONE_OK if on else T.TEXT_3)" in gui
          and '"已开启" if on' not in gui)
    ctrl = (CLIENT / "ecat_control.py").read_text(encoding="utf-8")
    check("collect_status 返回 strict_egress",
          '"strict_egress": bool(cfg.get("strict_egress", False))' in ctrl)
    for kw in ("公用反代节点的提供者与维护者", "Cloudflare Workers 与 Render",
               "edgetunnel 等开源项目的作者", "把踩过的坑写进 issue"):
        check(f"鸣谢保留条目：{kw}", kw in gui)

    for fn in ("proxy_guard.py", "proxy_watchdog.py", "proxy_cleanup.py"):
        t = (CLIENT / fn).read_text(encoding="utf-8")
        check(f"{fn} 会在端口失联时还原环境变量", "env_proxy.disable" in t)
        check(f"{fn} 清理前判断归属且带端口",
              "env_proxy.needs_cleanup(port)" in t and "port=port" in t)
    import apply_proxy
    strict_pac = apply_proxy.pac_script(18888, strict=True)
    loose_pac = apply_proxy.pac_script(18888)
    check("严格出口 PAC 不带 DIRECT 回退",
          'return "PROXY 127.0.0.1:18888";' in strict_pac and "DIRECT" not in strict_pac.split("FindProxyForURL")[1].replace('return "DIRECT"', ""))
    check("普通模式 PAC 仍保留 DIRECT 回退", "PROXY 127.0.0.1:18888; DIRECT" in loose_pac)

    doc = ROOT / "EdgeCat-v1.0.2" / "docs" / "08-桌面应用接入.md"
    check("新增 08-桌面应用接入.md", doc.is_file())
    if doc.is_file():
        d = doc.read_text(encoding="utf-8")
        for kw in ("Claude Desktop", "ChatGPT Desktop", "Antigravity", "respect_system_proxy",
                   "桌面应用接入", "单应用启动脚本"):
            check(f"文档覆盖 {kw}", kw in d)
    up_doc = ROOT / "EdgeCat-v1.0.2" / "docs" / "09-版本升级说明.md"
    check("v1.0.1 升级说明归档到 docs/09", up_doc.is_file()
          and "## v1.0.1" in up_doc.read_text(encoding="utf-8")
          and "PAC 回退" in up_doc.read_text(encoding="utf-8"))

    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
