# -*- coding: utf-8 -*-
"""从 exe 内嵌 PYZ 里把字节码取出来，逐条核对本次修复是否真的进了 exe。"""
import sys, types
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
    """递归收集整棵树里出现过的所有名字与字符串常量（含嵌套函数）。"""
    out = out if out is not None else set()
    out |= set(code.co_names)
    for c in code.co_consts:
        if isinstance(c, str):
            out.add(c)
        elif isinstance(c, types.CodeType):
            all_names(c, out)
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

# 1) Card._relayout 不再调 update_idletasks，改用 _pass 补拍
rel = codes(ui, "_relayout")
chk("找到 Card._relayout", len(rel) >= 1, f"n={len(rel)}")
if rel:
    names = set()
    for c in rel:
        names |= set(c.co_names)
    chk("_relayout 已去掉 update_idletasks", "update_idletasks" not in names, str(sorted(names)))
    chk("_relayout 引入 _pass 补拍", "_pass" in names, str(sorted(names)))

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

# 8) _fit_chart 护栏改 after(1)
fit = codes(gui, "_fit_chart")
chk("_fit_chart 护栏不再用 after_idle", bool(fit) and "after_idle" not in fit[0].co_names, str(fit[0].co_names if fit else None))

# 9) 换页改为常驻堆叠（tkraise），不再 pack/unmap
sh = codes(gui, "show")
snames = set()
for c in sh:
    snames |= set(c.co_names)
chk("App.show 用 tkraise 切页", "tkraise" in snames, str(sorted(snames))[:200])
chk("App.show 不再 pack/pack_forget", "pack" not in snames and "pack_forget" not in snames)
bd = codes(gui, "_build")
bnames = set()
for c in bd:
    bnames |= set(c.co_names)
chk("App._build 用 grid 常驻页面", "grid" in bnames and "grid_rowconfigure" in bnames,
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

print("\nRESULT:", "ALL PASS" if fail == 0 else f"{fail} 项未通过")
sys.exit(0 if fail == 0 else 1)
