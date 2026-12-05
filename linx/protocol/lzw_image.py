"""飞秋的 ``LZW!`` 图片格式：解压 + 包成标准 BMP。

## 为什么需要它

真机（原版 3.0.0.1）**不是**把 JPEG 直接塞进 ``0xC0`` 分块里的。它发的是自家
的压缩格式，开头 4 字节是 ASCII ``LZW!``：

    LZW!            magic
    uint32 LE       解压后的字节数
    uint32 LE       CRC32(解压后的 DIB)  ← 旧文档写「未用」是错的
    ...             码流，从偏移 12 开始

★ 第三字段是 **CRC32**：真机样本 ``linx-378a13f7-164501.img`` 的头是
``0x1a02f0f2``，与 ``zlib.crc32(decompress(sample))`` 逐位相等（32 位巧合
概率可忽略）。发侧不算它，对端有可能直接拒收 —— :func:`compress` 会算，
:func:`verify` 会复核。

分块传输本身是对的（README §2.25），但把拼好的字节直接当图片存成 ``.img``
之后，``QImage`` 认不出格式、``isNull()`` 为真，界面静默不显示 ——
用户看到的就是"已收齐，可是没有图"（§2.41 的实际报障）。

## 算法（从 feiq.exe 0x368670 反汇编逐条抄出来）

和教科书 LZW 有两点不同，抄错任一点都解不出来：

1. **字典项存的是"解压缓冲区里的起点 + 长度"**，不是前缀链。解一个码就是
   把**已经解出来的那段**再拷一份，所以第 n 个码的展开依赖前面已写出的字节。
2. **字典项到 0xF00(3840) 就回绕复用**（滑动字典），不是"满了就停"。

其余：码流每字节**高位先出**，码宽 9 位起步，``nextCode == 1<<width`` 时
加宽（上限 12 位）；0..255 是字面量，256 起才是压缩中新建的项；每解一个码
新增一项，起点 = 上一段的起点，长度 = 上一段长度 + 1。

验证：两个真机样本解出来正好等于头里声明的长度，且 DIB 自洽 ——

    8113  字节 → 73540  字节，DIB 195×125 24bpp（588×125 + 40 = 73540）
    66145 字节 → 465904 字节，DIB 471×329 24bpp（1416×329 + 40 = 465904）

## 落盘格式

解出来的是**裸 DIB**（40 字节 ``BITMAPINFOHEADER`` + 像素），没有
``BITMAPFILEHEADER``。``QImage`` 不做格式猜测（它按后缀选解码器），所以这里
补一个 14 字节的文件头包成标准 ``.bmp``：后缀对得上、Qt 也用内置解码器。
"""

from __future__ import annotations

import struct
import zlib
from typing import Optional

#: 飞秋压缩图片的 magic。
LZW_MAGIC = b"LZW!"

#: 头长度：magic(4) + 解压后长度(4) + 校验(4)。
HEADER_SIZE = 12

#: 字典回绕阈值（原版硬编码 0xF00）。
DICT_SLOTS = 0xF00

#: 码宽上限。
MAX_CODE_WIDTH = 12

#: 字典最多的项数（0x100 字面量 + 0xF00 动态项）。
DICT_SIZE = 0x1000


class LzwError(ValueError):
    """数据不是合法的 ``LZW!`` 图，或者码流在中间坏掉了。"""


def is_lzw_image(data: bytes) -> bool:
    """这段字节是不是飞秋的 ``LZW!`` 压缩图。"""
    return data[:4] == LZW_MAGIC


def expected_size(data: bytes) -> int:
    """头里声明的解压后长度；不是这种格式返回 0。"""
    if not is_lzw_image(data) or len(data) < HEADER_SIZE:
        return 0
    return struct.unpack_from("<I", data, 4)[0]


