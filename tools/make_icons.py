#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""开发工具：生成图标资源（不进入发布包）。

两个来源，因为大小尺寸的需求根本不同：

* **大尺寸**（32–256）：直接用美术母版 `edgecat.png`（512×512，带胡须的猫头）。
* **小尺寸**（16/24）：母版缩到 16px 只剩一团糊——胡须变成灰边、眼睛糊成脏点。
  所以小尺寸单独画一版「简化猫头」：粗轮廓、无胡须、高对比，在 16px 下也能认出是猫。

产出：
    edgecat.ico        16/24（简化）+ 32/48/64/128/256（母版）共 7 个尺寸
    edgecat_32.png     侧栏左上角标识，必须**真 32×32**（用 128 会撑开侧栏）
    edgecat_256.png    Tk 不支持 ico 时的兜底大图标

用法：
    python tools/make_icons.py
"""

from __future__ import annotations

import io
import struct
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
MASTER = HERE / "edgecat.png"

BLUE = (47, 111, 237, 255)      # #2f6fed 品牌蓝
WHITE = (255, 255, 255, 255)
INK = (30, 36, 48, 255)         # 眼睛


def small_head(px: int) -> Image.Image:
    """在 16 单位栅格上画一版极简猫头，再按需要缩放。"""
    ss = 16                        # 超采样倍数
    n = 16 * ss
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    u = float(ss)                  # 1 单位 = u 像素

    d.rounded_rectangle([0, 0, n - 1, n - 1], radius=3.2 * u, fill=BLUE)
    # 耳朵（两个三角，先画，后面被头盖住下缘）
    d.polygon([(3.3 * u, 7.4 * u), (4.7 * u, 1.5 * u), (7.2 * u, 5.2 * u)], fill=WHITE)
    d.polygon([(12.7 * u, 7.4 * u), (11.3 * u, 1.5 * u), (8.8 * u, 5.2 * u)], fill=WHITE)
    # 头
    d.ellipse([2.9 * u, 4.4 * u, 13.1 * u, 13.6 * u], fill=WHITE)
    # 眼睛
    r = 1.0 * u
    for cx in (6.0, 10.0):
        cy = 9.0 * u
        d.ellipse([cx * u - r, cy - r, cx * u + r, cy + r], fill=INK)

    return im.resize((px, px), Image.LANCZOS)


def build_ico(path: Path, images: dict[int, Image.Image]) -> None:
    """把多张图写成一个 ico（PNG 压缩条目，Vista 以后都认）。"""
    blobs = []
    for size in sorted(images):
        buf = io.BytesIO()
        images[size].save(buf, format="PNG", optimize=True)
        blobs.append((size, buf.getvalue()))

    off = 6 + 16 * len(blobs)
    directory = b""
    data = b""
    for size, blob in blobs:
        dim = 0 if size >= 256 else size      # 256 在 ico 里写 0
        directory += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32,
                                 len(blob), off + len(data))
        data += blob
    path.write_bytes(struct.pack("<HHH", 0, 1, len(blobs)) + directory + data)


def main() -> int:
    if not MASTER.is_file():
        raise SystemExit(f"[FAIL] 缺少母版：{MASTER}")
    master = Image.open(MASTER).convert("RGBA")

    images: dict[int, Image.Image] = {}
    for size in (32, 48, 64, 128, 256):
        images[size] = master.resize((size, size), Image.LANCZOS)
    for size in (16, 24):
        images[size] = small_head(size)

    # 36 / 40 这两层不是"凑数"，是任务栏的真实需求：150% 缩放下任务栏按钮
    # 里的图标实测就是 36x36，而 ICO 里原来只有 48 —— Windows 只能把 48 硬缩
    # 到 36，边缘必然发糊（实测截图里猫头轮廓带一圈灰边就是这个原因）。
    # 100% / 125% 缩放对应 24 / 30，同样不在档位上，所以把常见档位补齐，
    # 让"要多少给多少"尽量成立。
    for size in (36, 40):
        images[size] = master.resize((size, size), Image.LANCZOS)

    ico = HERE / "edgecat.ico"
    build_ico(ico, images)
    print(f"[图标] edgecat.ico  {ico.stat().st_size:,} B  尺寸 {sorted(images)}")

    # 侧栏 logo 要按 DPI 选层：150% 下 32px 的图只占物理 32px，而它旁边的
    # 文字、胶囊都放大到 1.5 倍，logo 就显得又小又糊。多给 48/64 两档，
    # 界面按 sp(32) 选最接近的一层，永远是"缩小显示"而不是"放大显示"。
    for name, size in (("edgecat_32.png", 32), ("edgecat_48.png", 48),
                       ("edgecat_64.png", 64), ("edgecat_256.png", 256)):
        out = HERE / name
        images[size].save(out, optimize=True)
        print(f"[图标] {name}  {size}x{size}  {out.stat().st_size:,} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
