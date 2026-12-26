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
CLIENT = ROOT / "EdgeCat-v1.0.3" / "dist" / "client"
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
            ("_get", "_set", "_del", "_broadcast", "backup_path", "configured_port",
             "_refresh_shell", "_shell_proxy_state", "_log", "_explorer_pids")}
    real_windows = env_proxy._WINDOWS
    try:
        env_proxy._WINDOWS = True
        casts: list[int] = []
        shell_state = {"residual": False}
        env_proxy._broadcast = lambda: casts.append(1)
        env_proxy.configured_port = lambda default=18888: 18888
        env_proxy._refresh_shell = lambda port, want: None
        env_proxy._shell_proxy_state = lambda port: bool(shell_state["residual"])
        env_proxy._log = lambda msg: None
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

            # (j) v1.0.3：注册表已干净，但 explorer 进程环境块仍带残留 → 仍需清理
            store.clear()
            shell_state["residual"] = True
            check("注册表干净但 explorer 残留 → needs_cleanup=True",
                  env_proxy.needs_cleanup(18888) is True)
            check("inspect 标出 shell_residual", env_proxy.inspect(18888).get("shell_residual") is True)
            refresh_calls: list[tuple[int, bool]] = []
            env_proxy._refresh_shell = lambda port, want: refresh_calls.append((port, bool(want)))
            env_proxy.disable(quiet=True)
            check("disable 在注册表无变化时仍刷新 explorer",
                  bool(refresh_calls) and refresh_calls[-1] == (18888, False), str(refresh_calls))
            shell_state["residual"] = False
            refresh_calls.clear()
            env_proxy.enable(18888, quiet=True)
            check("enable 后也刷新 explorer",
                  bool(refresh_calls) and refresh_calls[-1] == (18888, True), str(refresh_calls))
            env_proxy.disable(quiet=True)

            # (k) v1.0.3 修正：环境块同步只发消息，不杀 explorer；定向补发用指针传 lParam
            src = Path(env_proxy.__file__).read_text(encoding="utf-8")
            check("env_proxy 不含 taskkill / 重启 explorer",
                  "taskkill" not in src and "def _restart_explorer" not in src)
            check("定向补发消息用 UTF-16 缓冲区地址作 LPARAM",
                  "create_unicode_buffer(\"Environment\")" in src
                  and "lparam = ctypes.addressof(buf)" in src)
            env_proxy._explorer_pids = lambda: []
            check("_send_to_explorer_windows 无 explorer 时返回 0 不抛错",
                  env_proxy._send_to_explorer_windows() == 0)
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

    print("== 5. 快捷访问 / 状态猫 / 图标 ==")
    with tempfile.TemporaryDirectory() as td:
        exe = Path(td) / "Demo App.exe"
        exe.write_bytes(b"MZ")
        out = app_launcher.write_launcher(str(exe), port=18999, out_dir=td)
        lst = app_launcher.list_launchers(td)
        check("list_launchers 枚举启动脚本并解析 TARGET",
              len(lst) == 1 and lst[0]["name"] == "Demo App" and lst[0]["target"] == str(exe),
              str(lst))
        check("list_launchers 标出目标存在", lst and lst[0]["exists"] is True)
        (Path(td) / "gone.exe").write_bytes(b"MZ")
        cmd = app_launcher.write_launcher(str(Path(td) / "gone.exe"), port=18999, out_dir=td)
        (Path(td) / "gone.exe").unlink()
        lst2 = {x["script"].name: x for x in app_launcher.list_launchers(td)}
        check("目标被删后 exists=False", cmd.name in lst2 and lst2[cmd.name]["exists"] is False,
              str(lst2.get(cmd.name)))
        _ = out
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        icon_p = app_launcher.set_custom_icon(Path(td) / "Demo App-EdgeCat.cmd", png)
        check("自定义图标写入 launchers/icons", icon_p.is_file() and icon_p.read_bytes() == png)
        app_launcher.clear_custom_icon(Path(td) / "Demo App-EdgeCat.cmd")
        check("恢复默认图标会删除自定义图标", not icon_p.exists())
        check("读取不存在的启动脚本不抛错", app_launcher.parse_launcher_target(Path(td) / "nope.cmd") is None)

        import app_icons
        ico = Path(td) / "sample.png"
        ico.write_bytes(png)
        cached = app_icons.cached_exe_icon(ico, cache_dir=Path(td) / "cache")
        check("非 exe 路径不缓存图标", cached is None)
        sys_exe = Path(os.environ.get("WINDIR", r"C:\Windows")) / "explorer.exe"
        if sys_exe.is_file():
            data = app_icons.icon_png(sys_exe, out=64)
            check("icon_png 从 explorer.exe 提取 64px PNG",
                  isinstance(data, (bytes, bytearray)) and bytes(data[:8]) == b"\x89PNG\r\n\x1a\n"
                  and len(data) > 100, str(len(data) if data else 0))
            cp = app_icons.cached_exe_icon(sys_exe, cache_dir=Path(td) / "cache")
            check("cached_exe_icon 落盘缓存", cp is not None and cp.is_file()
                  and cp.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n")

    gui = (CLIENT / "ecat_gui.py").read_text(encoding="utf-8")
    ui = (CLIENT / "ecat_ui.py").read_text(encoding="utf-8")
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
    check("关于页升级说明精简分类汇总（相对 v1.0.2 版本）",
          "相对 v1.0.2 版本的主要改动" in gui
          and "总览改为仪表盘" in gui
          and '("界面", [' in gui and '("桌面应用接入", [' in gui
          and '("其它", [' in gui
          and "v1.0.1 四项改进" not in gui
          and "相对 v1.0.3 发布版的全部改动" not in gui
          and "入口重排" not in gui
          and "总览实时信息改为七列" not in gui)
    check("升级说明不标注额外修订包号（软件即 v1.0.3）",
          "1.0.3.1" not in gui and "修订重打包" not in gui)
    check("总览状态用三态动效小猫（行走 / 端坐 / 蜷睡）",
          "class CatSprite" in ui and "_draw_walk" in ui and "_draw_sit" in ui
          and "_draw_sleep" in ui and "self.cat.set(" in gui
          and 'mode = "walk"' not in gui and "_pulse_dot" not in gui)
    check("总览状态改掉呼吸点 / 大圆环",
          "def _pulse_dot" not in gui and "self._pulse" not in gui
          and "StatusRing" not in gui)
    check("访问控制三项是带图标的跳转链接而非状态点",
          "def _make_acl_link" in gui and "def _open_acl" in gui
          and "class Glyph" in ui and "def focus_section" in gui
          and "def _paint_acl_flag" in gui
          and 'dot.configure(fg=T.TONE_OK if on else T.TEXT_3)' not in gui
          and "def _make_behavior_cell" not in gui
          and "def _sync_behavior" not in gui
          and "接入与驻留" not in gui)
    check("总览三列事实自然宽，进程与上游 Worker 同列对齐",
          "grid.columnconfigure(2, weight=1)" in gui
          and "grid.columnconfigure(1, weight=0)" in gui
          and "self._proc_cell.grid(row=1, column=2" in gui)
    check("快捷访问：五个默认站点 + 启动脚本快捷方式 + 图标",
          all(u in gui for u in ("https://duckduckgo.com", "https://www.google.com",
                                 "https://chatgpt.com", "https://claude.ai",
                                 "https://antigravity.google.com"))
          and "class QuickTile" in gui and "def _rebuild_quick" in gui
          and "app_icons.cached_exe_icon" in gui
          and "def _change_app_icon" in gui and "def _reset_app_icon" in gui
          and "def _launch_app" in gui and "def _open_url" in gui)
    check("窗口重排只认顶层/视口 Configure + 立即落定（无延迟动画）",
          "self.after_cancel(self._fit_job)" in gui
          and 'self.app.bind("<Configure>", self._fit_chart' in gui
          and 'getattr(event, "widget", None)' in gui
          and 'w is not self.app and w is not getattr(self, "scroll", None).canvas' in gui
          and "def _fit_run" in gui and "def _set_info_height" in gui
          and "def _start_fit_anim" in gui and "def _anim_step" in gui
          and "hold_bar(True)" in gui and "hold_bar(False)" in gui
          and "def prefetch_status" in gui and "def settle_initial" in gui
          and "self.update_idletasks()" not in gui[gui.find("def _fit_chart"):gui.find("def _set_info_height")])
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

    doc = ROOT / "EdgeCat-v1.0.3" / "docs" / "06-桌面应用接入.md"
    check("新增 06-桌面应用接入.md", doc.is_file())
    if doc.is_file():
        d = doc.read_text(encoding="utf-8")
        for kw in ("Claude Desktop", "ChatGPT Desktop", "Antigravity", "respect_system_proxy",
                   "桌面应用接入", "单应用启动脚本"):
            check(f"文档覆盖 {kw}", kw in d)
    up_doc = ROOT / "EdgeCat-v1.0.3" / "docs" / "11-版本升级说明.md"
    check("v1.0.1 升级说明归档到 docs/11", up_doc.is_file()
          and "## v1.0.1" in up_doc.read_text(encoding="utf-8")
          and "PAC 回退" in up_doc.read_text(encoding="utf-8"))

    # 多 Cloudflare 账号：图形向导必须能点选账号，后端不得在无 stdin 时 input()
    check("API cf-check 支持 --account 指定已选账号",
          '"--account"' in (CLIENT / "ecat_setup_api.py").read_text(encoding="utf-8")
          and "need_account" in (CLIENT / "ecat_setup_api.py").read_text(encoding="utf-8"))
    check("图形向导有账号点选列表（_show_cf_pick / need_account）",
          "def _show_cf_pick" in gui and "need_account" in gui
          and "cf_pick_rows" in gui)
    import builtins, contextlib, io as _io
    import ecat_setup_api as api
    import ecat_setup as setup
    ov, ol, oc = setup.cf_verify_token, setup.cf_list_accounts, setup.cf_call
    try:
        setup.cf_verify_token = lambda t: True
        setup.cf_list_accounts = lambda t: [{"id": "a" * 32, "name": "甲"},
                                             {"id": "b" * 32, "name": "乙"}]
        setup.cf_call = lambda m, p, t, **k: (200, {"success": True,
                                                   "result": {"subdomain": "demo"}})

        def call_check(*args):
            buf = _io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = api.act_cf_check(*args)
            res = {}
            for ln in buf.getvalue().splitlines():
                if ln.startswith("@@RESULT@@"):
                    res = json.loads(ln[len("@@RESULT@@"):])
            return rc, res

        rc, res = call_check("tok")
        check("cf-check 多账号返回 need_account + accounts（不调 input()）",
              rc == 1 and res.get("need_account") is True
              and len(res.get("accounts") or []) == 2)
        rc, res = call_check("tok", "b" * 32)
        check("cf-check 选定账号后返回 account 与子域",
              rc == 0 and res.get("account") == "b" * 32
              and res.get("subdomain") == "demo")
        check("cf_account_id 非交互终端不调用 input()（isatty 保护）",
              "isatty()" in (CLIENT / "ecat_setup.py").read_text(encoding="utf-8")
              and "allow_prompt" in (CLIENT / "ecat_setup.py").read_text(encoding="utf-8"))
    finally:
        setup.cf_verify_token, setup.cf_list_accounts, setup.cf_call = ov, ol, oc

    # 安装向导第 5 步：五个自建落点平台指引 + Render / GitHub 令牌权限建议
    check("向导第 5 步含五个落点平台分段（Render/Cloady/ClawCloud/Oracle ARM/VPS）",
          "LANDING_TABS" in gui and "class Segmented" in ui
          and all(k in gui for k in ('("render", "Render")', '("cloady", "Cloady")',
                                     '("clawcloud", "ClawCloud")',
                                     '("oracle", "Oracle ARM")',
                                     '("vps", "VPS / 其它")')))
    check("向导为各平台给出编号部署步骤与落点地址写入入口",
          "def _build_manual_landing_panel" in gui and "def _apply_manual_landing" in gui
          and all(k in gui for k in ("LANDING_MANUAL_STEPS", "def _wizard_step",
                                     "写入 Worker", "复制令牌", "准备代码仓库")))
    check("Render Key 权限建议写明 Workspace / Services 读写 / Workspaces 只读",
          "Render API Key · 权限建议" in gui
          and "Services（Read & write" in gui and "Workspaces 保持 Read" in gui
          and "只在创建时显示一次" in gui)
    check("GitHub Token 建议指明 classic + repo，不要 Fine-grained",
          "Tokens (classic)" in gui and "Fine-grained Token 不能新建仓库" in gui
          and "只勾 repo 大类" in gui)
    api_s = (CLIENT / "ecat_setup_api.py").read_text(encoding="utf-8")
    check("API 新增 push-landing（只推落点仓库，Token 走环境变量）",
          '"push-landing"' in api_s and "def act_push_landing_repo" in api_s
          and 'env["GITHUB_TOKEN"] = gh_token' in api_s
          and '"--push-only"' in api_s)
    check("向导支持准备代码仓库与多平台文案（Cloady/ClawCloud/Oracle/VPS）",
          "def _push_landing_repo" in gui and "push-landing" in gui
          and all(w in gui for w in ("cloady.io", "clawcloudrun.com",
                                     "Ampere A1", "systemd")))

    # 第 6 步「完成」按钮反馈：区分"正在收尾"与"已完成"，避免静默无反应
    check("向导第 6 步完成态区分 _finishing / _done 并给出明确反馈",
          "self._finishing = False" in gui and "self._done = False" in gui
          and "安装收尾正在进行中" in gui and "完成并进入总览" in gui
          and "self.btn_next.set_enabled(False)" in gui
          and "self.finish_text.append(\"✔ 安装完成" in gui)
    check("_after_finish 重置 _finishing 并更新状态栏与总览",
          "self._finishing = False\n        self._done = True" in gui
          and "self.app.nav.set_status(\"安装完成" in gui
          and "self.app.pages[\"dash\"].refresh()" in gui)

    # Cloady 部署指引纠偏：固定端口 3000 + 免费额度区域，避免按 8080 填导致 502
    check("Cloady 指引含 PORT=3000 与 EU1/USE1/USW1 免费区域",
          "PORT=3000" in gui and "EU1" in gui and "USE1" in gui and "USW1" in gui
          and "漏设会 502" in gui)

    print("\n" + "=" * 56)
    print(f"RESULT: PASS={PASS}  FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
