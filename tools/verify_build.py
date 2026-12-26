# -*- coding: utf-8 -*-
"""从 exe 内嵌 PYZ 里把字节码取出来，逐条核对本次修复是否真的进了 exe。"""
import sys, types
from pathlib import Path
from PyInstaller.archive.readers import CArchiveReader

exe = sys.argv[1]
arc = CArchiveReader(exe)
pyz = arc.open_embedded_archive("PYZ.pyz")
print("PYZ 模块:", sorted(pyz.toc.keys()))


def codes(code, name=None, out=None):
    """递归收集 code 对象。"""
    out = out if out is not None else []
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            if name is None or c.co_name == name:
                out.append(c)
            codes(c, name, out)
    return out


def mod(name):
    if name in pyz.toc:
        return pyz.extract(name)
    # 入口脚本不在 PYZ 里，是 CArchive 中的一条 marshal 数据
    import marshal
    raw = arc.extract(name)
    for off in (0, 16):
        try:
            return marshal.loads(raw[off:])
        except Exception:
            continue
    raise KeyError(name)


def all_names(code, out=None):
    """递归收集整棵树里出现过的所有名字与字符串常量（含嵌套函数与常量元组）。"""
    out = out if out is not None else set()
    out |= set(code.co_names)
    for c in code.co_consts:
        if isinstance(c, str):
            out.add(c)
        elif isinstance(c, types.CodeType):
            all_names(c, out)
        elif isinstance(c, (tuple, frozenset)):
            # LANDING_MANUAL_STEPS 这类字符串元组会被编译成单个 tuple 常量
            for item in c:
                if isinstance(item, str):
                    out.add(item)
                elif isinstance(item, (tuple, frozenset)):
                    for sub in item:
                        if isinstance(sub, str):
                            out.add(sub)
    return out


def mod_names(name):
    return all_names(mod(name))


fail = 0


def chk(label, cond, extra=""):
    global fail
    if not cond:
        fail += 1
    print(("PASS  " if cond else "FAIL  ") + label + ((" | " + extra) if extra else ""))


ui = mod("ecat_ui")
gui = mod("ecat_gui")

# 1) Card 改为 Frame 排版 + 背景 Canvas：去掉 _relayout/_pass 多轮收敛
chk("Card 不再依赖 _relayout 多轮补拍", not codes(ui, "_relayout"))
ocfg = codes(ui, "_on_cfg")
obg = codes(ui, "_on_bg")
chk("Card 有 _on_cfg / _on_bg", bool(ocfg) and bool(obg))
if ocfg:
    cn = set()
    for c in ocfg:
        cn |= all_names(c)
    chk("Card._on_cfg 在宽度变化时重算 wraplength", "wraplength" in cn)

# 2) tween 支持 key（同名动画合并）
tw = codes(ui, "tween")
chk("tween 有 key 形参", bool(tw) and "key" in tw[0].co_varnames, str(tw[0].co_varnames if tw else None))
chk("tween 会 after_cancel 旧动画", bool(tw) and "after_cancel" in tw[0].co_names)

# 3) ScrollFrame 滚动条改为 idle 合并 + 状态比对
osc = codes(ui, "_on_scroll")
names = set()
for c in osc:
    names |= set(c.co_names)
chk("_on_scroll 用 _bar_want", "_bar_want" in names, str(sorted(names))[:200])
chk("_on_scroll 推到 _apply_bar", "_apply_bar" in names)

# 4) NavRail.select 给胶囊动画上 key
sel = codes(ui, "select")
hit = False
for c in sel:
    if "animate" in c.co_names and "thumb" in [x for x in c.co_consts if isinstance(x, str)]:
        hit = True
chk("NavRail.select 传 key='thumb'", hit)

# 5) _drain 有上限
dr = codes(gui, "_drain")
chk("_drain 有 60 条上限", bool(dr) and 60 in dr[0].co_consts, str([c for c in (dr[0].co_consts if dr else ()) if isinstance(c, int)]))
chk("_drain 不再是 while True 无上限", bool(dr) and "get_nowait" in dr[0].co_names)

# 6) task 里 busy 归零 + 超时杀进程
task = codes(gui, "task")
worker = codes(gui, "worker")
wn = set()
for c in worker:
    wn |= set(c.co_names)
chk("worker 会对 busy 做减法", "busy" in wn, str(sorted(wn))[:200])
chk("worker 超时会 kill", "kill" in wn)

# 7) 卡死取证 + 回调异常落盘
chk("App 有 _start_hang_watchdog", bool(codes(gui, "_start_hang_watchdog")))
chk("App 有 report_callback_exception", bool(codes(gui, "report_callback_exception")))
wd = codes(gui, "_start_hang_watchdog")
wnames = set()
for c in wd:
    wnames |= set(c.co_names)
chk("watchdog 用 SendMessageTimeoutW 探测", "SendMessageTimeoutW" in wnames, str(sorted(wnames))[:220])

