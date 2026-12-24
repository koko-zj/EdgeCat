# -*- coding: utf-8 -*-
"""EdgeCat 界面组件库 —— 一套克制的、偏 Apple 的浅色设计系统。

为什么单独一层
--------------
tkinter 自带的控件是 Win95 味的直角灰框：圆角、悬停过渡、开关滑动这些东西
它一个都没有。把它们全部塞进页面代码里，页面会长到没法读；而且同一个按钮
在东家画一遍、西家再画一遍，风格必然走形。所以这里集中实现「画一次、处处用」。

设计取向
--------
* **低对比、多层灰**：背景 #F5F5F7、卡片纯白、分隔线 #E8E8ED。层次靠明度差，
  不靠阴影堆叠 —— 阴影在 Tk 里只能用色块模拟，重了就脏。
* **一个强调色**：只有 #0071E3 一种蓝，且只用于「当前选中」「主要动作」。
  状态色（绿/橙/红）只在状态点上出现，不铺满按钮。
* **动效只做三件事**：悬停 120ms 变色、开关 180ms 位移、导航 220ms 滑块。
  动效是让操作有回应，不是表演；超过 250ms 就开始显得拖。
* **圆角 10–14px**：卡片 14、按钮 9、输入框 9、导航项 10。半径随尺寸走，
  小控件用大圆角会变成胶囊，那是另一种语言。

实现要点
--------
Tk 的 Canvas 没有抗锯齿也没有透明度，所以：

* 圆角用 ``create_polygon(smooth=True)`` 近似，浅色底 + 低对比边框下锯齿不可见；
* 「透明」一律改成「继承父容器的背景色」，因此每个组件都要能问出父底色；
* 所有动画由 ``after`` 驱动并带 ``winfo_exists`` 保护，窗口关掉后回调不会炸。
"""

from __future__ import annotations

import math
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

# ============================ DPI 缩放 ============================
#
# Tk 默认不做 DPI 感知。150% 缩放时 Windows 把整块窗口当图片放大 1.5 倍再贴到
# 屏幕上 —— 字被重采样成灰边、圆角被拉成台阶，这就是"毛糙有刺"的来源。
#
# 声明 per-monitor v2 之后界面按物理像素画，字由 Tk 按 dpi/72 自己放大（变清晰），
# 但**代码里的像素常量不会跟着放大**：36px 的输入框配 20px 的字就挤成一团。
# 所以要有全局倍数 S —— 几何尺寸统一过 sp()，字体交给 Tk，两边同步放大。
#
# 页面代码里两百多个 pack(pady=…) 不去逐个改写，直接在 pack/grid 这一层拦住
# 乘 S：写的人继续按设计稿数字写，读数的人按物理像素算。

S = 1.0


def init_scale(factor: float) -> None:
    """按系统 DPI 设定全局倍数（1.0 = 96dpi）。必须在建界面之前调用。"""
    global S
    try:
        S = max(0.75, min(3.0, float(factor)))
    except (TypeError, ValueError):
        S = 1.0


