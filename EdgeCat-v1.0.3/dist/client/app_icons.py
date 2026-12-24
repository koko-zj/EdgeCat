# -*- coding: utf-8 -*-
"""程序图标提取与缓存 —— 纯标准库（ctypes + zlib），不依赖 Pillow。

给「快捷访问」里的本机应用瓦片用：从 .exe / .ico 里取出原生图标，转成
64×64 RGBA 的 PNG，缓存在 `%LOCALAPPDATA%\\EdgeCat\\icon_cache\\`，界面用
Tk 的 PhotoImage 直接加载。这样离线、便携运行时包内都不需要额外依赖。

实现路径
--------
* .exe / .dll：以 LOAD_LIBRARY_AS_DATAFILE 方式映射（不执行任何代码、不触发
  DllMain），枚举 RT_GROUP_ICON(14) 取第一组，再按组内条目读 RT_ICON(3)。
  组内条目本身带尺寸/位深/ID；资源若以 PNG 存放（Vista+ 的 256px 图标）直接
  用 zlib 解码，否则按 BITMAPINFOHEADER 解析 DIB（32/24/8/4/1 位）+ AND 掩码。
* .ico：直接解析 ICONDIR；条目数据是 PNG 或 DIB，复用同一套解码。
* 失败一律返回 None —— 调用方退回「程序名 + 底色」的字母瓦片，不影响使用。
"""

from __future__ import annotations

import hashlib
import os
import struct
import zlib
from pathlib import Path

TARGET = 64          # 输出图标边长（px）


# ---------------------------------------------------------------- PNG 编码

def _png_encode(w: int, h: int, rgba: bytes) -> bytes:
    """RGBA 顶行优先 → PNG（filter 0，zlib 最高压缩）。"""
    stride = w * 4
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows += rgba[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + chunk(b"IEND", b""))


def _png_decode(data: bytes) -> tuple[int, int, bytes] | None:
    """最小 PNG 解码：只认 8bit RGB/RGBA、非隔行（图标资源都是这种）。"""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    w = h = 0
    color = 0
    idat = bytearray()
    try:
        while pos + 8 <= len(data):
            ln = struct.unpack_from(">I", data, pos)[0]
            tag = data[pos + 4:pos + 8]
            body = data[pos + 8:pos + 8 + ln]
            pos += 12 + ln
            if tag == b"IHDR":
                w, h, depth, color, _comp, _filt, inter = struct.unpack(
                    ">IIBBBBB", body[:13])
                if depth != 8 or inter != 0 or color not in (2, 6):
                    return None
                if w <= 0 or h <= 0 or w > 512 or h > 512:
                    return None
            elif tag == b"IDAT":
                idat += body
            elif tag == b"IEND":
                break
    except (struct.error, IndexError):
        return None
    if not w or not color:
        return None
    bpp = 4 if color == 6 else 3
    stride = w * bpp
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    if len(raw) < (stride + 1) * h:
        return None
    # 反滤波（PNG filter 0～4）
    out = bytearray(stride * h)
    prev = bytearray(stride)
    rp = 0
    for y in range(h):
        ft = raw[rp]
        rp += 1
        line = bytearray(raw[rp:rp + stride])
        rp += stride
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ft == 3:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ft == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if bpp == 4:
        return w, h, bytes(out)
    rgba = bytearray(w * h * 4)
    for i in range(w * h):
        rgba[i * 4:i * 4 + 3] = out[i * 3:i * 3 + 3]
        rgba[i * 4 + 3] = 255
    return w, h, bytes(rgba)


# ------------------------------------------------------------ DIB → RGBA