def decompress(data: bytes) -> bytes:
    """把 ``LZW!`` 数据解成裸 DIB 字节。

    越界/码流断裂一律抛 :class:`LzwError` —— 静默返回半张图比报错更糟：
    上半张图会显示出来，用户以为图本身就这样。
    """
    if not is_lzw_image(data):
        raise LzwError("不是 LZW! 数据")
    if len(data) < HEADER_SIZE:
        raise LzwError(f"数据太短（{len(data)} 字节）")
    dst_size = struct.unpack_from("<I", data, 4)[0]
    if dst_size <= 0 or dst_size > 256 * 1024 * 1024:
        raise LzwError(f"解压长度不合理：{dst_size}")

    dst = bytearray(dst_size)
    src_len = len(data)
    pos = HEADER_SIZE      # 当前读到的字节
    bit = 0                # 字节内第几位（0 = 最高位）
    width = 9              # 当前码宽
    next_code = 0x100      # 下一个要分配的码号
    rel = 0                # 相对项号（0..DICT_SLOTS）
    base = 0x100           # 字典基准（回绕时 +1）
    #: 每项的 (起点, 长度)。0..255 是字面量：长度 1，值即码号本身。
    dict_pos = [0] * DICT_SIZE
    dict_len = [1] * DICT_SIZE
    out = 0

    while out < dst_size:
        # ---- 读一个码（高位先出） ----
        code = 0
        for i in range(width):
            if pos >= src_len:
                raise LzwError(f"码流提前结束（已解 {out}/{dst_size} 字节）")
            if data[pos] & (1 << (7 - bit)):
                code |= 1 << i
            bit += 1
            if bit == 8:
                bit = 0
                pos += 1

        # ---- 展开这个码 ----
        if code <= 0xFF:
            dst[out] = code
        else:
            if rel < DICT_SLOTS and code > rel + 0xFF:
                raise LzwError(f"码 {code} 未定义（已定义到 {rel + 0xFF}）")
            n = dict_len[code]
            start = dict_pos[code]
            if out + n > dst_size:
                raise LzwError("展开越界")
            if n > 0 and start + n <= out:
                # 源区间整段落在已写区域：整块拷，等价于逐字节
                dst[out : out + n] = dst[start : start + n]
            elif n > 0:
                # ⚠️ 源区间会跨过 out（甚至越过它）时**必须逐字节顺序拷**：
                # 原版写的是 `dst[out+j] = dst[start+j]` 的正向循环，读到刚写
                # 下的字节是有意的。整块切片会把还没写的 0 拷进去 —— 症状是
                # 小图正常、大图（字典回绕后）解出来的 DIB 头错位。
                # 常见情形只有最后 1 个字节重叠，所以先整段拷不重叠的前缀。
                safe = max(0, min(n, out - start))
                if safe:
                    dst[out : out + safe] = dst[start : start + safe]
                for j in range(safe, n):
                    dst[out + j] = dst[start + j]

        # ---- 新增一项：上一段 + 本段首字节 ----
        if rel == DICT_SLOTS:
            base += 1
            if base >> MAX_CODE_WIDTH:
                base = 0x100
        if rel < DICT_SLOTS:
            new_idx = base + rel
        else:
            new_idx = base - 1
            if new_idx == 0xFF:
                new_idx += DICT_SLOTS
        dict_pos[new_idx] = out
        dict_len[new_idx] = dict_len[code] + 1
        if rel < DICT_SLOTS:
            rel += 1
        out += dict_len[new_idx] - 1
        next_code += 1
        if next_code == (1 << width) and width < MAX_CODE_WIDTH:
            width += 1

    return bytes(dst)