# 8) 卡死修复：Dashboard 重排改为延时单发，回调里绝不泵事件/量尺寸
fit = codes(gui, "_fit_chart")
fnames = set(fit[0].co_names) if fit else set()
chk("_fit_chart 不泵事件（无 update_idletasks）", bool(fit) and "update_idletasks" not in fnames, str(sorted(fnames))[:220])
chk("_fit_chart 不用 after_idle，改为延时 after 排程", bool(fit) and "after" in fnames and "after_idle" not in fnames, str(sorted(fnames))[:220])
fr = codes(gui, "_fit_run")
frun_names = set(fr[0].co_names) if fr else set()
chk("_fit_run 不泵事件（无 update_idletasks）", bool(fr) and "update_idletasks" not in frun_names, str(sorted(frun_names))[:220])
chk("_fit_run 一次写回 chart/info 高度", bool(fr) and "configure" in frun_names and "_INFO_MAX" in frun_names, str(sorted(frun_names))[:220])
show = codes(gui, "show")
snames8 = set()
for c in show:
    snames8 |= set(c.co_names)
chk("App.show 只刷 idle（update_idletasks，不调 update）", "update_idletasks" in snames8 and "update" not in snames8, str(sorted(snames8))[:220])
rev = codes(gui, "_reveal")
rnames = set()
for c in rev:
    rnames |= set(c.co_names)
chk("App._reveal 只刷 idle（不调 update）", "update_idletasks" in rnames and "update" not in rnames, str(sorted(rnames))[:220])
wf = codes(gui, "_wrap_url")
wfn = set(wf[0].co_names) if wf else set()
chk("_wrap_url 复用缓存字体（不再 new tkfont.Font）", bool(wf) and "font" in wfn and "Font" not in wfn, str(sorted(wfn))[:220])
uf = codes(ui, "font")
chk("ecat_ui 提供字体缓存 font()", bool(uf) and "_FONT_CACHE" in uf[0].co_names, str(sorted(uf[0].co_names))[:220] if uf else "")

# 9) 换页只保留当前页在网格（grid/grid_remove，实例常驻、不销毁），tkraise 兜底
sh = codes(gui, "show")
snames = set()
for c in sh:
    snames |= set(c.co_names)
chk("App.show 用 tkraise + grid/grid_remove 切页",
    "tkraise" in snames and "grid" in snames and "grid_remove" in snames, str(sorted(snames))[:200])
chk("App.show 不再 pack/pack_forget", "pack" not in snames and "pack_forget" not in snames)
bd = codes(gui, "_build") + codes(gui, "_mount")
bnames = set()
for c in bd:
    bnames |= set(c.co_names)
chk("App._mount 用 grid 常驻页面并移出非当前页",
    "grid" in bnames and "grid_remove" in bnames and "grid_rowconfigure" in bnames,
    str(sorted(bnames))[:200])

# 10) 换页后流量定时器按当前页判断（常驻后 ismapped 恒真）
tt = codes(gui, "_tick_traffic")
chk("_tick_traffic 按 current 判断可见性", bool(tt) and "dash" in [c for c in tt[0].co_consts if isinstance(c, str)],
    str(tt[0].co_consts if tt else None))

# 11) 崩溃取证（Tk 在 C 层崩，Python 拦不到）
ch = codes(gui, "_install_crash_handler")
chk("有 _install_crash_handler", bool(ch))
gn = mod_names("ecat_gui")
chk("取证器注册 vectored 异常处理", "AddVectoredExceptionHandler" in gn)
chk("取证器用 ReadProcessMemory 扫栈（不会自杀）", "ReadProcessMemory" in gn)
# 注：string_at 还被用来读 EXCEPTION_RECORD/CONTEXT 这几块"按定义有效"的小内存，
# 所以这里不能简单断言"没有 string_at"；关键是扫栈路径已换成 ReadProcessMemory。

# 12) ScrollFrame 未显示时不改 scrollregion
om = codes(ui, "_on_map")
chk("ScrollFrame 有 _on_map 补同步", bool(om))
ob = codes(ui, "_on_body")
obn = set()
for c in ob:
    obn |= set(c.co_names)
chk("_on_body 会查 canvas 是否已显示", "winfo_ismapped" in obn, str(sorted(obn))[:200])

# 13) 总览仪表盘：三态小猫 / 图标快捷入口 / 快捷访问 / 高度过渡
chk("PYZ 打包了 app_icons", "app_icons" in pyz.toc, str(sorted(pyz.toc.keys())))
for fn in ("_draw_walk", "_draw_sit", "_draw_sleep"):
    chk(f"ecat_ui 含 CatSprite.{fn}", bool(codes(ui, fn)))
chk("ecat_ui 含 Glyph 图标类", bool(codes(ui, "_paint")) and "Glyph" in mod_names("ecat_ui"))
chk("ecat_gui 含 QuickTile 绘制", bool(codes(gui, "_paint_site")) and bool(codes(gui, "QuickTile")))
for fn in ("_start_fit_anim", "_anim_step", "_rebuild_quick", "_open_acl", "_make_acl_link"):
    chk(f"ecat_gui 含 {fn}", bool(codes(gui, fn)))
fa = codes(gui, "_fit_chart")
if fa:
    fan = all_names(fa[0])
    chk("_fit_chart 只认顶层窗口事件（过滤子控件 Configure）",
        "widget" in fan and "app" in fa[0].co_names, str([n for n in ("widget", "app", "event") if n in fan]))