def sp(v):
    """设计稿像素 → 当前 DPI 下的像素。非数值原样返回。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return v
    return int(round(v * S))


def _scale_pad(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return int(round(v * S))
    if isinstance(v, (tuple, list)):
        return tuple(_scale_pad(x) for x in v)
    return v


def _scale_kw(kw: dict) -> dict:
    out = None
    for k in ("padx", "pady", "ipadx", "ipady"):
        if k in kw:
            if out is None:
                out = dict(kw)
            out[k] = _scale_pad(kw[k])
    return kw if out is None else out


def _install_scale_patches() -> None:
    orig_pack = tk.Pack.pack
    orig_pack_cfg = tk.Pack.pack_configure
    orig_grid = tk.Grid.grid
    orig_grid_cfg = tk.Grid.grid_configure

    def pack(self, cnf={}, **kw):
        return orig_pack(self, cnf, **_scale_kw(kw))

    def pack_configure(self, cnf={}, **kw):
        return orig_pack_cfg(self, cnf, **_scale_kw(kw))

    def grid(self, cnf={}, **kw):
        return orig_grid(self, cnf, **_scale_kw(kw))

    def grid_configure(self, cnf={}, **kw):
        return orig_grid_cfg(self, cnf, **_scale_kw(kw))

    tk.Pack.pack = pack
    tk.Pack.pack_configure = pack_configure
    tk.Grid.grid = grid
    tk.Grid.grid_configure = grid_configure


_install_scale_patches()

# ============================ 色板 ============================


class T:
    """一处改色，全界面跟随。命名按角色，不按色相。"""

    BG = "#f5f5f7"          # 窗口底（Apple 灰）
    BG_SOFT = "#fbfbfd"
    CARD = "#ffffff"
    SIDE = "#ffffff"        # 侧栏与卡片同白，靠 1px 线分层
    SIDE_LINE = "#e8e8ed"

    LINE = "#e8e8ed"        # 卡片描边
    LINE_SOFT = "#f0f0f3"   # 卡内分隔
    LOG_LINE = "#e4e4ea"    # 日志面板描边（比卡片线略深一点，否则看不出边界）
    FILL = "#f5f5f7"        # 次级填充（输入框、次级按钮）

    TEXT = "#1d1d1f"
    TEXT_2 = "#6e6e73"      # 次级文字
    TEXT_3 = "#a1a1a6"      # 三级/占位

    # 页头副标题专用：很浅的蓝。v6 按用户要求再淡一档（#4a8ce0 → #5e9ce6）——
    # 副标题是「一句话气质」，不该和正文抢注意力；它在 #f5f5f7 上的对比度约
    # 2.5:1，属于「看得见但退到后面」的层级，和主强调蓝同族，不会显得脏。
    # 注意别再往浅里走（#7fb2eb 起对比度只剩 1.9:1，白底上像印刷漏色）。
    TEXT_NOTE = "#5e9ce6"

    # 系统蓝。原来的 #0071e3 在浅灰底上偏灰绿，看着"脏"；#007aff 是 iOS/macOS
    # 控件的系统蓝，同明度下饱和度高、色相纯，配白字也不刺眼。
    ACCENT = "#007aff"
    ACCENT_HOVER = "#3395ff"
    ACCENT_DOWN = "#0063cc"
    ACCENT_SOFT = "#eaf3ff"   # 浅蓝底（ghost 悬停、导航非强调变体）
    ON_ACCENT = "#e8f0fb"     # 强调色上的文字：极浅的灰蓝，不用纯白

    GREEN = "#28a745"
    GREEN_SOFT = "#e9f8ee"
    ORANGE = "#e07b00"
    ORANGE_SOFT = "#fff4e5"
    RED = "#e0342b"
    RED_SOFT = "#ffedec"

    # ---- 状态点专用色（Apple 系统色）----
    # 只用于总览状态卡的圆点与状态词。v10 的静音色（#3f9c72 等）在白底上偏
    # 灰、圆点又只有 6pt，扫一眼几乎看不见；v11 改用 Apple HIG 的系统绿 /
    # 橙 / 灰，圆点放大到与标签同字号（9pt），并加粗状态词。
    # 绿 = iOS/macOS systemGreen（#34C759），不要换回 Bootstrap 的 #28a745
    # 或旧的青绿色；橙 = systemOrange（#FF9500），灰 = systemGray（#8E8E93）。
    TONE_OK = "#34c759"       # Apple systemGreen：正常
    TONE_WARN = "#ff9500"     # Apple systemOrange：该好没好
    TONE_IDLE = "#8e8e93"     # Apple systemGray：本来就没运行，不是错

    DARK = "#1c1c1e"


FIELD_BG = "#eef3fa"      # 输入框底：浅蓝灰，白卡上一眼就看出"这里能填"
FIELD_BG_FOCUS = "#ffffff"
FIELD_LINE = "#d6e3f5"
FIELD_LINE_FOCUS = T.ACCENT

UI_FAMILY = "Microsoft YaHei UI"
MONO_FAMILY = "Consolas"


def ui(size: int = 10, weight: str = "normal") -> tuple:
    return (UI_FAMILY, size, weight) if weight != "normal" else (UI_FAMILY, size)


def mono(size: int = 9) -> tuple:
    return (MONO_FAMILY, size)


# ============================ 基础工具 ============================


def parent_bg(widget: tk.Misc) -> str:
    """父容器底色。Tk 没有真正的透明，只能靠这个假装。"""
    try:
        bg = widget.cget("bg")
        if bg:
            return str(bg)
    except tk.TclError:
        pass
    try:
        return str(widget.cget("background"))
    except tk.TclError:
        return T.BG


def _mix(c1: str, c2: str, t: float) -> str:
    """两色线性插值，t=0 取 c1，t=1 取 c2。"""
    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def autowrap(label: tk.Label, ref: tk.Misc | None = None,
             pad: int = 4, min_w: int = 180) -> tk.Label:
    """让 wraplength 跟着容器实际宽度走，而不是钉死一个像素上限。

    为什么会折行得莫名其妙
    ----------------------
    Tk 的 ``wraplength`` 是**绝对**上限：写 560 就永远在 560px 处折，哪怕窗口
    宽到 1200 —— 文字明明一行放得下，却提前断成两行。窗口拉宽也不会变，因为
    这个值不会跟着容器变。反过来，完全不设 wraplength 又会在窄窗口里被裁掉。

    所以正确做法是每次容器改宽就重算一次。这里只在宽度真的变了才 configure，
    避免「改 wraplength → 标签变高 → 父容器 Configure → 再改」的回环。

    ``ref`` 缺省取 ``label.master``（pack fill="x" 时两者等宽）。
    """
    ref = ref if ref is not None else label.master
    state = {"w": 0}

    def _fit(_e=None) -> None:
        try:
            if not label.winfo_exists():
                return
            w = int(ref.winfo_width())
        except (tk.TclError, AttributeError):
            return
        if w <= 1:                      # 还没被布局过，等下一次 Configure
            return
        # 留 pad 像素给描边/边距，否则最后一个字刚好被挤到下一行
        want = max(min_w, w - pad)
        if abs(want - state["w"]) < 2:
            return
        state["w"] = want
        try:
            label.configure(wraplength=want)
        except tk.TclError:
            pass

    ref.bind("<Configure>", _fit, add="+")
    label.after_idle(_fit)
    return label


def _ease(t: float) -> float:
    """ease-out-cubic：起步快、收尾稳，比线性自然。"""
    t = 1.0 if t > 1 else t
    return 1 - (1 - t) ** 3


def tween(widget: tk.Misc, ms: int, step, done=None, key: str | None = None) -> None:
    """按 16ms 步进调用 step(eased, raw)，结束调 done()。窗口销毁后自动停。

    ``key`` 非空时，同一 widget 上的同名动画只保留最后一个：快速连点导航时
    会同时存在十几个 16ms 回调链，它们各自把「当前位置」当起点写回去，结果
    是位移来回打架、看起来像卡住不动，还平白多出一批主线程开销。
    """
    t0 = time.perf_counter()
    slot = f"_tw_{key}" if key else None
    if slot:
        old = getattr(widget, slot, None)
        if old:
            try:
                widget.after_cancel(old)
            except tk.TclError:
                pass
            setattr(widget, slot, None)

    def tick() -> None:
        if not widget.winfo_exists():
            return
        raw = min(1.0, (time.perf_counter() - t0) * 1000.0 / max(1, ms))
        try:
            step(_ease(raw), raw)
        except tk.TclError:
            return
        if raw < 1.0:
            jid = widget.after(16, tick)
            if slot:
                setattr(widget, slot, jid)
        elif done is not None:
            try:
                done()
            except tk.TclError:
                pass

    tick()



# 兼容旧调用名：界面里几十处 animate(self, ms, step) 不用逐个改
animate = tween

_CORNER_STEPS = 7        # 每个圆角 7 段折线：14px 圆角下弦高 < 0.2px，看不出棱角


def rrect_points(x1: float, y1: float, x2: float, y2: float,
                 r: float) -> list[float]:
    """圆角矩形的顶点（扁平坐标），四个角各按真圆弧取点。

    为什么不再用 ``smooth=True``：Tk 的样条取的是控制点中点，再接回闭合边时
    起点那一角会被拉成一条**斜线**——输入框左上角出现一道灰色斜面，像被切了一刀。
    自己按 cos/sin 采样圆弧，再用普通多边形连起来，形状就是确定的。
    """
    import math

    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    if r <= 0.01:
        return [x1, y1, x2, y1, x2, y2, x1, y2]

    cx2, cy2 = x2 - r, y2 - r
    cx1, cy1 = x1 + r, y1 + r
    # 顺时针：右上 → 右下 → 左下 → 左上（Tk 的 y 轴向下，角度按屏幕坐标算）
    corners = ((cx2, cy1, -90.0), (cx2, cy2, 0.0),
               (cx1, cy2, 90.0), (cx1, cy1, 180.0))
    pts: list[float] = []
    for cx, cy, a0 in corners:
        for i in range(_CORNER_STEPS + 1):
            a = math.radians(a0 + 90.0 * i / _CORNER_STEPS)
            pts.append(cx + r * math.cos(a))
            pts.append(cy + r * math.sin(a))
    return pts


def rrect(cv: tk.Canvas, x1: float, y1: float, x2: float, y2: float,
          r: float, **kw):
    """圆角矩形（真圆弧，无样条）。"""
    return cv.create_polygon(rrect_points(x1, y1, x2, y2, r), **kw)



_FONT_CACHE: dict[tuple, tkfont.Font] = {}


def font(font_spec: tuple) -> tkfont.Font:
    """按字体规格取一个**复用**的 tkfont.Font（不要每次 new）。

    为什么必须缓存：每 ``tkfont.Font(font=...)`` 一次就在 Tcl 里注册一个具名
    字体（占 GDI 字体句柄），只有对象析构才释放。布局/悬停的热路径每秒调用
    几十次（``_wrap_url``、Chart 悬停读数、Pill.set、measure），不缓存就会在
    短时间内堆出成百上千个 Tk 字体，把进程的 GDI 对象推向 10000 上限 ——
    Tk 绘制时拿到失效句柄就是 0xC0000005（TkWinGetDrawableDC），也是「开久
    了越来越卡」的来源。按规格缓存后全程只有个位数个字体。

    换 Tk 解释器（测试里顺序建多个 root）后旧字体会失效：先 metrics() 探活，
    TclError 就丢掉重建，调用方无感。
    """
    key = tuple(font_spec)
    f = _FONT_CACHE.get(key)
    if f is not None:
        try:
            f.metrics("linespace")
            return f
        except tk.TclError:
            _FONT_CACHE.pop(key, None)
    f = tkfont.Font(font=key)
    _FONT_CACHE[key] = f
    return f


def measure(font_spec: tuple, text: str) -> int:
    try:
        return font(font_spec).measure(text)
    except tk.TclError:
        _FONT_CACHE.pop(tuple(font_spec), None)
        return font(font_spec).measure(text)


# ============================ 卡片 ============================


class Card(tk.Frame):
    """白底圆角卡片。

    结构：本 Frame（负责排版、随内容自适应高度）→ 背景 Canvas（place 铺满，
    只画圆角与投影、不参与几何请求）→ body Frame（pack 在其上，留 pad 内边距）。
    子控件一律放进 ``.body``，不要直接放进来。

    v1.0.3 修订：以前是 Canvas + create_window(body)，再由 _relayout 读
    body.winfo_reqheight() 把 Canvas 高度写回。body 嵌在 Canvas 窗口项里不参与
    Frame 的几何传播，首次显示每张卡要经过「改窗口宽 → body 重排 → 量高 →
    改 Canvas 高 → 再触发 Configure」多轮收敛（一页 6 张卡 20+ 次整页重排，
    首次切页 200–400ms，且回来缩放时还会重演）。现在背景用 place 铺满、body
    直接 pack 进 Frame，Frame 的请求高度由 Tk 一次算准，不再需要 _relayout。
    """

    def __init__(self, parent: tk.Misc, title: str = "", sub: str = "",
                 pad: int = 20, radius: int = 14, wrap: int = 0,
                 bg: str = T.CARD, line: str = T.LINE,
                 stretch: bool = False, flat: bool = False, **kw) -> None:
        pad, radius = sp(pad), sp(radius)
        outer = parent_bg(parent)
        super().__init__(parent, bg=outer, **kw)
        self._outer = outer
        self._radius = radius
        self._pad = pad
        self._bg = bg
        self._line = line
        self._stretch = stretch
        self._flat = flat
        self._h = 0
        self._bw = -1              # 上一次参与副标题折行计算的卡片宽度
        self._paint_wh: tuple[int, int] | None = None

        self.cv = tk.Canvas(self, bg=outer, highlightthickness=0, bd=0)
        self.cv.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self.body = tk.Frame(self, bg=bg)
        self.body.pack(fill="both" if stretch else "x", expand=bool(stretch),
                       padx=pad, pady=pad)

        self.title_lbl = None
        self.sub_lbl = None
        if title:
            self.title_lbl = tk.Label(self.body, text=title, bg=bg, fg=T.TEXT,
                                      font=ui(11, "bold"), anchor="w")
            self.title_lbl.pack(fill="x")
        if sub:
            self.sub_lbl = tk.Label(self.body, text=sub, bg=bg, fg=T.TEXT_2,
                                    font=ui(9), anchor="w", justify="left",
                                    wraplength=sp(wrap or 720))
            self.sub_lbl.pack(fill="x", pady=(5, 0))
        if title or sub:
            tk.Frame(self.body, bg=bg, height=sp(14)).pack(fill="x")

        self.cv.bind("<Configure>", self._on_bg)
        self.bind("<Configure>", self._on_cfg)

    def _on_cfg(self, e) -> None:
        # 只有宽度变化才重算副标题折行；只变高度（内容增减）不动 wraplength
        w = int(e.width)
        if w != self._bw:
            self._bw = w
            if self.sub_lbl is not None and w > 2 * self._pad + 40:
                want = max(sp(200), w - 2 * self._pad - sp(8))
                try:
                    cur = int(float(str(self.sub_lbl.cget("wraplength")) or 0))
                    if abs(cur - want) >= 1:
                        self.sub_lbl.configure(wraplength=want)
                except (tk.TclError, ValueError):
                    pass
        self._h = int(e.height)

    def _on_bg(self, e) -> None:
        self._paint(int(e.width), int(e.height))

    def _paint(self, w: int, h: int) -> None:
        # 背景圆角只在尺寸真的变了才重画
        if w <= 2 or h <= 2 or self._paint_wh == (w, h):
            return
        self._paint_wh = (w, h)
        cv = self.cv
        try:
            cv.delete("bgshape")
        except tk.TclError:
            return
        d_sh, d_sx = 2.4 * S, 1.0 * S    # 投影的偏移与"卡片比投影往上提"的量
        if not self._flat:
            rrect(cv, d_sx, d_sh * 1.6, w - d_sh * 0.8, h - 0.5, self._radius,
                  fill="#ebebee", outline="", tags="bgshape")
        rrect(cv, 0.5, 0.5, w - d_sh * 1.3, h - d_sh * 1.2, self._radius,
              fill=self._bg, outline=self._line, width=1, tags="bgshape")
        cv.tag_lower("bgshape")

    def need_height(self) -> int:
        """内容此刻需要的高度（含上下留白）。"""
        return int(self.body.winfo_reqheight()) + 2 * int(self._pad)


# ============================ 按钮 ============================


class Button(tk.Canvas):
    """圆角按钮。

    kind: primary（实心蓝，一屏最多一个）/ secondary（浅灰）/ ghost（纯文字）
          / danger（红字浅底）
    """

    _PALETTE = {
        "primary": dict(bg=T.ACCENT, fg="#ffffff", hover=T.ACCENT_HOVER,
                        down=T.ACCENT_DOWN, border=""),
        "secondary": dict(bg=T.FILL, fg=T.TEXT, hover="#ebebef", down="#e2e2e8",
                          border=T.LINE),
        "ghost": dict(bg="", fg=T.ACCENT, hover=T.ACCENT_SOFT, down="#dbe8fb",
                      border=""),
        "danger": dict(bg=T.RED_SOFT, fg=T.RED, hover="#ffe1df", down="#ffd5d2",
                       border=""),
    }

    def __init__(self, parent: tk.Misc, text: str, command=None,
                 kind: str = "secondary", height: int = 34, padx: int = 18,
                 width: int | None = None, font_spec: tuple | None = None,
                 bg: str | None = None) -> None:
        height, padx = sp(height), sp(padx)
        width = sp(width) if width is not None else None
        self._outer = bg or parent_bg(parent)
        self._pal = dict(self._PALETTE.get(kind, self._PALETTE["secondary"]))
        self._font = font_spec or ui(10, "bold" if kind == "primary" else "normal")
        self._command = command
        self._enabled = True
        self._state_bg = self._pal["bg"] or self._outer
        self._hovering = False
        self._pressed = False

        w = width if width is not None else measure(self._font, text) + padx * 2
        super().__init__(parent, width=w, height=height, bg=self._outer,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._pw = w
        self._h = height

        self._shape = rrect(self, 1, 1, w - 1, height - 1, sp(9),
                            fill=self._state_bg, outline=self._pal["border"] or self._state_bg,
                            width=1)
        self._label = self.create_text(w / 2, height / 2 + 1, text=text,
                                       fill=self._pal["fg"], font=self._font)

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_down)
        self.bind("<ButtonRelease-1>", self._on_up)

    # ---- 绘制 ----

    def _fill_shape(self, color: str) -> None:
        self.itemconfigure(self._shape, fill=color,
                           outline=self._pal["border"] or color)

    def _tween_to(self, target: str, ms: int = 120) -> None:
        start = str(self.itemcget(self._shape, "fill")) or self._outer
        if start == target:
            return
        animate(self, ms, lambda e, _r: self._fill_shape(_mix(start, target, e)))

    # ---- 事件 ----

    def _on_enter(self, _e=None) -> None:
        if not self._enabled:
            return
        self._hovering = True
        self._tween_to(self._pal["hover"] or self._outer)

    def _on_leave(self, _e=None) -> None:
        self._hovering = False
        if not self._enabled:
            return
        self._tween_to(self._pal["bg"] or self._outer)

    def _on_down(self, _e=None) -> None:
        if not self._enabled:
            return
        self._pressed = True
        self._tween_to(self._pal["down"], 80)

    def _on_up(self, _e=None) -> None:
        if not self._enabled or not self._pressed:
            return
        self._pressed = False
        self._tween_to(self._pal["hover"] if self._hovering else
                       (self._pal["bg"] or self._outer), 110)
        inside = 0 <= self.winfo_pointerx() - self.winfo_rootx() <= self._pw
        if inside and self._command is not None:
            self._command()

    # ---- 状态 ----

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        if on:
            self._fill_shape(self._pal["hover"] if self._hovering
                             else (self._pal["bg"] or self._outer))
            self.itemconfigure(self._label, fill=self._pal["fg"])
            self.configure(cursor="hand2")
        else:
            self._fill_shape("#f2f2f5")
            self.itemconfigure(self._label, fill="#b9b9bf")
            self.configure(cursor="")

    def set_text(self, text: str) -> None:
        self.itemconfigure(self._label, text=text)


# ============================ 开关 ============================


class Switch(tk.Canvas):
    """iOS 式开关：44×24，滑块 180ms 滑动，轨道同步渐变色。"""

    W = 44
    H = 24

    def __init__(self, parent: tk.Misc, value: bool = False, command=None,
                 bg: str | None = None) -> None:
        self.W, self.H = sp(self.W), sp(self.H)
        outer = bg or parent_bg(parent)
        super().__init__(parent, width=self.W, height=self.H, bg=outer,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._outer = outer
        self._value = bool(value)
        self._pos = 1.0 if value else 0.0
        self._command = command

        self._track = rrect(self, 1, 1, self.W - 1, self.H - 1, (self.H - 2) / 2,
                            fill=T.GREEN if value else "#dcdce2", outline="")
        self._knob = self.create_oval(0, 0, 0, 0, fill="#ffffff", outline="")

        self._draw_knob(self._pos)
        self.bind("<Button-1>", self._toggle)

    def _draw_knob(self, p: float) -> None:
        pad = sp(3)
        d = self.H - pad * 2
        x = pad + p * (self.W - 2 * pad - d)
        self.coords(self._knob, x, pad, x + d, pad + d)

    def _toggle(self, _e=None) -> None:
        self.set(not self._value, animate=True)
        if self._command is not None:
            self._command()

    def set(self, value: bool, animate: bool = True) -> None:
        target = 1.0 if value else 0.0
        self._value = bool(value)
        c0 = T.GREEN if target else "#dcdce2"
        c1 = "#dcdce2" if target else T.GREEN
        start = self._pos

        def step(e: float, _r: float) -> None:
            self._pos = start + (target - start) * e
            self._draw_knob(self._pos)
            self.itemconfigure(self._track, fill=_mix(c1, c0, e))

        if animate:
            tween(self, 180, step)
        else:
            self._pos = target
            self._draw_knob(target)
            self.itemconfigure(self._track, fill=c0)

    def get(self) -> bool:
        return self._value


# ============================ 输入框 ============================


class Field(tk.Canvas):
    """圆角输入框。Entry 嵌在 Canvas 里，边框由 Canvas 画，聚焦时变蓝。"""

    def __init__(self, parent: tk.Misc, textvariable: tk.StringVar | None = None,
                 show: str = "", height: int = 34, width: int = 200,
                 font_spec: tuple | None = None, bg: str | None = None,
                 placeholder: str = "") -> None:
        height, width = sp(height), sp(width)
        outer = bg or parent_bg(parent)
        super().__init__(parent, height=height, width=width, bg=outer,
                         highlightthickness=0, bd=0)
        self._outer = outer
        self._h = height
        self._focus = False
        self.var = textvariable or tk.StringVar()

        self.entry = tk.Entry(self, textvariable=self.var, bd=0, relief="flat",
                              bg=FIELD_BG, fg=T.TEXT, insertbackground=T.ACCENT,
                              font=font_spec or ui(10), show=show,
                              highlightthickness=0)
        self._pad = sp(13)
        self._win = self.create_window(self._pad, height / 2, window=self.entry,
                                       anchor="w",
                                       width=max(sp(30), width - sp(26)),
                                       height=height - sp(10))
        self._border = rrect(self, 0.5, 0.5, width - 0.5, height - 0.5, sp(9),
                             fill=FIELD_BG, outline=FIELD_LINE, width=1)
        self.tag_lower(self._border)

        self.bind("<Configure>", self._resize)
        self.entry.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self.entry.bind("<FocusOut>", lambda _e: self._set_focus(False))

    def _resize(self, _e=None) -> None:
        w = self.winfo_width()
        if w <= 4:
            return
        self.itemconfigure(self._win, width=max(sp(30), w - sp(26)))
        self.coords(self._win, self._pad, self._h / 2)
        # 这个多边形有 32 个点；coords 只给 4 个值会保留其余旧值，
        # 形状被拧成一条斜线 —— 输入框左上角那道"莫名的斜线"就是这么来的。
        self.coords(self._border,
                    *rrect_points(0.5, 0.5, w - 0.5, self._h - 0.5, sp(9)))

    def _set_focus(self, on: bool) -> None:
        self._focus = on
        # 聚焦：白底 + 2px 系统蓝描边（"正在这里打字"要看得出来）；
        # 静息：浅蓝灰底 + 1px 浅蓝边（一眼区分"可输入的框"与"卡片"）
        self.entry.configure(bg=FIELD_BG_FOCUS if on else FIELD_BG)
        self.itemconfigure(self._border,
                           outline=FIELD_LINE_FOCUS if on else FIELD_LINE,
                           fill=FIELD_BG_FOCUS if on else FIELD_BG,
                           width=2 if on else 1)

    def get(self) -> str:
        return self.var.get()

    def set(self, value: str) -> None:
        self.var.set(value)

    def set_show(self, ch: str) -> None:
        self.entry.configure(show=ch)


# ============================ 分段控件 ============================


class Segmented(tk.Canvas):
    """macOS 分段控件：白底槽 + 选中项方块滑动。"""

    def __init__(self, parent: tk.Misc, options: list[tuple[str, str]],
                 value: str = "", command=None, width: int = 420,
                 height: int = 34, bg: str | None = None,
                 weight: str = "normal") -> None:
        width, height = sp(width), sp(height)
        outer = bg or parent_bg(parent)
        super().__init__(parent, width=width, height=height, bg=outer,
                         highlightthickness=0, bd=0)

        self._opts = options
        self._value = value or (options[0][1] if options else "")
        self._command = command
        self._pw = width
        self._h = height
        self._font = ui(9, weight)
        self._seg = width / max(1, len(options))
        self._pos = self._index(self._value)

        p = self._pad = 3 * S
        self._track = rrect(self, 0.5, 0.5, width - 0.5, height - 0.5, sp(9),
                            fill="#f0f0f3", outline="#e8e8ed", width=1)
        self._thumb = rrect(self, p, p, p + self._seg - 2 * p, height - p, sp(7),
                            fill="#ffffff", outline="#dedee3", width=1)

        self._labels = []
        for i, (_key, disp) in enumerate(options):
            cx = self._seg * (i + 0.5)
            self._labels.append(
                self.create_text(cx, height / 2, text=disp, font=self._font,
                                 fill=T.TEXT if i == self._pos else T.TEXT_2))

        # 点空白槽也要能选，故按 x 反算索引，而不是给每个文字单独绑定
        self.bind("<Button-1>", self._on_click)
        self._place_thumb(self._pos, animate_=False)

    def _on_click(self, e) -> None:
        idx = int(e.x // max(1e-6, self._seg))
        if 0 <= idx < len(self._opts):
            # 必须传 key（_opts[idx][0]），不能传显示文本（[1]）。
            # _index() 是按 key 比对 _value 的：传"延迟"这类显示文本时
            # 找不到匹配，_index 回落 0，控件会立刻跳回第一项——
            # 表现就是实时流量的指标/时间窗怎么点都切不动。
            self.set(self._opts[idx][0])

    def _index(self, value: str) -> int:
        for i, (k, _d) in enumerate(self._opts):
            if k == value:
                return i
        return 0

    def _place_thumb(self, p: float, animate_: bool = True) -> None:
        def draw(pos: float) -> None:
            p = self._pad
            x1 = p + pos * self._seg
            # polygon 是 12 个顶点的圆角矩形，coords 必须一次给全，
            # 只给 4 个值会把形状压成一条线（滑块就"消失"了）。
            self.coords(self._thumb,
                        *rrect_points(x1, p, x1 + self._seg - 2 * p,
                                      self._h - p, sp(7)))

        if not animate_:
            draw(p)
            return
        # 起点从当前坐标反算（_xpos 是只读 property，不能再赋值回去）
        start = self._xpos
        animate(self, 200, lambda e, _r: draw(start + (p - start) * e))

    @property
    def _xpos(self) -> float:
        c = self.coords(self._thumb)
        return 0.0 if not c else (c[0] - self._pad) / max(1e-6, self._seg)

    def set(self, value: str, fire: bool = True) -> None:
        idx = self._index(value)
        if idx == self._index(self._value) and value == self._value:
            if not fire:
                return
        self._value = value
        for i, lbl in enumerate(self._labels):
            self.itemconfigure(lbl, fill=T.TEXT if i == idx else T.TEXT_2)
        self._place_thumb(idx)
        if fire and self._command is not None:
            self._command()

    def get(self) -> str:
        return self._value


# ============================ 状态胶囊 / 进度条 ============================


class Pill(tk.Canvas):
    """圆角状态标签：一个色点 + 一行小字，底色是状态色的淡化版。"""

    H = 26          # 设计稿高度：单行 9pt 字 + 上下 8px
    PADX = 34       # 左右内边距（含色点宽度）
    MINW = 60

    def __init__(self, parent: tk.Misc, text: str = "", color: str = T.TEXT_2,
                 soft: str = T.FILL, bg: str | None = None,
                 font_spec: tuple | None = None,
                 height: int | None = None) -> None:
        outer = bg or parent_bg(parent)
        self._font = font_spec if font_spec is not None else ui(9, "bold")
        # 可选高度：主卡状态胶囊用 8pt 小字配 24px 高度，避免小字被撑得空荡荡
        self.H = int(height) if height is not None else type(self).H
        w = self._width(text)
        super().__init__(parent, width=w, height=sp(self.H), bg=outer,
                         highlightthickness=0, bd=0)
        self._outer = outer
        self._soft = soft
        self._shape = rrect(self, 0.5, 0.5, w - 0.5, sp(self.H) - 0.5,
                            sp(self.H) / 2, fill=soft, outline="")
        self._dot = self.create_oval(*self._dot_box(), fill=color, outline="")
        self._text_x = sp(24) if self.H < type(self).H else sp(26)
        self._label = self.create_text(self._text_x, sp(self.H) / 2, text=text,
                                       anchor="w", fill=color,
                                       font=self._font)

    def _width(self, text: str) -> int:
        return max(sp(self.MINW), measure(self._font, text) + sp(self.PADX))

    def _dot_box(self) -> tuple:
        cy = sp(self.H) / 2
        r = sp(4)
        return (sp(11), cy - r, sp(11) + 2 * r, cy + r)

    def set(self, text: str, color: str, soft: str | None = None) -> None:
        soft = soft or self._soft
        w = self._width(text)
        self.configure(width=w)
        self.coords(self._shape,
                    *rrect_points(0.5, 0.5, w - 0.5, sp(self.H) - 0.5,
                                  sp(self.H) / 2))
        self.coords(self._dot, *self._dot_box())
        self.itemconfigure(self._label, text=text, fill=color)
        self.itemconfigure(self._dot, fill=color)
        self.itemconfigure(self._shape, fill=soft)
        self._soft = soft


class Bar(tk.Canvas):
    """细进度条：不确定进度时用流动条，确定进度时用实际比例。"""

    def __init__(self, parent: tk.Misc, height: int = 4, bg: str | None = None,
                 color: str = T.ACCENT) -> None:
        height = sp(height)
        outer = bg or parent_bg(parent)
        super().__init__(parent, height=height, bg=outer, highlightthickness=0, bd=0)
        self._outer = outer
        self._color = color
        self._value = 0.0
        self._flow: str | None = None
        self.bind("<Configure>", lambda _e: self._paint())

    def _paint(self) -> None:
        self.delete("all")
        w = max(1, self.winfo_width())
        h = max(2, self.winfo_height())
        rrect(self, 0, 0, w, h, h / 2, fill="#ececf0", outline="")
        if self._value > 0:
            rrect(self, 0, 0, max(h, w * self._value), h, h / 2,
                  fill=self._color, outline="")

    def set(self, value: float) -> None:
        self._value = max(0.0, min(1.0, value))
        self._paint()

    def start_flow(self) -> None:
        self.stop_flow()
        pos = 0.0

        def tick() -> None:
            if not self.winfo_exists():
                return
            pos += 0.035
            if pos > 1.4:
                pos = -0.4
            self.delete("flow")
            w = max(1, self.winfo_width())
            h = max(2, self.winfo_height())
            seg = w * 0.28
            x = pos * (w + seg) - seg
            rrect(self, max(0, x), 0, min(w, x + seg), h, h / 2,
                  fill=self._color, outline="", tags="flow")
            self._flow = self.after(33, tick)

        tick()

    def stop_flow(self) -> None:
        if self._flow:
            try:
                self.after_cancel(self._flow)
            except tk.TclError:
                pass
            self._flow = None


# ============================ 总览仪表盘组件 ============================


class StatTile(tk.Canvas):
    """仪表盘指标块：色点 + 标签 / 大数值 / 次级说明 / 迷你趋势线。

    只读展示、不响应点击：一个块只讲一个数，数值用墨黑粗体，
    颜色只出现在标签前的小圆点与右侧的细趋势线上 —— 整页仍只有一个
    强调色在担主要动作，不让仪表盘变成彩色糖果。
    """

    HEIGHT = 46          # 设计稿高度（150% 下 69px）：四块指标不必像状态卡那样高

    def __init__(self, parent: tk.Misc, label: str, color: str,
                 bg: str | None = None, height: int = HEIGHT) -> None:
        self._h = sp(height)
        outer = bg or parent_bg(parent)
        super().__init__(parent, height=self._h, bg=outer,
                         highlightthickness=0, bd=0)
        self._outer = outer
        self._tile_bg = "#f7f8fa"
        self._tile_line = "#eef0f4"
        self._label = label
        self._color = color
        self._value = "—"
        self._sub = ""
        self._vals: list[float | None] = []
        self._last_w = 0
        self.bind("<Configure>", self._on_cfg)

    def _on_cfg(self, event) -> None:
        w = int(getattr(event, "width", 0) or 0)
        if w <= 4:
            try:
                w = int(self.winfo_width())
            except tk.TclError:
                return
        if w <= 4 or abs(w - self._last_w) < 2:
            return
        self._last_w = w
        self._paint()

    def set(self, value: str, sub: str = "",
            vals: list[float | None] | None = None) -> None:
        vals = list(vals or [])
        if (value, sub) == (self._value, self._sub) and vals == self._vals:
            return
        self._value, self._sub, self._vals = value, sub, vals
        self._paint()

    # ---- 绘制 ----
    def _paint(self) -> None:
        try:
            w = int(self.winfo_width())
        except tk.TclError:
            return
        if w <= 4:
            w = self._last_w
        if w <= 4:
            return
        h = self._h
        try:
            self.delete("all")
        except tk.TclError:
            return
        rrect(self, 0.5, 0.5, w - 0.5, h - 0.5, sp(9),
              fill=self._tile_bg, outline=self._tile_line, width=1)
        pad = sp(8)
        try:
            f_lbl = font(ui(8))
            f_big = font(ui(12, "bold"))
            f_sub = font(ui(8))
        except tk.TclError:
            return

        # 标签行：色点 + 8pt 次级灰
        cy = sp(10)
        r = sp(2.4)
        self.create_oval(pad, cy - r, pad + 2 * r, cy + r,
                         fill=self._color, outline="")
        self.create_text(pad + 2 * r + sp(5), cy, text=self._label,
                         anchor="w", fill=T.TEXT_2, font=f_lbl)

        # 右侧迷你趋势（无数据时画一条虚线基线）
        sw = max(sp(44), int(w * 0.30))
        sh = sp(14)
        sx = w - pad - sw
        sy = h - pad - sh + sp(2)
        if self._vals and any(v is not None for v in self._vals):
            self._spark(sx, sy, sw, sh)
        else:
            self.create_line(sx, sy + sh - sp(2), sx + sw, sy + sh - sp(2),
                             fill="#dfe1e6", width=max(1, sp(1)), dash=(3, 4))

        # 数值与次级说明
        self.create_text(pad, sp(25), text=self._value, anchor="w",
                         fill=T.TEXT, font=f_big)
        if self._sub:
            self.create_text(pad, h - sp(7), text=self._sub, anchor="w",
                             fill=T.TEXT_3, font=f_sub)

    def _spark(self, x: float, y: float, w: float, h: float) -> None:
        vals = self._vals[-80:]
        n = len(vals)
        if n < 2:
            return
        peak = 0.0
        for v in vals:
            if v is not None and v > peak:
                peak = v
        if peak <= 0:
            peak = 1.0
        base = y + h - sp(1)

        def pt(i: int, v: float) -> tuple[float, float]:
            px = x + (w * i / max(1, n - 1))
            ratio = max(0.0, min(1.0, v / peak))
            return (px, base - h * (0.10 + 0.86 * ratio))

        # 按 None 切段：没有样本的地方断开，不画成"掉到 0"
        runs: list[list[tuple[float, float]]] = []
        cur: list[tuple[float, float]] = []
        for i, v in enumerate(vals):
            if v is None:
                if len(cur) >= 2:
                    runs.append(cur)
                cur = []
                continue
            cur.append(pt(i, float(v)))
        if len(cur) >= 2:
            runs.append(cur)

        fill_c = _mix(self._color, self._tile_bg, 0.86)
        lw = max(1.5, sp(1.4))
        for run in runs:
            smooth = _catmull(run, steps=4)
            area = list(smooth)
            area += [run[-1][0], base, run[0][0], base]
            self.create_polygon(area, fill=fill_c, outline="")
            self.create_line(smooth, fill=self._color, width=lw,
                             capstyle="round", joinstyle="round")


class CatSprite(tk.Canvas):
    """总览状态猫 —— 极简单色线描小动画，取代静态圆点。

    三种姿态各说清一种状态，不用读字也认得出：
      * walk  （运行中） 侧身迈步的小猫，绿：四腿交替、尾巴上翘轻摆；
      * sit   （未运行） 正面端坐望着你的猫，橙：偶尔眨眼、尾巴慢摇；
      * sleep （未安装 / 故障）蜷成一团的睡猫，红：呼吸起伏 + 飘小 z。

    只在画布上重画 10 来个矢量图元（每拍 ~0.2ms），隐藏页面时不重画。
    """

    W, H = 38, 28
    _CARD = "#ffffff"

    def __init__(self, parent: tk.Misc, bg: str | None = None,
                 active=None, **kw) -> None:
        self._pxh = max(sp(self.H), self.H)
        self._k = self._pxh / float(self.H)
        self._pxw = int(round(self.W * self._k))
        outer = bg or parent_bg(parent)
        super().__init__(parent, width=self._pxw, height=self._pxh, bg=outer,
                         highlightthickness=0, bd=0, **kw)
        self._bg = outer
        self._mode = "sit"
        self._color = T.TONE_IDLE
        self._t0 = time.monotonic()
        self._job = None
        self._active = active
        self._paint()
        self._ensure()

    def set(self, mode: str, color: str) -> None:
        if (mode, color) == (self._mode, self._color):
            return
        self._mode, self._color = mode, color
        self._t0 = time.monotonic()
        self._paint()
        self._ensure()

    # ---- 调度 ----

    def _delay(self) -> int:
        return {"walk": 64, "sit": 96, "sleep": 110}.get(self._mode, 140)

    def _ensure(self) -> None:
        if self._job is None:
            try:
                self._job = self.after(self._delay(), self._tick)
            except tk.TclError:
                self._job = None

    def _tick(self) -> None:
        self._job = None
        try:
            if not self.winfo_exists():
                return
            active = True if self._active is None else bool(self._active())
            if active and self.winfo_ismapped():
                self._paint()
                delay = self._delay()
            else:
                delay = 280
            self._job = self.after(delay, self._tick)
        except tk.TclError:
            self._job = None

    def stop(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None

    # ---- 绘制辅助 ----

    def _p(self, pts) -> list[float]:
        k = self._k
        out: list[float] = []
        for x, y in pts:
            out.extend((x * k, y * k))
        return out

    def _line(self, pts, color: str, width: float, smooth: bool = False):
        return self.create_line(self._p(pts), fill=color, width=width,
                                capstyle="round", joinstyle="round",
                                smooth=smooth)

    def _poly(self, pts, fill: str, outline: str, width: float,
              smooth: bool = False):
        return self.create_polygon(self._p(pts), fill=fill, outline=outline,
                                   width=width, joinstyle="round",
                                   smooth=smooth)

    def _circle(self, cx: float, cy: float, r: float, fill: str = "",
                outline: str = "", width: float = 1.0):
        k = self._k
        return self.create_oval((cx - r) * k, (cy - r) * k,
                                (cx + r) * k, (cy + r) * k,
                                fill=fill, outline=outline, width=width)

    def _paint(self) -> None:
        try:
            self.delete("all")
        except tk.TclError:
            return
        t = time.monotonic() - self._t0
        lw = max(1.3, 1.72 * self._k)
        dw = max(1.0, 1.34 * self._k)
        if self._mode == "walk":
            self._draw_walk(t, lw, dw)
        elif self._mode == "sleep":
            self._draw_sleep(t, lw, dw)
        else:
            self._draw_sit(t, lw, dw)

    # ---- 端坐（未运行）----

    def _draw_sit(self, t: float, lw: float, dw: float) -> None:
        c, bg = self._color, self._bg
        sway = 0.9 * math.sin(t * 2.1)
        # 尾巴绕到右侧轻轻摆
        self._line([(23.8, 23.0), (27.4, 24.5), (30.2, 23.2),
                    (31.4 + sway * 0.5, 20.3), (30.2 + sway, 16.8)],
                   c, lw, smooth=True)
        # 耳朵（先画，头部盖住根部）
        self._poly([(14.6, 6.9), (13.9, 2.0), (18.4, 4.5)], bg, c, lw)
        self._poly([(23.4, 6.9), (24.1, 2.0), (19.6, 4.5)], bg, c, lw)
        # 身体（梨形）
        self._poly([(19.0, 12.6), (22.7, 13.9), (24.4, 18.8), (24.7, 23.3),
                    (23.3, 25.1), (14.7, 25.1), (13.3, 23.3), (13.6, 18.8),
                    (15.3, 13.9)], bg, c, lw, smooth=True)
        # 前腿两条细线
        self._line([(17.2, 21.0), (17.2, 24.6)], c, dw)
        self._line([(20.8, 21.0), (20.8, 24.6)], c, dw)
        # 头
        self._circle(19.0, 9.2, 5.0, fill=bg, outline=c, width=lw)
        # 眼睛：每 3.4 秒眨一下
        blink = (t % 3.4) > 3.15
        if blink:
            self._line([(16.2, 9.3), (18.0, 9.3)], c, dw)
            self._line([(20.0, 9.3), (21.8, 9.3)], c, dw)
        else:
            self._circle(17.1, 9.3, 0.82, fill=c)
            self._circle(20.9, 9.3, 0.82, fill=c)
        # 鼻尖
        self._circle(19.0, 10.85, 0.42, fill=c)

    # ---- 行走（运行中）----

    def _draw_walk(self, t: float, lw: float, dw: float) -> None:
        c, bg = self._color, self._bg
        soft = _mix(c, bg, 0.55)
        p = t * 2 * math.pi * 1.55
        bob = 0.42 * math.sin(2 * p)
        # 尾巴：从左后臀翘起，随步子轻摆
        sw = 0.9 * math.sin(p + 0.7)
        self._line([(10.2, 13.8 + bob), (6.8, 13.0 + bob),
                    (4.8 + sw * 0.3, 10.3 + bob), (4.9, 7.2 + bob),
                    (6.4 + sw, 4.8 + bob)], c, lw, smooth=True)

        def leg(hip_x: float, ph: float, far: bool) -> None:
            dx = 2.25 * math.sin(ph)
            lift = 1.25 * max(0.0, math.cos(ph)) ** 2
            fx, fy = hip_x + dx, 24.9 - (lift * (0.75 if far else 1.0))
            self._line([(hip_x, 17.2 + bob),
                        (hip_x + dx * 0.45, (17.2 + 24.9) / 2 + bob * 0.4 - lift * 0.3),
                        (fx, fy)], soft if far else c, dw)

        # 对角步态：近后 + 远前同相；远后 + 近前反相
        leg(13.1, p + math.pi, True)    # 远后
        leg(23.0, p, True)              # 远前
        leg(11.9, p, False)             # 近后
        leg(21.8, p + math.pi, False)   # 近前
        # 身体
        self.create_oval(self._p([(8.6, 9.9 + bob)])[0],
                         self._p([(8.6, 9.9 + bob)])[1],
                         self._p([(25.4, 19.4 + bob)])[0],
                         self._p([(25.4, 19.4 + bob)])[1],
                         fill=bg, outline=c, width=lw)
        # 耳朵
        self._poly([(23.3, 9.0 + bob), (23.9, 4.4 + bob), (26.8, 7.8 + bob)],
                   bg, c, lw)
        self._poly([(27.2, 7.8 + bob), (29.7, 4.8 + bob), (30.4, 9.6 + bob)],
                   bg, c, lw)
        # 头
        self._circle(26.4, 11.5 + bob, 4.1, fill=bg, outline=c, width=lw)
        # 眼
        self._circle(28.5, 11.0 + bob, 0.78, fill=c)

    # ---- 蜷睡（未安装 / 故障）----

    def _draw_sleep(self, t: float, lw: float, dw: float) -> None:
        c, bg = self._color, self._bg
        soft = _mix(c, bg, 0.45)
        br = 0.35 * math.sin(t * 1.9)
        # 身体：蜷成一团的椭圆（呼吸时上缘微微起伏）
        self.create_oval(*self._p([(7.6, 12.6 - br), (30.0, 25.0)]),
                         fill=bg, outline=c, width=lw)
        # 尾巴从右侧绕到身前
        self._line([(28.8, 21.2), (31.0, 24.2), (27.2, 26.0),
                    (20.0, 26.2), (15.2, 25.1)], c, lw, smooth=True)
        # 耳朵 + 头（枕在左前爪上）
        hy = -br * 0.5
        self._poly([(8.3, 16.8 + hy), (6.2, 12.6 + hy), (11.0, 14.8 + hy)],
                   bg, c, lw)
        self._poly([(13.4, 15.0 + hy), (16.4, 12.6 + hy), (15.4, 17.4 + hy)],
                   bg, c, lw)
        self._circle(11.4, 19.2 + hy, 4.3, fill=bg, outline=c, width=lw)
        # 闭眼：两道向下弯的小弧
        self._line([(8.9, 19.0 + hy), (9.8, 19.75 + hy), (10.7, 19.0 + hy)],
                   c, dw, smooth=True)
        self._line([(12.1, 19.1 + hy), (13.0, 19.85 + hy), (13.9, 19.1 + hy)],
                   c, dw, smooth=True)
        # 飘起的小 z（画成折线，不依赖字体）
        for i, (zx, zy, sz) in enumerate(((28.6, 8.4, 2.7), (33.0, 5.2, 2.1))):
            rise = ((t * 0.42 + i * 0.5) % 1.0) * 2.2
            y = zy - rise
            col = c if i == 0 else soft
            self._line([(zx, y), (zx + sz, y)], col, dw)
            self._line([(zx + sz, y), (zx, y + sz)], col, dw)
            self._line([(zx, y + sz), (zx + sz, y + sz)], col, dw)


def draw_glyph(cv: tk.Canvas, name: str, color: str, k: float = 1.0,
               ox: float = 0.0, oy: float = 0.0, lw: float | None = None) -> None:
    """在任意 Canvas 上画一枚 16px 网格线性图标（坐标 = 网格值 * k + 偏移）。

    独立成函数后，Canvas 组件（访问控制快捷入口等）可以把图标直接画进自己的
    画布，不必嵌套子控件 —— 悬停变色 / 整块点击 / 背景重绘只需重画一张画布。
    新增图形：
      lock    挂锁（严格出口：锁定出口、禁止回退）
      sliders 三路滑块（全局环境变量：全局开关）
      app     带播放三角的圆角窗口（本机应用）
    """
    k = max(0.02, float(k))

    def X(v: float) -> float:
        return ox + v * k

    def Y(v: float) -> float:
        return oy + v * k

    def line(pts, w: float, smooth: bool = False):
        flat: list[float] = []
        for x, y in pts:
            flat.extend((X(x), Y(y)))
        return cv.create_line(flat, fill=color, width=w, capstyle="round",
                              joinstyle="round", smooth=smooth)

    def oval(x1: float, y1: float, x2: float, y2: float, w: float = 0.0,
             fill: str = ""):
        return cv.create_oval(X(x1), Y(y1), X(x2), Y(y2), outline=color,
                              width=w, fill=fill)

    lw = float(lw) if lw is not None else max(1.2, 1.55 * k)
    dw = max(1.0, 1.35 * k)
    n = name
    if n == "shield":
        line([(8.0, 2.0), (13.2, 3.9), (13.2, 8.0), (11.5, 11.0),
              (8.0, 14.0), (4.5, 11.0), (2.8, 8.0), (2.8, 3.9),
              (8.0, 2.0)], lw)
        line([(5.6, 8.1), (7.3, 9.8), (10.6, 6.0)], lw)
    elif n == "list":
        for y in (4.2, 8.0, 11.8):
            r = 0.95 * k
            cv.create_oval(X(2.6) - r, Y(y) - r, X(2.6) + r, Y(y) + r,
                           fill=color, outline="")
            line([(6.0, y), (13.6, y)], lw)
    elif n == "globe" or n == "web":
        oval(2.4, 2.4, 13.6, 13.6, lw)
        oval(5.3, 2.4, 10.7, 13.6, dw)
        line([(2.4, 8.0), (13.6, 8.0)], dw)
    elif n == "plus":
        line([(8.0, 3.2), (8.0, 12.8)], lw)
        line([(3.2, 8.0), (12.8, 8.0)], lw)
    elif n == "chev":
        line([(6.0, 3.6), (10.6, 8.0), (6.0, 12.4)], lw)
    elif n == "exit":
        # 出口：门框 + 向外箭头（比盾牌更直白地表达「流量从哪出去」）
        line([(6.8, 2.6), (3.0, 2.6), (3.0, 13.4), (6.8, 13.4)], lw)
        line([(6.4, 8.0), (13.2, 8.0)], lw)
        line([(10.4, 5.1), (13.4, 8.0), (10.4, 10.9)], lw)
    elif n == "lock":
        # 锁梁 + 锁体 + 锁孔
        line([(5.1, 7.3), (5.1, 5.2), (6.1, 3.5), (8.0, 2.8),
              (9.9, 3.5), (10.9, 5.2), (10.9, 7.3)], lw, smooth=True)
        rrect(cv, X(3.0), Y(7.1), X(13.0), Y(13.9), 2.4 * k,
              fill="", outline=color, width=lw)
        line([(8.0, 9.4), (8.0, 11.6)], dw + 0.2)
    elif n == "sliders":
        # 三路滑块：轨道在滑钮处断开，滑钮是空心圆
        for y, kx in ((4.2, 10.4), (8.0, 5.6), (11.8, 8.6)):
            line([(2.4, y), (kx - 2.4, y)], dw)
            line([(kx + 2.4, y), (13.6, y)], dw)
            oval(kx - 1.8, y - 1.8, kx + 1.8, y + 1.8, dw)
    elif n == "app":
        rrect(cv, X(2.4), Y(3.0), X(13.6), Y(13.2), 2.8 * k,
              fill="", outline=color, width=lw)
        pts = [X(6.9), Y(5.9), X(10.6), Y(8.1), X(6.9), Y(10.3)]
        cv.create_polygon(pts, fill=color, outline=color)
    else:
        cv.create_oval(X(6.0), Y(6.0), X(10.0), Y(10.0),
                       fill=color, outline="")


class Glyph(tk.Canvas):
    """16px 网格的线性小图标（盾牌 / 清单 / 地球 / 挂锁 / 滑块 / 加号 / 右箭头）。

    访问控制三项各用不同图形区分身份，颜色只表达开 / 关 / 异常；
    不靠「三个一样的圆点」。图形本身由 draw_glyph 画，Canvas 组件可直接复用。
    """

    def __init__(self, parent: tk.Misc, name: str, size: int = 16,
                 color: str = T.TEXT_2, bg: str | None = None) -> None:
        self._px = max(sp(size), size)
        self._k = self._px / 16.0
        outer = bg or parent_bg(parent)
        super().__init__(parent, width=self._px, height=self._px, bg=outer,
                         highlightthickness=0, bd=0)
        self._name = name
        self._color = color
        self._bg = outer
        self._paint()

    def set(self, color: str) -> None:
        if color == self._color:
            return
        self._color = color
        self._paint()

    def set_name(self, name: str, color: str | None = None) -> None:
        self._name = name
        if color is not None:
            self._color = color
        self._paint()

    def set_bg(self, bg: str) -> None:
        """跟随所在入口的悬停底色（图标只用前景线，不改图形）。"""
        if bg == self._bg:
            return
        self._bg = bg
        try:
            self.configure(bg=bg)
        except tk.TclError:
            pass

    def _paint(self) -> None:
        try:
            self.delete("all")
        except tk.TclError:
            return
        draw_glyph(self, self._name, self._color, self._k, 0.0, 0.0)


# ============================ 实时曲线 ============================


def _catmull(pts: list[tuple[float, float]], steps: int = 7) -> list[float]:
    """Catmull-Rom 插值，返回扁平坐标列表。

    为什么不用 Tk 的 ``smooth=True``：它按贝塞尔近似走控制点，点数一多就会
    冲过端点 —— 面积图会掉到基线以下，看起来像"负流量"；而且面积和折线用两种
    平滑方式，边缘会互相对不上。自己插值一次，两者用同一份坐标。
    """
    if len(pts) < 2:
        return [v for p in pts for v in p]
    pad = [pts[0]] + list(pts) + [pts[-1]]
    out: list[float] = [pts[0][0], pts[0][1]]
    for i in range(1, len(pad) - 2):
        p0, p1, p2, p3 = pad[i - 1], pad[i], pad[i + 1], pad[i + 2]
        for s in range(1, steps + 1):
            t = s / steps
            t2, t3 = t * t, t * t * t
            x = 0.5 * (2 * p1[0] + (-p0[0] + p2[0]) * t
                       + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                       + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
            y = 0.5 * (2 * p1[1] + (-p0[1] + p2[1]) * t
                       + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                       + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
            out += [x, y]
    return out


# 刻度阶梯。取到「数字本身好看」而不是「步长好看」：轴顶只标一个数，
# 只要那个数是 1/1.5/2/2.5/3/4/5/6/8 × 10ⁿ，读起来就不会有 5.9 这种尾巴。
_LADDER = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0,
           10.0, 12.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0, 60.0, 80.0,
           100.0, 150.0, 200.0, 250.0, 300.0, 400.0, 500.0, 600.0, 800.0)


def snap_max(val: float) -> float:
    """把显示单位下的峰值抬到阶梯上的下一档。"""
    if val <= 0:
        return 1.0
    for k in _LADDER:
        if val <= k:
            return k
    return 1000.0


class Chart(tk.Canvas):
    """实时曲线：平滑面积 + 折线 + 悬停读数。

    数据每秒来一次，这里不做补间动画 —— 60 个点铺在 800px 上，肉眼分辨不出
    逐点跳变；真正需要缓动的是**纵轴量程**（峰值从 1 MB/s 跳到 8 MB/s 时，
    若瞬间改刻度，整条曲线会在一帧里"塌下去"），所以只对量程做 260ms 缓动。

    ``scale``：量程取整用的进制（速率传 1024，让刻度落在 KB/MB 上；其余传 1）。

    ``draw(series, window)``：
        series: [(名字, 颜色, 值列表, 是否填面积)]
        值列表里相邻的 ``None`` 表示断点（没样本 / 隧道没通），曲线断开而不是
        画成 0 —— 0 是"没有流量"，None 是"没有数据"，两件事不能画成一样。
    """

    def __init__(self, parent: tk.Misc, height: int = 132, bg: str | None = None,
                 fmt=lambda v: f"{v:.0f}", pad_left: int = 62,
                 scale: float = 1.0, mid_label: bool = True) -> None:
        height, pad_left = sp(height), sp(pad_left)
        outer = bg or parent_bg(parent)
        super().__init__(parent, height=height, bg=outer, highlightthickness=0,
                         bd=0)
        self._outer = outer
        self._fmt = fmt
        self._scale = max(1.0, float(scale))
        self._mid_label = bool(mid_label)
        self._pl = pad_left
        self._pr = sp(10)
        self._pt = sp(8)
        self._pb = sp(19)
        self._series: list[tuple] = []
        self._window = 60.0
        self._ymax = 1.0
        self._target = 1.0
        self._hover = -1
        self._empty_text = "暂无流量数据"
        self._anim = 0
        # 缩放/切页时 <Configure> 会连发很多次：每次整图重建（网格+刻度+两次
        # 样条插值+面积多边形）在 150% DPI 下约 10–20ms。合并到 24ms 后只画
        # 最终尺寸那一帧；尺寸没变（只有位置/父容器布局）直接跳过。
        self._sz = (-1, -1)
        self._sz_job = None
        self.bind("<Configure>", self._on_configure)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hover(-1))

    # ---------- 对外 ----------

    def set_fmt(self, fmt) -> None:
        self._fmt = fmt

    def set_empty_text(self, text: str) -> None:
        self._empty_text = text

    def draw(self, series: list[tuple], window: float,
             scale: float | None = None,
             mid_label: bool | None = None) -> None:
        self._series = series
        self._window = max(1.0, float(window))
        if scale is not None:
            self._scale = max(1.0, float(scale))
        if mid_label is not None:
            self._mid_label = bool(mid_label)
        peak = 0.0
        for _n, _c, vals, _f in series:
            for v in vals:
                if v is not None and v > peak:
                    peak = v
        target = self._axis_max(peak)
        if abs(target - self._target) < 1e-9:
            self._render()
            return
        start, self._target = self._ymax, target
        self._anim += 1
        # 每秒都可能改量程，动画只有 260ms；用令牌让上一帧的补间自己退出，
        # 否则两条动画会同时写同一个 _ymax，曲线会抖。
        tok = self._anim
        animate(self, 260, lambda e, _r:
                self._render_scale(start + (target - start) * e, tok))

    # ---------- 绘制 ----------

    def _on_configure(self, _e=None) -> None:
        w, h = self.winfo_width(), self.winfo_height()
        if (w, h) == self._sz:
            return
        if self._sz[0] < 0:
            # 首次拿到真实尺寸：立刻画，不等 24ms（否则首屏会空白一两帧）
            self._render()
            return
        if self._sz_job is None:
            try:
                self._sz_job = self.after(24, self._render_size)
            except tk.TclError:
                self._sz_job = None
                self._render()

    def _render_size(self) -> None:
        self._sz_job = None
        if self.winfo_exists():
            self._render()

    def _axis_max(self, peak: float) -> float:
        """轴顶取整：先在**标签实际使用的单位**里取整，再乘回原始单位。

        这一步不能省。按十进制取整会出现「6000 KB」这种量程，而标签按 1024
        换成 MB 写成 5.9 MB/s —— 数字是算对的了，看着仍然像没对齐。所以在
        MB 这一档上先取整成 6，再换回 6 MB。
        """
        s = self._scale
        if peak <= 0:
            return s
        if s > 1:                       # 速率：按 1024 的整数次幂选单位
            unit = s
            while peak / unit >= 1024:
                unit *= s
        else:                           # 毫秒/条数：按十进制选单位
            import math
            unit = 10.0 ** math.floor(math.log10(peak))
        return snap_max(peak / unit) * unit

    def _render_scale(self, ymax: float, tok: int) -> None:
        if tok != self._anim:
            return
        self._ymax = ymax
        self._render()

    def _plot(self) -> tuple[int, int, int, int]:
        w = max(40, self.winfo_width())
        h = max(30, self.winfo_height())
        return self._pl, self._pt, w - self._pr, h - self._pb

    def _render(self) -> None:
        self.delete("all")
        self._sz = (self.winfo_width(), self.winfo_height())
        x0, y0, x1, y1 = self._plot()
        if x1 - x0 < 20 or y1 - y0 < 12:
            return
        ymax = self._ymax if self._ymax > 0 else 1.0
        n = 0
        for _n, _c, vals, _f in self._series:
            n = max(n, len(vals))

        # 横向网格：0 / 50% / 100% 三条，只给上面两条标数值。
        # 没有数据时不标数值 —— "1 / 0" 是量程的产物，不是测量结果。
        show_mid = n >= 2 and self._mid_label
        for frac, label in ((0.0, self._fmt(ymax) if n >= 2 else ""),
                            (0.5, self._fmt(ymax / 2) if show_mid else ""),
                            (1.0, "")):
            y = y1 - (y1 - y0) * (1 - frac)
            self.create_line(x0, y, x1, y, fill=T.LINE_SOFT, dash=(2, 3))
            if label:
                self.create_text(x0 - 8, y, text=label, anchor="e",
                                 fill=T.TEXT_3, font=ui(8))

        if n < 2:
            self.create_text((x0 + x1) / 2, (y0 + y1) / 2, text=self._empty_text,
                             fill=T.TEXT_3, font=ui(9))
            return

        # 底部时间刻度：左端是最早一帧，右端是"现在"
        self.create_text(x0, y1 + 11, text=self._ago(self._window), anchor="w",
                         fill=T.TEXT_3, font=ui(8))
        self.create_text(x1, y1 + 11, text="现在", anchor="e",
                         fill=T.TEXT_3, font=ui(8))

        for name, color, vals, fill in self._series:
            runs = self._runs(vals, n, x0, x1, y0, y1, ymax)
            for pts in runs:
                if len(pts) == 1:
                    x, y = pts[0]
                    self.create_oval(x - 1.6, y - 1.6, x + 1.6, y + 1.6,
                                     fill=color, outline="")
                    continue
                if fill:
                    self._area(pts, color, x0, x1, y1)
                flat = _catmull(pts)
                self.create_line(*flat, fill=color, width=2,
                                 capstyle="round", joinstyle="round")
            # 末端圆点：让"现在这一刻在哪"一眼可见
            if runs:
                ex, ey = runs[-1][-1]
                self.create_oval(ex - 3.2, ey - 3.2, ex + 3.2, ey + 3.2,
                                 fill=color, outline=T.CARD, width=1.5)

        if self._hover >= 0:
            self._draw_hover(x0, x1, y0, y1, ymax, n)

    def _ago(self, sec: float) -> str:
        sec = int(round(sec))
        if sec % 60 == 0 and sec >= 60:
            return f"−{sec // 60} 分钟"
        return f"−{sec} 秒"

    def _runs(self, vals: list, n: int, x0: int, x1: int,
              y0: int, y1: int, ymax: float) -> list[list[tuple[float, float]]]:
        """把样本序列切成若干连续段（None 处断开），每段一组坐标。"""
        if not vals:
            return []
        # 右对齐：少一帧时曲线从右侧开始，左端留白，符合"时间轴从右往左长"
        off = n - len(vals)
        span = max(1, n - 1)
        runs: list[list[tuple[float, float]]] = []
        cur: list[tuple[float, float]] = []
        for i, v in enumerate(vals):
            if v is None:
                if cur:
                    runs.append(cur)
                    cur = []
                continue
            x = x0 + (x1 - x0) * ((i + off) / span)
            y = y1 - (y1 - y0) * min(1.0, max(0.0, v / ymax))
            cur.append((x, y))
        if cur:
            runs.append(cur)
        return runs

    def _area(self, pts: list[tuple], color: str, x0: int, x1: int,
              y1: int) -> None:
        flat = _catmull(pts)
        if len(flat) < 4:
            return
        poly = [pts[0][0], y1] + flat + [pts[-1][0], y1]
        # 面积用同一色相的极浅版：Tk 没有 alpha，只能和卡片底色混合出来
        self.create_polygon(poly, fill=_mix(color, T.CARD, 0.86), outline="")

    def _draw_hover(self, x0: int, x1: int, y0: int, y1: int,
                    ymax: float, n: int) -> None:
        i = self._hover
        span = max(1, n - 1)
        x = x0 + (x1 - x0) * (i / span)
        self.create_line(x, y0, x, y1, fill="#c7c7cc", dash=(3, 3), tags="hover")

        rows: list[tuple[str, str, str]] = []
        for name, color, vals, _f in self._series:
            if i >= len(vals) or vals[i] is None:
                continue
            v = vals[i]
            y = y1 - (y1 - y0) * min(1.0, v / ymax)
            self.create_oval(x - 3.0, y - 3.0, x + 3.0, y + 3.0, fill=color,
                             outline=T.CARD, width=1.5, tags="hover")
            rows.append((name, self._fmt(v), color))
        if not rows:
            return

        sec = int(round(self._window - self._window * i / span))
        head = "现在" if sec <= 0 else f"{sec} 秒前"
        f_tip = ui(8)
        w = max(measure(f_tip, head), max(measure(f_tip, f"{k}  {v}") for k, v, _c in rows)) + 22
        h = 20 + len(rows) * 15
        tx = min(max(x0 + 4, x - w / 2), x1 - w - 2)
        ty = max(y0 + 2, y0 + 6)
        rrect(self, tx, ty, tx + w, ty + h, 8, fill=T.DARK, outline="",
              tags="hover")
        self.create_text(tx + 11, ty + 12, text=head, anchor="w", fill="#a1a1a6",
                         font=f_tip, tags="hover")
        for j, (name, val, color) in enumerate(rows):
            yy = ty + 27 + j * 15
            self.create_oval(tx + 12, yy - 2.5, tx + 17, yy + 2.5, fill=color,
                             outline="", tags="hover")
            self.create_text(tx + 23, yy, anchor="w", fill="#f5f5f7",
                             text=f"{name}  {val}", font=f_tip, tags="hover")

    # ---------- 交互 ----------

    def _on_motion(self, e) -> None:
        x0, _y0, x1, _y1 = self._plot()
        n = max([len(vals) for _n, _c, vals, _f in self._series], default=0)
        if n < 2 or x1 - x0 < 20:
            return
        if not (x0 - 4 <= e.x <= x1 + 4):
            self._set_hover(-1)
            return
        idx = int(round((e.x - x0) / (x1 - x0) * (n - 1)))
        self._set_hover(max(0, min(n - 1, idx)))

    def _set_hover(self, idx: int) -> None:
        """悬停只增删 "hover" 层：网格、面积、曲线、刻度都不动。

        原来每次鼠标移一格就 _render()（delete("all") + 重建 200 多个 item，
        140 点的样条还要重算），在图上划过就是几十毫秒一帧的掉帧。
        """
        if idx == self._hover:
            return
        self._hover = idx
        self.delete("hover")
        if idx < 0 or not self._series:
            return
        x0, y0, x1, y1 = self._plot()
        if x1 - x0 < 20 or y1 - y0 < 12:
            return
        n = max((len(vals) for _n, _c, vals, _f in self._series), default=0)
        if n < 2:
            return
        self._draw_hover(x0, x1, y0, y1, self._ymax if self._ymax > 0 else 1.0, n)


# ============================ 侧栏导航 ============================

_ICON_DRAWERS: dict = {}


def _icon(cv: tk.Canvas, name: str, x: float, y: float, color: str, tags: str) -> None:
    """16×16 线性图标。线宽 2、圆头圆角 —— 和整套界面同一支笔。

    不用字体里的符号：不同机器上「⚙」「◈」有的缺字形、有的变成彩色 emoji，
    自己画最稳，也最像 SF Symbols 的克制。
    """
    lw = 2
    kw = dict(fill=color, width=lw, capstyle="round", joinstyle="round", tags=tags)
    c = cv.create_line
    if name == "home":
        c(x - 6.5, y - 0.5, x, y - 6.5, x + 6.5, y - 0.5, **kw)
        c(x - 4.5, y - 1.5, x - 4.5, y + 6.5, x + 4.5, y + 6.5, x + 4.5, y - 1.5, **kw)
    elif name == "wand":
        cv.create_polygon([x, y - 7, x + 1.8, y - 1.8, x + 7, y, x + 1.8, y + 1.8,
                           x, y + 7, x - 1.8, y + 1.8, x - 7, y, x - 1.8, y - 1.8],
                          fill=color, outline="", smooth=True, tags=tags)
        cv.create_oval(x + 4.5, y - 7.5, x + 6.5, y - 5.5, fill=color,
                       outline="", tags=tags)
    elif name == "sliders":
        for i, yy in enumerate((y - 4.5, y, y + 4.5)):
            c(x - 7, yy, x + 7, yy, **kw)
            dx = (-3.5, 3.5, -1.5)[i]
            cv.create_oval(x + dx - 2, yy - 2, x + dx + 2, yy + 2,
                           fill=T.CARD, outline=color, width=lw, tags=tags)
    elif name == "shield":
        # 盾牌 + 对勾：访问控制（访问令牌 / 进程白名单）
        c(x - 6, y - 5, x, y - 7, x + 6, y - 5, x + 6, y + 0.5,
          x, y + 7, x - 6, y + 0.5, x - 6, y - 5, **kw)
        c(x - 2.6, y - 0.2, x - 0.6, y + 2.1, x + 2.8, y - 2.6, **kw)
    elif name == "pulse":
        c(x - 7, y, x - 3.5, y, x - 1, y - 5.5, x + 1.5, y + 5.5, x + 3.5, y,
          x + 7, y, **kw)
    elif name == "doc":
        c(x - 5, y - 7, x + 5, y - 7, x + 5, y + 7, x - 5, y + 7, x - 5, y - 7, **kw)
        c(x - 2.5, y - 2.5, x + 2.5, y - 2.5, **kw)
        c(x - 2.5, y + 1.5, x + 2.5, y + 1.5, **kw)
    elif name == "info":
        cv.create_oval(x - 7, y - 7, x + 7, y + 7, outline=color, width=lw,
                       tags=tags)
        c(x, y + 0.5, x, y + 4.5, **kw)
        cv.create_oval(x - 1.1, y - 3.6, x + 1.1, y - 1.4, fill=color,
                       outline="", tags=tags)

    # 图标按 16px 格画，但在 224px 宽的侧栏里直接乘 DPI 倍数仍偏小 —— 压不住
    # 旁边的文字。这里统一再放大 1.25 倍（等效 20px 格），150% 下落到 30px，
    # 视觉重量才和 10pt 文字相称。
    # canvas.scale 不动 width，线宽必须单独给，否则放大后细得像发丝。
    k = S * 1.25
    if k != 1.0:
        cv.scale(tags, x, y, k, k)
        for item in cv.find_withtag(tags):
            if cv.type(item) in ("line", "oval", "polygon"):
                try:
                    cv.itemconfigure(item, width=max(2, round(2 * k)))
                except tk.TclError:
                    pass


class NavRail(tk.Canvas):
    """左侧导航：白底、圆角选中胶囊、滑动切换 + 悬停反馈。

    事件统一在 canvas 一级处理（按 y 反算索引），不给每个 item 挂绑定 ——
    隐藏的 hover 形状收不到事件，item 之间还会互相遮挡，一路用坐标判断最省心。
    """

    WIDTH = 204         # 侧栏宽度：比 188 稍宽以维持与右侧内容的比例，仍比旧版 224 收窄
    TOP = 96         # 第一项顶部
    ITEM_H = 38
    GAP = 4
    PAD = 14         # 左侧内缩，胶囊宽度 = WIDTH - 2*PAD

    def __init__(self, parent: tk.Misc, items: list[tuple[str, str, str]],
                 on_select, logo: tk.PhotoImage | None = None,
                 title: str = "EdgeCat", sub: str = "") -> None:
        # 类常量是设计稿尺寸，实例化时按 DPI 展开
        self.WIDTH = sp(self.WIDTH)
        self.TOP = sp(self.TOP)
        self.ITEM_H = sp(self.ITEM_H)
        self.GAP = sp(self.GAP)
        self.PAD = sp(self.PAD)
        super().__init__(parent, width=self.WIDTH, bg=T.SIDE,
                         highlightthickness=0, bd=0)
        self._items = items
        self._on_select = on_select
        self._logo = logo            # 必须由外部持有引用，否则被 GC
        self._title = title
        self._sub = sub
        self._current = ""
        self._hover = -1
        self._y = self.TOP           # 胶囊当前 y（动画中）
        # 底部状态行存在实例上，而不是一次性画在画布上 —— 见 set_status 的说明
        self._st_text = ""
        self._st_color = T.TEXT_3
        # 尺寸缓存：缩放期间 <Configure> 会连发几十次，过去每次都 delete("all")
        # 把 20+ 个图标/文字/圆角多边形整组重建。其实图标与文字的坐标只跟 PAD/
        # TOP 走，尺寸变化只影响底板、悬停底、胶囊宽度与底部状态区 —— 只改这几项。
        self._vw = 0
        self._vh = 0
        self._painted = False

        self.bind("<Configure>", self._on_configure)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hover(-1))
        self.bind("<Button-1>", self._on_click)

    # ---- 布局辅助 ----

    def _item_y(self, idx: int) -> float:
        return self.TOP + idx * (self.ITEM_H + self.GAP)

    def _hit(self, y: float) -> int:
        for i in range(len(self._items)):
            top = self._item_y(i)
            if top <= y <= top + self.ITEM_H:
                return i
        return -1

    # ---- 绘制 ----

    def _on_configure(self, _e=None) -> None:
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 8 or h <= 8:
            return
        if not self._painted:
            self._vw, self._vh = w, h
            self._painted = True
            self._paint()
            return
        if (w, h) == (self._vw, self._vh):
            return
        self._vw, self._vh = w, h
        self._resize_to(w, h)

    def _resize_to(self, w: int, h: int) -> None:
        """尺寸变化时只更新与宽高相关的图元（不重建图标/文字）。"""
        try:
            self.coords("navbg", 0, 0, w, h)
            self.coords("navline", w - 1, 0, w - 1, h)
            for i in range(len(self._items)):
                y = self._item_y(i)
                self.coords(f"hov{i}", *rrect_points(
                    self.PAD, y, w - self.PAD, y + self.ITEM_H, sp(10)))
            self.coords("thumb", *rrect_points(
                self.PAD, self._y, w - self.PAD, self._y + self.ITEM_H, sp(10)))
            self._paint_foot(w, h)
        except tk.TclError:
            pass

    def _paint(self) -> None:
        cv = self
        cv.delete("all")
        w = cv.winfo_width() or self.WIDTH
        h = cv.winfo_height() or 640
        self._vw, self._vh = w, h

        cv.create_rectangle(0, 0, w, h, fill=T.SIDE, outline="",
                            tags=("base", "navbg"))
        cv.create_line(w - 1, 0, w - 1, h, fill=T.SIDE_LINE,
                       tags=("base", "navline"))

        # 品牌
        x0 = self.PAD + sp(8)
        if self._logo is not None:
            cv.create_image(x0, sp(34), image=self._logo, anchor="w",
                            tags="brand")
            # 文字起点跟着 logo 的**实际**宽度走：logo 会按 DPI 换成 32/48/64
            # 的一层，写死偏移的话高 DPI 下标题就会贴到猫头上。
            tx = x0 + int(self._logo.width()) + sp(12)
        else:
            tx = x0
        cv.create_text(tx, sp(26), text=self._title, anchor="w", fill=T.TEXT,
                       font=ui(15, "bold"), tags="brand")
        cv.create_text(tx, sp(45), text=self._sub, anchor="w", fill=T.TEXT_3,
                       font=ui(8), tags="brand")

        # 悬停底（先建，藏在胶囊与文字下面）
        for i in range(len(self._items)):
            y = self._item_y(i)
            rrect(cv, self.PAD, y, w - self.PAD, y + self.ITEM_H, sp(10),
                  fill=T.FILL, outline="", tags=f"hov{i}")
            cv.itemconfigure(f"hov{i}", state="hidden")

        # 选中胶囊
        y = self._y
        self._thumb = rrect(cv, self.PAD, y, w - self.PAD, y + self.ITEM_H, sp(10),
                            fill=T.ACCENT, outline="", tags="thumb")
        cv.tag_lower("thumb", "brand")

        # 图标与文字
        for i, (key, label, icon) in enumerate(self._items):
            iy = self._item_y(i) + self.ITEM_H / 2
            on = key == self._current
            # 选中时不用纯白：纯白在饱和蓝上边缘发硬、细看像"没对上"，
            # 极浅的灰蓝（#e8f0fb）既够亮又和蓝同族，这是 Apple 侧栏的做法。
            color = T.ON_ACCENT if on else T.TEXT_2
            _icon(cv, icon, self.PAD + sp(20), iy, color, tags=f"ic{i}")
            cv.create_text(self.PAD + sp(38), iy + sp(1), text=label,
                           anchor="w",
                           fill=T.ON_ACCENT if on else T.TEXT_2,
                           font=ui(10, "bold" if on else "normal"), tags=f"tx{i}")

        self._paint_foot(w, h)

    def _foot_cy(self) -> float:
        """状态圆点的中心 y —— 永远按**当前**画布高度算。

        这就是"绿点跑到左上角"的根因：`start_pulse` 起手时侧栏往往还是
        1×1 或半高（首帧布局没跑完），把那一刻的 `h - sp(38)` 存进闭包里，
        之后每 50ms 的呼吸动画都用这个死坐标。窗口最大化后 Configure 会让
        `_paint_foot` 按新高度重画文字，可动画下一帧又把圆点拽回旧位置 ——
        于是"文字在左下角、圆点在左上角"，而且只要不重新触发状态刷新
        （总览页每 2 秒轮询才调 set_status）就永远不会自愈。

        现在改为每帧现算：圆点、文字、分隔线三者永远同一个基准。
        """
        h = self.winfo_height()
        return (h if h > 8 else 640) - sp(38)

    def _paint_foot(self, w: int, h: int) -> None:
        """底部状态区：分隔线 + 色点 + 状态文字，位置一律按**当前**高度算。

        这三样每次都整组重画（先 delete("foot")），所以窗口放大/缩小后它们
        自动落回左下角；文字内容来自 self._st_*，重绘不会丢失。
        """
        cv = self
        cy = self._foot_cy()
        cv.delete("foot")
        cv.create_line(self.PAD, h - sp(60), w - self.PAD, h - sp(60),
                       fill=T.LINE_SOFT, tags="foot")
        cv.create_oval(sp(14), cy - sp(4), sp(22), cy + sp(4),
                       fill=self._st_color, outline="", tags=("foot", "footdot"))
        if self._st_text:
            cv.create_text(sp(30), cy, text=self._st_text, anchor="w",
                           fill=self._st_color, font=ui(9),
                           tags=("foot", "foottext"))

    def set_status(self, text: str, color: str) -> None:
        """底部状态行。用 canvas 文字而不是 Label，颜色和位置跟着侧栏走。

        为什么不能只在这里 create_text 一次：_paint 每次重绘都 delete("foot")，
        会把这段文字一起删掉。窗口一改大小就触发 Configure → _paint，状态行
        于是要么消失、要么停在上一帧的位置 —— 用户看到的就是「运行状态不跟着
        窗口走」。现在文字存在实例上，由 _paint_foot 每帧重画。
        """
        self._st_text = text
        self._st_color = color
        if not self.winfo_exists():
            return
        # 建界面阶段还会拿到 1×1 的"未布局"尺寸，那时按设计稿兜底，
        # 等第一次 <Configure> 重绘就回到真实位置。
        w = self.winfo_width()
        h = self.winfo_height()
        self._paint_foot(w if w > 8 else self.WIDTH, h if h > 8 else 640)

    def start_pulse(self, color: str = T.GREEN) -> None:
        """运行中时的呼吸点：半径 2→4→2，1.6s 一循环。

        坐标每帧现算（`_foot_cy`）：窗口拉大/最大化时圆点跟文字一起下移，
        不再被 50ms 的动画钉在启动那一刻的高度上。
        """
        self.stop_pulse()
        phase = {"v": 0.0}

        def tick() -> None:
            if not self.winfo_exists():
                return
            try:
                iconic = self.winfo_toplevel().state() == "iconic"
            except tk.TclError:
                return
            if not iconic:
                phase["v"] += 0.06
                import math
                r = 2.4 * S + (math.sin(phase["v"] * 3.0) + 1) * 1.0 * S
                cx = sp(18)
                cy = self._foot_cy()
                self.coords("footdot", cx - r, cy - r, cx + r, cy + r)
                self.itemconfigure("footdot", fill=color)
                delay = 60
            else:
                # 最小化时暂停呼吸：省掉每秒 16 次唤醒，还原/缩放时也不与之争抢
                delay = 200
            try:
                self._pulse = self.after(delay, tick)
            except tk.TclError:
                self._pulse = None

        tick()

    def stop_pulse(self) -> None:
        t = getattr(self, "_pulse", None)
        if t:
            try:
                self.after_cancel(t)
            except tk.TclError:
                pass
            self._pulse = None
        cy = self._foot_cy()
        self.coords("footdot", sp(14), cy - sp(4), sp(22), cy + sp(4))
        self.itemconfigure("footdot", fill=self._st_color)

    # ---- 交互 ----

    def _set_hover(self, idx: int) -> None:
        if idx == self._hover:
            return
        if self._hover >= 0:
            self.itemconfigure(f"hov{self._hover}", state="hidden")
        self._hover = idx
        if idx >= 0 and self._items[idx][0] != self._current:
            self.itemconfigure(f"hov{idx}", state="normal")
            self.tag_raise(f"hov{idx}", "thumb")

    def _on_motion(self, e) -> None:
        self._set_hover(self._hit(e.y))

    def _on_click(self, e) -> None:
        idx = self._hit(e.y)
        if idx >= 0:
            self._on_select(self._items[idx][0])

    def select(self, key: str, animate_: bool = True) -> None:
        idx = next((i for i, it in enumerate(self._items) if it[0] == key), -1)
        if idx < 0:
            return
        prev = self._current
        self._current = key
        self.itemconfigure(f"hov{idx}", state="hidden")

        # 颜色与字重回填
        for i, (k, _l, _ic) in enumerate(self._items):
            on = k == key
            self.itemconfigure(f"tx{i}", fill=T.ON_ACCENT if on else T.TEXT_2,
                               font=ui(10, "bold" if on else "normal"))
            self.delete(f"ic{i}")
            _icon(self, _ic, self.PAD + sp(20),
                  self._item_y(i) + self.ITEM_H / 2,
                  T.ON_ACCENT if on else T.TEXT_2, tags=f"ic{i}")

        target = self._item_y(idx)
        start = self._y
        if not animate_ or prev == "":
            self._y = target
            self.coords("thumb", *self._thumb_coords(target))
            return

        def step(e: float, _r: float) -> None:
            self._y = start + (target - start) * e
            self.coords("thumb", *self._thumb_coords(self._y))

        # key="thumb"：连点导航时只保留最后一段位移，旧的 16ms 回调链直接取消，
        # 否则多条链各自以"当前 y"为起点写回，胶囊会来回抖、看起来像卡住。
        animate(self, 220, step, key="thumb")

    def _thumb_coords(self, y: float) -> tuple:
        w = self._vw or self.winfo_width() or self.WIDTH
        # 点数必须和 rrect 建出来的形状一致（现在是四角各 8 点的真圆弧）。
        # 少给几个值，Tk 会保留剩余旧坐标，胶囊就被拧成方块或斜片。
        return tuple(rrect_points(self.PAD, y, w - self.PAD, y + self.ITEM_H,
                                  sp(10)))


# ============================ 日志区 ============================


class LogView(tk.Frame):
    """圆角日志面板：浅灰底、等宽字、只读。

    外层 canvas 画圆角与描边，Text 铺满内部。两者同色，四角自然融入圆角，
    不需要真的裁剪（Tk 也裁不了）。

    ``scrollbar=True`` 时在右侧挂一条细滑块（v7）：日志与自检输出常年比可视区
    长十几行，没有滑块，用户根本不知道"下面还有"，只会觉得输出被截断了。
    """

    def __init__(self, parent: tk.Misc, rows: int = 8, size: int = 9,
                 bg: str | None = None, fill: str = T.BG_SOFT,
                 scrollbar: bool = False) -> None:
        outer = bg or parent_bg(parent)
        super().__init__(parent, bg=outer)
        self.cv = tk.Canvas(self, bg=outer,
                            height=sp(rows * (size + 8) + 24),
                            highlightthickness=0, bd=0)

        self.text = tk.Text(self.cv, wrap="word", bd=0, relief="flat",
                            bg=fill, fg="#3a3a3c", insertbackground=T.TEXT,
                            font=mono(size), padx=sp(14), pady=sp(11),
                            spacing1=1, spacing3=2, state="disabled",
                            selectbackground="#d6e4fb", highlightthickness=0)
        self._win = self.cv.create_window(1, 1, window=self.text, anchor="nw")
        self._paint_bg = None
        self.cv.bind("<Configure>", self._resize)

        self.sb: ttk.Scrollbar | None = None
        if scrollbar:
            self.sb = ttk.Scrollbar(self, orient="vertical",
                                    style="Vertical.TScrollbar",
                                    command=self.text.yview)
            self.sb.pack(side="right", fill="y", padx=(sp(4), 0))
            self.text.configure(yscrollcommand=self.sb.set)
            self.cv.pack(side="left", fill="both", expand=True)
        else:
            self.cv.pack(fill="both", expand=True)

    def _resize(self, _e=None) -> None:
        w = self.cv.winfo_width()
        h = self.cv.winfo_height()
        if w <= 4 or h <= 4:
            return
        bg = str(self.text.cget("bg"))
        # Text 是矩形，铺到边上会把四个圆角整个盖掉（视觉上就变成直角）。
        # 让它内缩 6px：外面留一圈同色底，圆角才露得出来。
        inset = sp(6)
        self.cv.delete("fill", "border")
        rrect(self.cv, 0.5, 0.5, w - 0.5, h - 0.5, sp(10),
              fill=bg, outline="", tags="fill")
        self.cv.tag_lower("fill")
        rrect(self.cv, 0.5, 0.5, w - 0.5, h - 0.5, sp(10),
              fill="", outline=T.LOG_LINE, width=1, tags="border")
        self.cv.tag_raise("border")
        self.cv.itemconfigure(self._win, width=w - 2 * inset,
                              height=h - 2 * inset)
        self.cv.coords(self._win, inset, inset)

    # ---- 便捷接口 ----

    def append(self, line: str) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", line.rstrip() + "\n")
        self.text.see("end")
        self.text.configure(state="disabled")

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def set(self, lines: list[str]) -> None:
        self.clear()
        self.text.configure(state="normal")
        self.text.insert("1.0", "\n".join(lines))
        self.text.see("end")
        self.text.configure(state="disabled")


# ============================ 页头 / 滚动容器 ============================


def page_header(parent: tk.Misc, title: str, sub: str = "",
                sub_color: str = T.TEXT_NOTE) -> tk.Frame:
    """页面顶部：20px 标题 + 一行说明（很浅的蓝），左对齐，下方留 18px。

    副标题是这一页的「一句话气质」，不是功能清单：写得短、写得轻。
    v5 曾把它压到 7pt，实测比全界面最小的 8pt 还小 —— 字都糊成一粒，
    读不清也谈不上"轻"。v6 提到 9pt（与次级正文同号），靠颜色退后而不是靠
    字号退后：浅蓝 + 9pt，能读，但不抢标题。
    它的宽度跟随窗口（autowrap），窗口窄了才折行，宽了一行装得下就一行。
    """
    head = tk.Frame(parent, bg=parent_bg(parent))
    head.pack(fill="x", pady=(0, 18))
    tk.Label(head, text=title, bg=parent_bg(parent), fg=T.TEXT,
             font=ui(20, "bold"), anchor="w").pack(fill="x")
    if sub:
        lb = tk.Label(head, text=sub, bg=parent_bg(parent), fg=sub_color,
                      font=ui(9), anchor="w", justify="left")
        lb.pack(fill="x", pady=(6, 0))
        autowrap(lb, head)
    return head


class ScrollFrame(tk.Frame):
    """竖向滚动容器：设置页内容长，必须能滚。滚轮只在指针进入本容器时生效。

    <MouseWheel> 只有一个全局绑定位：过去每个实例都调 bind_all，
    后创建的实例会覆盖先创建的那个，于是总览/设置/诊断等多个页面里
    只有最后创建的一个能滚——表现就是设置页滚轮失效。
    这里改成类级「只绑一次 + 按鼠标坐标分发给命中的容器」。
    """

    _wheel_bound = False          # 全局绑定只装一次
    _live: list["ScrollFrame"] = []  # 仍然存在的实例（弱引用式清理见 _on_wheel）

    def __init__(self, parent: tk.Misc, bg: str = T.BG) -> None:
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        # 右侧固定 10px 滚动条槽位：滚动条显隐只用 place/place_forget，画布宽度
        # 永远不变。以前 vbar 是 pack/forget，每次显隐画布宽度变化 10px → body
        # 全体重新排版 → 卡片重新换行长中文（实测一轮 5 张卡多花 ~150ms，
        # 而且滚动条和宽度互相触发好几轮）。留一条 10px 的空白槽位肉眼几乎
        # 看不出，换来首次显示 / 切页 / 缩放时不再反复重排。
        self._gutter = tk.Frame(self, bg=bg, width=10, height=1)
        # 经典 Tk 滚动条的滑块颜色取 -background：原来写成 bg（=页面底色），
        # 滑块和底色一模一样，等于没有滚动条 —— 用户看不出"这页还能往下翻"。
        self.vbar = tk.Scrollbar(self._gutter, orient="vertical", width=10,
                                 command=self.canvas.yview,
                                 bd=0, relief="flat", bg="#c7c7cc",
                                 troughcolor=bg, activebackground="#a8a8ad",
                                 highlightthickness=0)
        self.body = tk.Frame(self.canvas, bg=bg)

        self._win = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self._gutter.pack(side="right", fill="y")
        self._bar_on = False     # 滚动条当前是否已显示（浮在槽位上）
        self._bar_want = False   # 最新一帧算出来的期望状态
        self._bar_job = None
        self._dirty = False      # 隐藏期间被改动过，显示后要补一次同步
        self._hold_bar = False   # 过渡动画期间冻结滚动条显隐（避免一帧闪现）
        self._cv_w = 0           # 上一轮写进 body 的视口宽度（去重）
        self._region = None      # 上一轮写进画布的 scrollregion（去重）

        self.body.bind("<Configure>", self._on_body)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Map>", self._on_map)

        ScrollFrame._live = [s for s in ScrollFrame._live if s.winfo_exists()]
        if self not in ScrollFrame._live:
            ScrollFrame._live.append(self)
        if not ScrollFrame._wheel_bound:
            self.canvas.bind_all("<MouseWheel>", ScrollFrame._on_wheel)
            ScrollFrame._wheel_bound = True

    def _on_scroll(self, first: str, last: str) -> None:
        # 内容没超出时自动隐藏滚动条，界面更干净
        if self._hold_bar:
            return
        self.vbar.set(first, last)
        need = not (float(first) <= 0.0 and float(last) >= 1.0)
        if need == self._bar_want:
            return
        self._bar_want = need
        # yscrollcommand 是 Tk 在派发滚动时回调进来的。此刻直接 pack/pack_forget
        # 会改画布宽度 → 又一轮 <Configure> → 又回调进来，形成"显示/隐藏"自激。
        # 推到 idle 里做一次，同一轮里的多次请求自动合并。
        if self._bar_job is None:
            self._bar_job = self.after_idle(self._apply_bar)

    def hold_bar(self, hold: bool) -> None:
        """过渡动画开始/结束时冻结或恢复滚动条显隐，落定后再按真实内容判断。"""
        self._hold_bar = bool(hold)
        if not hold:
            try:
                need = self.body.winfo_reqheight() > self.canvas.winfo_height() + 1
            except tk.TclError:
                return
            self._bar_want = need
            if self._bar_job is None:
                try:
                    self._bar_job = self.after_idle(self._apply_bar)
                except tk.TclError:
                    self._bar_job = None

    def _apply_bar(self) -> None:
        self._bar_job = None
        if not self.winfo_exists():
            return
        if self._hold_bar:
            return
        if not self.canvas.winfo_ismapped():
            self._dirty = True          # 显示出来时由 _on_map 补
            return
        need = self._bar_want
        if need == self._bar_on:
            return
        self._bar_on = need
        # 浮在固定槽位上：显隐不改画布宽度，不再触发整页重排
        if need:
            self.vbar.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        else:
            self.vbar.place_forget()

    def _on_body(self, _e=None) -> None:
        # 关键：绝不在"画布没显示"时改 scrollregion。
        # 改 scrollregion 会让 Tk 重算视口，Windows 上这条路径可能走
        # TkScrollWindow → XCopyArea → TkWinGetDrawableDC；此时窗口正在
        # pack/unpack 中途，drawable 可能已经没了 —— 这就是实测崩溃现场
        # （tk86t!TkWinGetDrawableDC+0x1A，返回地址在 XCopyArea+0x32）。
        # 未显示就只记个脏标记，等 <Map> 再同步一次。
        if not self.canvas.winfo_ismapped():
            self._dirty = True
            return
        self._dirty = False
        region = self.canvas.bbox("all")
        if region == self._region:
            return
        self._region = region
        self.canvas.configure(scrollregion=region)

    def _on_map(self, _e=None) -> None:
        if self._dirty:
            self._on_body()
            # 隐藏期间 _apply_bar 可能因未显示而搁置过滚动条显隐，重新显示时补一次
            if self._bar_job is None and not self._hold_bar:
                try:
                    self._bar_job = self.after_idle(self._apply_bar)
                except tk.TclError:
                    self._bar_job = None

    def _on_canvas(self, event) -> None:
        # 注意：这里不能因为 width 小就跳过（试过 ≤4 直接 return，结果诊断页/
        # 文档页的内嵌 body 再也拿不到真实宽度，卡片全部停在默认高度）。
        # 宽度传播只有这一条路径，跳过一次就等于断链。
        # 同样的宽度不重复写：每次 itemconfigure 都会让 Tk 重新排一遍 body 下
        # 的所有卡片（含中文换行测量），是切页/缩放首帧最贵的一步。
        w = int(event.width)
        if w == self._cv_w:
            return
        self._cv_w = w
        self.canvas.itemconfigure(self._win, width=w)

    @classmethod
    def _on_wheel(cls, event) -> None:
        """全局唯一的滚轮处理：找到鼠标所在的那个 ScrollFrame 再滚。

        event.widget 通常是最内层的子控件（Label/Button 等），
        沿 master 链往上找，命中哪个实例的 canvas/body 就滚哪个。

        **必须取最近的那个实例**（v6）：从总览页开始出现了「滚动容器里再套
        一个滚动容器」（实时信息列表嵌在整页滚动里）。过去是按实例创建顺序
        返回第一个命中者，而外层容器总是先创建 —— 结果在内层列表上滚滚轮，
        动的是整页而不是列表。改成从事件控件往上走、第一个命中的实例胜出，
        就是最内层那个；如果那一层已经没有可滚的余量，再继续往上交给外层。
        """
        w = event.widget.winfo_containing(event.x_root, event.y_root) \
            if event.widget is not None else None
        # 兜底：某些平台 winfo_containing 返回 None，退回从事件控件本身找
        if w is None:
            w = event.widget
        # 指针落在可滚动的 Text（日志、自检输出）里：交给 Text 自己滚。
        # tk.Text 的类绑定已经处理过这一次滚轮，这里再滚外层就是"滚了两倍"。
        if isinstance(w, tk.Text):
            try:
                first, last = w.yview()
            except tk.TclError:
                first, last = 0.0, 1.0
            if not (first <= 0.0 and last >= 1.0):
                return
        step = int(-event.delta / 120)
        if step == 0:               # 高精度滚轮/触控板会给出 <120 的增量
            step = -1 if event.delta > 0 else 1
        cur = w
        while cur is not None:
            inst = None
            for cand in list(cls._live):
                if not cand.winfo_exists():
                    continue
                if cur is cand.canvas or cur is cand.body:
                    inst = cand
                    break
            if inst is not None:
                try:
                    first, last = inst.canvas.yview()
                except tk.TclError:
                    return
                # 这一层能滚动就滚它；已经顶到两端就把机会让给外层容器
                if not (first <= 0.0 and last >= 1.0):
                    inst.canvas.yview_scroll(step, "units")
                    return
            cur = getattr(cur, "master", None)


def style_ttk(root: tk.Misc) -> None:
    """把 ttk 里还要用的少数控件（下拉、滚动条）压到与手绘控件同一视觉。"""
    from tkinter import ttk

    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    st.configure(".", font=ui(10), background=T.BG, foreground=T.TEXT)
    st.configure("TFrame", background=T.BG)
    st.configure("TCombobox", fieldbackground=T.CARD, background=T.CARD,
                 bordercolor=T.LINE, lightcolor=T.LINE, darkcolor=T.LINE,
                 arrowcolor=T.TEXT_2, padding=4)
    st.map("TCombobox", fieldbackground=[("readonly", T.CARD)])
    st.configure("Vertical.TScrollbar", gripcount=0, background="#c7c7cc",
                 darkcolor=T.BG, lightcolor=T.BG, troughcolor=T.BG,
                 bordercolor=T.BG, arrowcolor=T.BG, arrowsize=1, width=10)