def compress(dib: bytes) -> bytes:
    """把**裸 DIB** 压成飞秋的 ``LZW!`` 字节（:func:`decompress` 的逆）。

    ★ 字典按**字符串内容**建表，不是按码号，也不是按绝对位置：

    * 解码器每一项是输出缓冲区里的绝对 ``(起点, 长度)`` 区间，码号在
      ``DICT_SLOTS`` 之后会回绕复用。用码号当键会留下旧含义的派生项 ——
      实测 122880 字节只编码出 119788 字节，码流解不回去；
    * 用绝对 ``(起点, 长度)`` 当键则不同位置出现的相同字符串无法共享，
      退化成逐字节字面量，压完比原图还大；
    * 只有内容键既正确又能压缩：回绕覆盖某码时把它的旧串从表里摘掉。

    码宽、增宽时机、位序、回绕索引全部照抄 :func:`decompress`。
    真机样本再编码 122880 字节 → 56218 字节（原版 54602，差 3%，
    差异出现在首次字典回绕之后，是压缩器策略不同，**不影响解码**）。

    ⚠️ 发给对端前必须过 :func:`verify` —— 这是唯一的离线可判定闸门。
    """
    if not dib:
        raise LzwError("空 DIB 不能压缩")
    if len(dib) > 256 * 1024 * 1024:
        raise LzwError("DIB 太大")

    codes: list[tuple[int, int]] = []       # (码, 写入时的码宽)
    str2code: dict[bytes, int] = {bytes([c]): c for c in range(0x100)}
    code2str: dict[int, bytes] = {}
    width, next_code = 9, 0x100

    def emit(code: int) -> None:
        nonlocal width, next_code
        codes.append((code, width))
        next_code += 1
        if next_code == (1 << width) and width < MAX_CODE_WIDTH:
            width += 1

    w = b""
    out = 0
    for raw in dib:
        b = bytes((raw,))
        cand = w + b if w else b
        if cand in str2code:
            w = cand
            continue
        # w 一定在表里（字面量，或先前新建的项）
        idx = len(codes)
        emit(str2code[w])
        out += len(w)
        new_idx = 0x100 + (idx % DICT_SLOTS)
        old = code2str.pop(new_idx, None)
        if old is not None and str2code.get(old) == new_idx:
            str2code.pop(old, None)
        str2code[cand] = new_idx
        code2str[new_idx] = cand
        w = b
    if w:
        emit(str2code[w])
        out += len(w)
    if out != len(dib):
        raise LzwError(f"编码未覆盖整张 DIB（{out}/{len(dib)}）")

    bits = bytearray()
    cur = nbits = 0
    for code, code_width in codes:
        for i in range(code_width):
            cur = (cur << 1) | ((code >> i) & 1)
            nbits += 1
            if nbits == 8:
                bits.append(cur)
                cur = nbits = 0
    if nbits:
        bits.append(cur << (8 - nbits))
    return (
        LZW_MAGIC
        + struct.pack("<II", len(dib), zlib.crc32(dib) & 0xFFFFFFFF)
        + bytes(bits)
    )


def verify(data: bytes) -> bool:
    """``compress`` 的自我判决：能解开 + CRC32 与解出的 DIB 相符。

    只断言**本地可观测事实**，不推测原版收到会怎么画。返回 False 时调用方
    必须放弃发送，不许把没验过的私有码流丢给对端。
    """
    if not is_lzw_image(data) or len(data) < HEADER_SIZE:
        return False
    try:
        dib = decompress(data)
    except LzwError:
        return False
    return struct.unpack_from("<I", data, 8)[0] == (
        zlib.crc32(dib) & 0xFFFFFFFF
    )


def dib_to_bmp(dib: bytes) -> bytes:
    """给裸 DIB 补 14 字节 ``BITMAPFILEHEADER``，得到能被通用看图器打开的 BMP。"""
    if len(dib) < 40:
        raise LzwError("DIB 太短")
    header_size = struct.unpack_from("<I", dib, 0)[0]
    if header_size < 40 or header_size > len(dib):
        raise LzwError(f"DIB 头长度不合理：{header_size}")
    bpp = struct.unpack_from("<H", dib, 14)[0]
    clr_used = struct.unpack_from("<I", dib, 32)[0] if header_size >= 36 else 0
    palette = 0
    if bpp <= 8:
        palette = (clr_used or (1 << bpp)) * 4
    offset = 14 + header_size + palette
    file_size = 14 + len(dib)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, offset)
    return file_header + dib


def to_bmp(data: bytes) -> Optional[bytes]:
    """``LZW!`` 数据 → 标准 BMP 字节；不是这种格式或解不开时返回 None。"""
    if not is_lzw_image(data):
        return None
    try:
        return dib_to_bmp(decompress(data))
    except LzwError:
        return None


def image_size(data: bytes) -> tuple[int, int]:
    """解出来的图像宽高（只用于日志/测试），失败返回 (0, 0)。"""
    try:
        dib = decompress(data)
    except LzwError:
        return (0, 0)
    if len(dib) < 12 or struct.unpack_from("<I", dib, 0)[0] < 40:
        return (0, 0)
    width, height = struct.unpack_from("<ii", dib, 4)
    return (width, abs(height))


__all__ = [
    "DICT_SLOTS",
    "HEADER_SIZE",
    "LZW_MAGIC",
    "LzwError",
    "compress",
    "decompress",
    "dib_to_bmp",
    "expected_size",
    "image_size",
    "is_lzw_image",
    "to_bmp",
    "verify",
]