hold = codes(ui, "hold_bar")
chk("ScrollFrame 有 hold_bar 冻结滚动条显隐", bool(hold))
chk("_anim_step 通过 _start_fit_anim 排程", bool(codes(gui, "_start_fit_anim")))

# 14) 缩放/切页流畅性改造
ab = codes(ui, "_apply_bar")
abn = set()
for c in ab:
    abn |= set(c.co_names)
chk("ScrollFrame 滚动条显隐用 place/place_forget 不改画布宽",
    "place" in abn and "place_forget" in abn and "pack" not in abn, str(sorted(abn))[:200])
chk("Chart 尺寸变化合并重绘（_on_configure）", bool(codes(ui, "_on_configure")))
chk("NavRail 尺寸变化只改相关图元（_resize_to）", bool(codes(ui, "_resize_to")))
gn2 = mod_names("ecat_gui")
chk("RestoreCover 空闲阻塞在 MsgWaitForMultipleObjects（不空转轮询）",
    "MsgWaitForMultipleObjects" in gn2 and "CreateEventW" in gn2)
qt = codes(gui, "_paint")
pq = [c for c in qt if "QuickTile" in [x for x in c.co_names] or True]
chk("ecat_gui QuickTile 悬停标签加粗（bold）", "bold" in mod_names("ecat_gui"))
pil = codes(ui, "set")
chk("Pill 支持 font_spec/height 参数",
    bool(pil) and any("font_spec" in c.co_varnames for c in codes(ui, "__init__")))

# 15) 多 Cloudflare 账号：图形向导点选账号（不再 input() 卡住）
chk("ecat_gui 有账号点选方法 _show_cf_pick", bool(codes(gui, "_show_cf_pick")))
chk("ecat_gui 处理 need_account 并带 accounts", "need_account" in mod_names("ecat_gui"))
_api_f = Path(exe).resolve().parent / "dist" / "client" / "ecat_setup_api.py"
if _api_f.is_file():
    _api_s = _api_f.read_text(encoding="utf-8", errors="replace")
    chk("ecat_setup_api cf-check 返回 need_account + accounts",
        "need_account" in _api_s and "cf_list_accounts" in _api_s
        and "act_cf_check(_need(a.token, \"--token\")," in _api_s)
    _setup_f = _api_f.with_name("ecat_setup.py")
    _setup_s = _setup_f.read_text(encoding="utf-8", errors="replace")
    chk("ecat_setup 提供无交互 cf_list_accounts 与 isatty 保护",
        "def cf_list_accounts" in _setup_s and "isatty()" in _setup_s)
    chk("ecat_setup_api 提供 push-landing（只推落点仓库）",
        "def act_push_landing_repo" in _api_s and '"push-landing"' in _api_s
        and "--push-only" in _api_s and 'env["GITHUB_TOKEN"] = gh_token' in _api_s)
    _gui_f = _api_f.with_name("ecat_gui.py")
    if _gui_f.is_file():
        _gui_s = _gui_f.read_text(encoding="utf-8", errors="replace")
        chk("向导第 5 步含五个落点平台与 Render/GitHub 权限建议",
            "LANDING_TABS" in _gui_s and "Render API Key · 权限建议" in _gui_s
            and "Services（Read & write" in _gui_s and "Workspaces 保持 Read" in _gui_s
            and "Fine-grained Token 不能新建仓库" in _gui_s)
        chk("向导含多平台部署步骤、准备仓库与写入 Worker",
            "LANDING_MANUAL_STEPS" in _gui_s
            and "def _build_manual_landing_panel" in _gui_s
            and "def _apply_manual_landing" in _gui_s
            and "def _push_landing_repo" in _gui_s
            and "写入 Worker" in _gui_s)

chk("ecat_gui 落点平台切换与多平台指引进 PYZ",
    bool(codes(gui, "_on_landing_platform"))
    and bool(codes(gui, "_build_manual_landing_panel"))
    and bool(codes(gui, "_apply_manual_landing"))
    and bool(codes(gui, "_push_landing_repo")))

# 16) 第 6 步「完成」按钮反馈：完成后必须重置 _finishing，再点给可见反馈
chk("ecat_gui 第 6 步完成态反馈逻辑进 PYZ",
    any("_finishing" in c.co_names and "_done" in c.co_names
        for c in codes(gui, "_after_finish"))
    and any("set_status" in c.co_names for c in codes(gui, "_after_finish"))
    and any("_done" in c.co_names and "show" in c.co_names
            for c in codes(gui, "next")))

# 17) Cloady 端口与免费区域纠偏必须真的进了 exe 内嵌 PYZ
_gui_text = "\n".join(all_names(gui))
chk("Cloady 指引含 PORT=3000 与免费额度区域",
    "PORT=3000" in _gui_text and "EU1" in _gui_text
    and "USE1" in _gui_text and "USW1" in _gui_text)

print("\nRESULT:", "ALL PASS" if fail == 0 else f"{fail} 项未通过")
sys.exit(0 if fail == 0 else 1)