def _dib_to_rgba(dib: bytes, w: int, h: int) -> bytes | None:
    """解析 ICO 条目里的 DIB（BITMAPINFOHEADER + 调色板 + XOR + AND 掩码）。"""
    if len(dib) < 40:
        return None
    try:
        (bi_size, bi_w, bi_h, planes, bpp, comp, _size_img,
         _xp, _yp, clr_used, _imp) = struct.unpack_from("<IiiHHIIiiII", dib, 0)
    except struct.error:
        return None
    if bi_size < 40 or bi_w <= 0 or bi_h == 0 or comp != 0:
        return None
    if bpp not in (1, 4, 8, 24, 32):
        return None
    if w <= 0:
        w = bi_w
    if h <= 0:
        h = abs(bi_h) // 2
    if w * h > 1024 * 1024 or h <= 0:
        return None
    off = bi_size
    palette = b""
    if bpp <= 8:
        ncol = clr_used or (1 << bpp)
        ncol = min(ncol, 256)
        palette = dib[off:off + ncol * 4]
        off += ncol * 4
    xor_stride = ((w * bpp + 31) // 32) * 4
    xor_size = xor_stride * h
    if off + xor_size > len(dib):
        return None
    xor = dib[off:off + xor_size]
    mask_off = off + xor_size
    mask_stride = ((w + 31) // 32) * 4
    has_mask = mask_off + mask_stride * h <= len(dib)
    mask = dib[mask_off:mask_off + mask_stride * h] if has_mask else b""

    rgba = bytearray(w * h * 4)
    any_alpha = False
    for y in range(h):
        src_y = h - 1 - y            # DIB 行自底向上
        row = src_y * xor_stride
        mrow = src_y * mask_stride
        for x in range(w):
            r = g = b = a = 0
            if bpp == 32:
                b, g, r, a = xor[row + x * 4:row + x * 4 + 4]
                if a:
                    any_alpha = True
            elif bpp == 24:
                b, g, r = xor[row + x * 3:row + x * 3 + 3]
                a = 255
            else:
                if bpp == 8:
                    idx = xor[row + x]
                elif bpp == 4:
                    idx = (xor[row + x // 2] >> (4 if x % 2 == 0 else 0)) & 0x0F
                else:
                    idx = (xor[row + x // 8] >> (7 - x % 8)) & 1
                if idx * 4 + 3 < len(palette):
                    b, g, r, _ = palette[idx * 4:idx * 4 + 4]
                a = 255
            if has_mask and bpp != 32:
                bit = (mask[mrow + x // 8] >> (7 - x % 8)) & 1
                if bit:
                    a = 0
            o = (y * w + x) * 4
            rgba[o:o + 4] = bytes((r, g, b, a))
    if not any_alpha:
        # 32bpp 但 alpha 全 0（部分老资源）：用 AND 掩码补透明度
        if has_mask:
            for y in range(h):
                src_y = h - 1 - y
                mrow = src_y * mask_stride
                for x in range(w):
                    bit = (mask[mrow + x // 8] >> (7 - x % 8)) & 1
                    rgba[(y * w + x) * 4 + 3] = 0 if bit else 255
        else:
            for i in range(3, len(rgba), 4):
                rgba[i] = 255
    return bytes(rgba)


def _decode_entry(data: bytes, w: int, h: int) -> tuple[int, int, bytes] | None:
    """ICONIMAGE 数据（PNG 或 DIB）→ (w, h, rgba)。"""
    if data.startswith(b"\x89PNG"):
        return _png_decode(data)
    rgba = _dib_to_rgba(data, w, h)
    if rgba is None:
        return None
    return w, h, rgba


# ---------------------------------------------------------------- 缩放

def _resize_rgba(rgba: bytes, w: int, h: int, out: int = TARGET) -> bytes:
    """把 RGBA 图缩放到 out×out。缩小用区域平均（256→64 最干净），放大用双线性。"""
    if w == out and h == out:
        return rgba
    dst = bytearray(out * out * 4)
    if w >= out and h >= out:
        for oy in range(out):
            y0 = oy * h // out
            y1 = max(y0 + 1, (oy + 1) * h // out)
            for ox in range(out):
                x0 = ox * w // out
                x1 = max(x0 + 1, (ox + 1) * w // out)
                r = g = b = a = n = 0
                for yy in range(y0, y1):
                    base = yy * w * 4
                    for xx in range(x0, x1):
                        o = base + xx * 4
                        r += rgba[o]
                        g += rgba[o + 1]
                        b += rgba[o + 2]
                        a += rgba[o + 3]
                        n += 1
                if n:
                    r //= n
                    g //= n
                    b //= n
                    a //= n
                o = (oy * out + ox) * 4
                dst[o:o + 4] = bytes((r, g, b, a))
        return bytes(dst)
    # 双线性放大 / 混合尺寸
    fx = w / out
    fy = h / out
    for oy in range(out):
        sy = max(0.0, min(h - 1.0, (oy + 0.5) * fy - 0.5))
        y0 = int(sy)
        y1 = min(h - 1, y0 + 1)
        ty = sy - y0
        for ox in range(out):
            sx = max(0.0, min(w - 1.0, (ox + 0.5) * fx - 0.5))
            x0 = int(sx)
            x1 = min(w - 1, x0 + 1)
            tx = sx - x0
            o00 = (y0 * w + x0) * 4
            o10 = (y0 * w + x1) * 4
            o01 = (y1 * w + x0) * 4
            o11 = (y1 * w + x1) * 4
            vals = []
            for c in range(4):
                top = rgba[o00 + c] * (1 - tx) + rgba[o10 + c] * tx
                bot = rgba[o01 + c] * (1 - tx) + rgba[o11 + c] * tx
                vals.append(int(round(top * (1 - ty) + bot * ty)))
            o = (oy * out + ox) * 4
            dst[o:o + 4] = bytes(vals)
    return bytes(dst)


# ---------------------------------------------------------------- ICO 文件

def _ico_entries(data: bytes) -> list[tuple[int, int, int, bytes]]:
    """解析 .ico 文件 → [(w, h, bpp, image_bytes)]。"""
    if len(data) < 6:
        return []
    try:
        reserved, typ, count = struct.unpack_from("<HHH", data, 0)
    except struct.error:
        return []
    if reserved != 0 or typ != 1 or count <= 0 or count > 256:
        return []
    out = []
    for i in range(count):
        off = 6 + i * 16
        if off + 16 > len(data):
            break
        w, h, _cc, _res, _pl, bpp, size, img_off = struct.unpack_from(
            "<BBBBHHII", data, off)
        block = data[img_off:img_off + size]
        if not block:
            continue
        out.append((w or 256, h or 256, bpp, block))
    return out


# --------------------------------------------------------- PE 图标资源

def _pe_icon_entries(path: str) -> list[tuple[int, int, int, bytes]]:
    """从 .exe/.dll 的 RT_GROUP_ICON 读出第一组的全部条目。"""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE,
                                       wintypes.DWORD]
        k32.LoadLibraryExW.restype = wintypes.HMODULE
        k32.FindResourceW.argtypes = [wintypes.HMODULE, wintypes.LPCWSTR,
                                      wintypes.LPCWSTR]
        k32.FindResourceW.restype = wintypes.HRSRC
        k32.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
        k32.LoadResource.restype = wintypes.HGLOBAL
        k32.LockResource.argtypes = [wintypes.HGLOBAL]
        k32.LockResource.restype = ctypes.c_void_p
        k32.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
        k32.SizeofResource.restype = wintypes.DWORD
        k32.FreeLibrary.argtypes = [wintypes.HMODULE]
        k32.FreeLibrary.restype = wintypes.BOOL
    except Exception:
        return []

    LOAD_LIBRARY_AS_DATAFILE = 0x00000002
    mod = k32.LoadLibraryExW(os.path.abspath(path), None,
                             LOAD_LIBRARY_AS_DATAFILE)
    if not mod:
        return []

    def read_res(resname, rtype) -> bytes:
        """resname/rtype 可以是整数资源 ID，也可以是字符串名。"""
        def norm(v):
            if isinstance(v, str):
                return v
            return ctypes.cast(ctypes.c_void_p(v), wintypes.LPCWSTR)

        h = k32.FindResourceW(mod, norm(resname), norm(rtype))
        if not h:
            return b""
        ln = int(k32.SizeofResource(mod, h))
        if ln <= 0 or ln > 4 * 1024 * 1024:
            return b""
        p = k32.LockResource(k32.LoadResource(mod, h))
        if not p:
            return b""
        return ctypes.string_at(p, ln)

    try:
        # 枚举 RT_GROUP_ICON(14) 的名字：整数 ID 或字符串（有的程序用自定义名）。
        groups: list = []
        player = None
        try:
            ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE,
                                          ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.c_void_p)

            def _cb(_m, _t, name, _l):
                if name:
                    if name < 0x10000:
                        groups.append(int(name))
                    else:
                        try:
                            groups.append(ctypes.wstring_at(name))
                        except (ValueError, OSError):
                            pass
                return True

            player = ENUMPROC(_cb)
            k32.EnumResourceNamesW.argtypes = [wintypes.HMODULE,
                                               ctypes.c_void_p,
                                               ENUMPROC, ctypes.c_void_p]
            k32.EnumResourceNamesW.restype = wintypes.BOOL
            k32.EnumResourceNamesW(mod, ctypes.c_void_p(14), player, None)
        except Exception:
            groups = []
        if not groups:
            groups = list(range(1, 33))
        for gname in groups:
            grp = read_res(gname, 14)
            if len(grp) < 6:
                continue
            _res, _typ, cnt = struct.unpack_from("<HHH", grp, 0)
            entries = []
            for i in range(min(cnt, 64)):
                o = 6 + i * 14
                if o + 14 > len(grp):
                    break
                w, h, _cc, _rs, _pl, bpp, nbytes, rid = struct.unpack_from(
                    "<BBBBHHIH", grp, o)
                block = read_res(rid, 3)
                if not block:
                    continue
                entries.append((w or 256, h or 256, bpp,
                                block[:nbytes] if nbytes else block))
            if entries:
                return entries
        return []
    finally:
        try:
            k32.FreeLibrary(mod)
        except Exception:
            pass


# ---------------------------------------------------------------- 对外

def _pick(entries: list[tuple[int, int, int, bytes]]):
    """按「接近 64px、位深高」挑一个候选，返回解码后的 (w, h, rgba)。"""
    if not entries:
        return None
    # 预排序：>=64 里越接近 64 越优先；没有 >=64 就取最大的
    big = [e for e in entries if max(e[0], e[1]) >= 64]
    if big:
        big.sort(key=lambda e: (abs(max(e[0], e[1]) - 64),
                                -e[2] if e[2] else 0))
        order = big + sorted([e for e in entries if max(e[0], e[1]) < 64],
                             key=lambda e: -max(e[0], e[1]))
    else:
        order = sorted(entries, key=lambda e: -max(e[0], e[1]))
    for w, h, _bpp, data in order:
        res = _decode_entry(data, w, h)
        if res is not None:
            return res
    return None


def icon_rgba(path: str | os.PathLike, out: int = TARGET):
    """读 .exe/.dll/.ico 的最佳图标 → (out, out, rgba64) 或 None。"""
    p = Path(path)
    try:
        if not p.is_file():
            return None
        low = p.suffix.lower()
        if low == ".ico":
            entries = _ico_entries(p.read_bytes())
        elif low in (".exe", ".dll", ".icl"):
            entries = _pe_icon_entries(str(p))
        elif low == ".png":
            img = _png_decode(p.read_bytes())
            if img is None:
                return None
            return img[0], img[1], _resize_rgba(img[2], img[0], img[1], out)
        else:
            return None
        best = _pick(entries)
        if best is None:
            return None
        w, h, rgba = best
        return out, out, _resize_rgba(rgba, w, h, out)
    except Exception:  # noqa: BLE001
        return None


def icon_png(path: str | os.PathLike, out: int = TARGET) -> bytes | None:
    """读图标并编码成 PNG 字节；失败返回 None。"""
    res = icon_rgba(path, out)
    if res is None:
        return None
    w, h, rgba = res
    return _png_encode(w, h, rgba)


def icon_cache_dir() -> Path:
    base = (os.environ.get("LOCALAPPDATA")
            or str(Path.home() / "AppData" / "Local"))
    return Path(base) / "EdgeCat" / "icon_cache"


def cached_exe_icon(exe_path: str | os.PathLike,
                    cache_dir: str | os.PathLike | None = None) -> Path | None:
    """取 exe 的 64px 图标 PNG 路径（命中缓存直接复用）。失败返回 None。"""
    try:
        p = Path(exe_path)
        if not p.is_file():
            return None
        st = p.stat()
        key = hashlib.md5(
            f"{os.path.abspath(str(p)).lower()}|{st.st_size}|{int(st.st_mtime)}"
            .encode("utf-8")).hexdigest()[:16]
        cdir = Path(cache_dir) if cache_dir is not None else icon_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        dst = cdir / f"{key}.png"
        if dst.is_file() and dst.stat().st_size > 64:
            return dst
        data = icon_png(p)
        if not data:
            return None
        dst.write_bytes(data)
        return dst
    except Exception:  # noqa: BLE001
        return None
