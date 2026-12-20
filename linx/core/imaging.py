"""本地图片 → 内嵌图片报文载荷。

★ 两种载荷，别混（§2.25 / §2.41 / §2.160）：

==================  ==========================================================
单聊 ``send_image``  JPEG（:func:`encode_jpeg`）。§2.25 真机：发给虚机原版，
                      它单聊窗里直接把图画出来了 —— 这条路别动。
群聊 ``send_group_image``  原版自家的 ``LZW!`` 压缩 DIB（:func:`encode_lzw`）。
                      v165 真机 byte diff：原版自己发群图是 43573 字节
                      ``LZW!``（183×231），我们发的是 5007 字节 JPEG，
                      原版群窗只画一枚绿色小图片图标、不画本体。
==================  ==========================================================

旧注释写「飞秋内嵌图片只认 JPEG」是错的：§2.25 抓到的 ``ff d8 ff e0`` 是
**我们发出去**的回显，原版自己发的一直是 ``LZW!`` 压缩 DIB（§2.41）。

实现用 Qt 的 `QImage`：它**不需要** QApplication 实例就能读写图片
（离屏测试和命令行也能用）。整个模块**惰性导入** Qt，这样纯协议/单元测试
不必拉起 GUI 依赖也能跑。
"""

from __future__ import annotations

import logging
import os
import struct
import threading
from typing import Optional

from ..protocol import lzw_image

log = logging.getLogger("linx.core.imaging")

#: 输出质量。原版那张 1366×768 截图是 328907 字节 ≈ 0.31 bpp，接近 q=80。
DEFAULT_QUALITY = 80

_JPEG_MAGIC = b"\xff\xd8\xff"

#: 每块载荷字节数（与 ``protocol.inline_image.CHUNK_SIZE`` 同值，按 512 算）。
CHUNK_BYTES = 512

#: 单聊内嵌图**最多发多少块**（500 × 512B ≈ 256KB）—— 第二道闸。
MAX_INLINE_CHUNKS = 500

#: ★★ 单聊长边上限 = **1280**（1.9.30 / §2.171）。
#:
#: 真机事实（2026-11-22，用户原话）：
#:
#: ============  ======================  ==========================
#: 通道            规模                    原版反应
#: ============  ======================  ==========================
#: 单聊 1600 长边  ~40~150 块             正常（1.9.20~1.9.28）
#: 单聊 1920 长边  ~150 块                 **闪退**
#: 群图 1920       799 块 / 409KB          显示，但**自己缩成 1280×720**
#: ============  ======================  ==========================
#:
#: 所以单聊崩的**不是块数，是长边像素**（1600 过、1920 崩）；而群图那条路原版
#: 自己就认 1280 宽。用户最后拍板：「**单聊也把超过 1280×720 的图片转成这个
#: 大小再发出去吧**」—— 两条通道统一 1280，既不会再打崩对端，也和原版群图的
#: 实际分辨率一致（不再"我们发 1920、对端缩 1280"这种白传）。
#:
#: ⚠ 1600 只是"没崩过"，不是"安全上限"。别因为"1600 也没事"就把它调回去。
JPEG_MAX_SIDE = 1280

#: 单聊超限时逐级尝试的长边（**只列比上限小的档**，上限本身由代码补在最前面）。
#: ★ 1.9.56（§2.210）：补了 1920/1600/1280 三档 —— 群图长边放到 2560 之后，
#: 原来的阶梯（1024/800/640）跳得太狠：2560 一旦超块数就直接掉到 1024。
#: 单聊（max_side=1280）会把这些档过滤掉，行为不变。
_JPEG_SIDE_LADDER = (1920, 1600, 1280, 1024, 800, 640)

#: 群图 LZW 长边上限 = **1280**。
#:
#: ★★ 1.9.30（§2.171）定案依据是**原版自己的行为**，不是我们的猜测：
#:   1.9.29 发了一张 1920×1080 的群图（409KB / 799 块），原版**正常显示**，
#:   但显示出来的是 **1280×720** —— 原版收到后自己等比缩到了 1280 宽。
#:
#:   也就是说：群图通道的实际分辨率就是 1280，发更大的图只会
#:   ①多传几百 KB、②多几百个分块、③多花一两秒编码，最后被对端缩回去。
#:   所以直接按 1280 发，用户看到的图与原版发图的效果一致（1.9.20 的 1200
#:   略小一点，这版补到 1280）。
#:
#: ⚠ 编码耗时仍是硬约束：纯 Python LZW + 全量 verify 实测 1200→0.7s /
#:   1920→1.8s，而且**同步**跑（点发送就卡住）。1280 约 0.8s。
LZW_MAX_SIDE = 1280

#: 群图**最多发多少块**（512B/块）。
#:
#: ★★ 1.9.53（§2.206）：**2800 → 200**，因为拿到了原版崩溃的 dump。
#:
#:   dump 里的调用栈（`feiq.exe.2360.dmp`，c0000374 堆损坏）：
#:
#:       0x00864193  GlobalFree(hMem)          ← 堆校验在这里失败
#:       0x006b95e4  在一个**按 0x2050 步长**遍历的表里，逐项释放 entry+0x10
#:                   （那些 buffer 是同一函数 0x6b8e1b 处 GlobalAlloc 出来的）
#:
#:   也就是说原版收到群图后会**为若干条数据报建表项**（每项带一个 GlobalAlloc
#:   缓冲区），收完后整表释放；表被撑爆/写坏时，在释放那一刻报 c0000374。
#:
#:   实测边界：**222 块不崩**（12-01 23:15，图正常显示）；
#:   **445 块崩**（12-02 23:06）、**519 块崩**（12-02 23:29）。
#:   所以先把上限压回 200（低于唯一已知安全的 222），大图会小一截 ——
#:   这比把对端打崩强。确认表容量后再放开；临时试验可用环境变量
#:   ``LINX_GRPIMG_MAX_CHUNKS=300`` 之类二分。
#:
#:   （1.9.52 曾把上限提到 2800 并补齐载荷到整块，仍然崩 —— 说明问题不是
#:     "最后一块短"，而是**块数**本身。）
GROUP_MAX_CHUNKS = 2600

#: 群图长边上限 = **2560**（我们自己的画质上限，比单聊的 1280 宽一倍）。
#:
#: ★★ 1.9.56（§2.210）：原版发群图**完全不缩**（实测 2551×1438 / 1264197 字节 /
#:   2470 块，JSON 走单播、2ms 一块），而 1.9.55 把发送形状全对齐之后**不崩了**
#:   ⇒ 画质可以放开。单聊那条 1280 有 §2.171 的"1920 打崩原版"血债，保持不动；
#:   群图这条现在有实测撑腰，按 2560 走（再大就靠块数上限兜）。
GROUP_MAX_SIDE = 2560

#: 群图降级阶梯（**绝对长边**，从大到小；上限本身由代码补在最前面）。
#:
#: ★★ 1.9.42（§2.193）：以前这里只有 ``(1024, 800, 640)``，而且**只在"原图比
#:   档位大"时才降**（``over = max(w,h) > side``）。两个条件合起来有个洞：
#:   **小于 640 但内容很"杂"的图，一档都不会降**，四个档位编出来是同一份字节，
#:   块数一模一样（实测 185×419 的照片四个档位都是 554 块），然后被"压缩后仍
#:   超限"拒发 —— 用户看到的是"爆了好几次错发送不了"，日志里四行块数纹丝不动。
#:
#:   LZW 对**照片类**数据是**膨胀**的（554 块 = 283KB，而原始 DIB 才 232KB），
#:   所以小图完全可能超块数。阶梯必须能降到**比原图还小**，才算真的在降。
_LZW_SIDE_LADDER = (1024, 800, 640, 512, 400, 320, 256, 192, 128, 96)


def _jpeg_bytes(image, quality: int) -> Optional[bytes]:  # noqa: ANN001
    """``QImage`` → JPEG 字节（失败返回 ``None``）。"""
    from PySide6.QtCore import QBuffer, QIODevice

    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    try:
        if not image.save(buf, "JPEG", quality):
            return None
        data = bytes(buf.data())
    finally:
        buf.close()
    return data if data[:3] == _JPEG_MAGIC else None


def _blocks(data: bytes) -> int:
    """这份载荷会被切成多少块（给日志用，按 512 字节）。"""
    return (len(data) + CHUNK_BYTES - 1) // CHUNK_BYTES


def _encode_jpeg_uncached(
    path: str, quality: int = DEFAULT_QUALITY,
    max_chunks: int = MAX_INLINE_CHUNKS,
    max_side: int = JPEG_MAX_SIDE,
) -> Optional[bytes]:
    """读文件并返回 JPEG 字节；失败返回 ``None``（调用方应回退到文件通道）。

    已经是 JPEG 的文件，**只要不过大就原样返回**，不重新编码 —— 重新编码只会
    掉画质，而原版发图也是把原始 JPEG 直接切开传的。

    ★★ 1.9.30（§2.171）两条硬闸，都是真机打崩原版换来的：

    1. **长边 ≤ :data:`JPEG_MAX_SIDE`（1280）**。1.9.29 完全放开尺寸，用户发
       1920 的图**原版单聊窗闪退**；而同一版发的群图 1920 原版正常显示（它自己
       缩成 1280×720）⇒ 单聊崩的是**像素尺寸**，而且两条通道的实际分辨率都是
       1280。用户最后拍板：单聊也统一转到 1280×720 再发。
    2. **块数 ≤ ``max_chunks``**（500 块 ≈ 256KB）。第二道闸，挡住
       "尺寸不大但压不动"的照片。

    超限先按长边降级（1280→1024→800→640），再看块数；降完仍超就照发
    （单聊最坏是对方收不全，不会崩）。
    """
    try:
        with open(path, "rb") as fp:
            raw = fp.read()
    except OSError:
        return None

    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage
    except Exception:  # pragma: no cover - 没装 Qt 时走回退路径
        return None

    image = QImage(path)
    if image.isNull():
        return None
    width, height = image.width(), image.height()
    limit = max_chunks * CHUNK_BYTES
    too_wide = max(width, height) > max_side
    is_jpeg = raw[:3] == _JPEG_MAGIC

    if is_jpeg and not too_wide and _blocks(raw) <= max_chunks:
        # 大多数情况：原样切，一字节不动（§2.25）
        return raw
    if is_jpeg:
        # 以前这里**无条件原样返回**，只记一条日志 —— 1.9.30 起必须降级：
        # 长边超 1600 的 JPEG 正是把原版单聊打崩的那一类。
        log.info(
            "%s 是 JPEG 但 %d×%d / %d 块超出安全范围（≤%d 像素、≤%d 块），重新编码降级",
            os.path.basename(path), width, height, _blocks(raw),
            JPEG_MAX_SIDE, max_chunks,
        )

    # 从硬上限开始逐级降：第一个同时满足"尺寸 ≤ 上限"和"块数 ≤ 上限"的就用它。
    ladder = [max_side] + [s for s in _JPEG_SIDE_LADDER if s < max_side]
    data: Optional[bytes] = None
    last_w, last_h = width, height
    for side in ladder:
        picture = image
        if max(width, height) > side:
            picture = image.scaled(
                side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
        candidate = _jpeg_bytes(picture, quality)
        if candidate is None:
            continue
        data = candidate
        last_w, last_h = picture.width(), picture.height()
        if len(candidate) <= limit:
            if picture.width() != width:
                log.info(
                    "单聊图按长边 %d 发送：%d×%d → %d×%d，%d 字节 / %d 块"
                    "（上限 %d 像素 / %d 块）",
                    side, width, height, picture.width(), picture.height(),
                    len(candidate), _blocks(candidate),
                    JPEG_MAX_SIDE, max_chunks,
                )
            return candidate
    if data is None:
        return None
    log.warning(
        "%s 降到最小档 %d×%d 仍是 %d 块（上限 %d），照发 —— 对端可能收不全",
        os.path.basename(path), last_w, last_h, _blocks(data), max_chunks,
    )
    return data


#: 同一张图多人发送时只压一次（按 路径+mtime+大小+参数 命中，留最近 8 张）。
_JPEG_CACHE: dict[tuple, bytes] = {}
_JPEG_CACHE_MAX = 8
_JPEG_CACHE_LOCK = threading.Lock()


def encode_jpeg(
    path: str, quality: int = DEFAULT_QUALITY,
    max_chunks: int = MAX_INLINE_CHUNKS,
    max_side: int = JPEG_MAX_SIDE,
) -> Optional[bytes]:
    """带缓存的 :func:`_encode_jpeg_uncached`：多人对话发同一张图不重复编码。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (
        os.path.abspath(path), st.st_mtime_ns, st.st_size,
        quality, max_chunks, max_side,
    )
    with _JPEG_CACHE_LOCK:
        hit = _JPEG_CACHE.get(key)
    if hit is not None:
        return hit
    data = _encode_jpeg_uncached(
        path, quality=quality, max_chunks=max_chunks, max_side=max_side
    )
    if data is not None:
        with _JPEG_CACHE_LOCK:
            while len(_JPEG_CACHE) >= _JPEG_CACHE_MAX:
                _JPEG_CACHE.pop(next(iter(_JPEG_CACHE)))
            _JPEG_CACHE[key] = data
    return data


def looks_like_jpeg(data: bytes) -> bool:
    return data[:3] == _JPEG_MAGIC


def jpeg_name_for(path: str) -> str:
    """给**单聊**内嵌图片起个显示名（载荷是 JPEG，扩展名跟着走）。"""
    base = os.path.basename(path) or "图片"
    return os.path.splitext(base)[0] + ".jpg"


#: 群图 ``LZW!`` 载荷的显示名后缀。落盘展示走 ``local_path`` 的原图，
#: 这里只是报文里那条消息的名字。
LZW_SUFFIX = ".bmp"


def lzw_name_for(path: str) -> str:
    base = os.path.basename(path) or "图片"
    return os.path.splitext(base)[0] + LZW_SUFFIX


def _lzw_bytes(image) -> Optional[bytes]:  # noqa: ANN001
    """``QImage`` → 裸 DIB → 飞秋 ``LZW!`` 字节（``verify`` 不过返回 ``None``）。"""
    from PySide6.QtGui import QImage

    # Format_RGB888 每行天然 4 字节对齐，rgbSwapped 把 RGB 换成 DIB 的 BGR
    image = image.convertToFormat(QImage.Format_RGB888).rgbSwapped()
    width, height = image.width(), image.height()
    stride = image.bytesPerLine()
    src = bytes(image.constBits())
    # DIB 正高 = 自下而上：把 Qt 自上而下的行倒过来
    rows = [
        src[(height - 1 - y) * stride: (height - y) * stride]
        for y in range(height)
    ]
    pixels = b"".join(rows)
    dib = struct.pack(
        "<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels),
        0, 0, 0, 0,
    ) + pixels
    try:
        blob = lzw_image.compress(dib)
    except lzw_image.LzwError:
        return None
    return blob if lzw_image.verify(blob) else None


def encode_lzw(
    path: str, max_side: int = LZW_MAX_SIDE,
    max_chunks: int = MAX_INLINE_CHUNKS,
) -> Optional[bytes]:
    """本地图片 → 24bpp 自下而上裸 DIB → 飞秋 ``LZW!`` 压缩字节。

    ★ v165 真机 byte diff 后新增（§2.160）：**只给群图用**，单聊仍是 JPEG。
    报文形状、分块头恒定字段一律不动 —— v165 的两段式已验证不会把原版
    打崩，这里换的只是 ``0xC0`` 载荷的字节。

    DIB 规格照抄真机样本 ``linx-378a13f7-164501.img`` 解出来的头：
    40 字节 ``BITMAPINFOHEADER``、``biBitCount=24``、``biCompression=0``、
    正高（自下而上）、每行 4 字节对齐、``biSizeImage`` = 像素字节数。

    ★ 安全闸：压完必须用本仓从 ``feiq.exe 0x368670`` 抄出来的解码器
    :func:`linx.protocol.lzw_image.verify` 复核。过不了就返回 ``None``，
    调用方如实报错，**绝不**把没验过的私有码流发给对端。

    ★ 1.9.29（§2.169）：``max_side`` 曾从 1200 提到 1920，为的是"1080p 群图别被
    缩"。**1.9.30（§2.171）回滚到 1200** —— 1920 的群图是 409KB / **799 块**，
    发给原版直接把它打**闪退**。而我们对群通道验证过的规模只有几十块（§2.160）。
    宁可图小一点，也不能把对端打崩。

    ``max_chunks`` 默认是群图专用的 :data:`GROUP_MAX_CHUNKS`（350 块，比单聊严）。
    降到最小档还超限就返回 ``None`` —— 让调用方**如实报错不发送**。
    """
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage
    except Exception:  # pragma: no cover - 没装 Qt 时走回退路径
        return None

    image = QImage(path)
    if image.isNull():
        return None

    limit = max_chunks * CHUNK_BYTES
    # 起点：不超过上限；之后逐级往下降 —— **必须允许降到比原图更小**
    # （照片类 LZW 会膨胀，小图也会超块数，见 _LZW_SIDE_LADDER 的注释）。
    longest = max(image.width(), image.height())
    sides = [min(longest, max_side)]
    sides += [s for s in _LZW_SIDE_LADDER if s < sides[0]]

    for side in sides:
        if side < longest:
            # 纯 Python 的 LZW 是按字节压的，整屏 24bpp DIB 有 6MB 以上；
            # 限长边同时压住编码耗时和 UDP 分块数。
            picture = image.scaled(
                side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
        else:
            picture = image
        blob = _lzw_bytes(picture)
        if blob is None:
            return None
        if len(blob) <= limit:
            if picture.width() != image.width() or picture.height() != image.height():
                log.info(
                    "群图按长边 %d 转 LZW：%d 字节 / %d 块（%d×%d → %d×%d，上限 %d 块）",
                    side, len(blob), _blocks(blob),
                    image.width(), image.height(),
                    picture.width(), picture.height(), max_chunks,
                )
            else:
                log.debug(
                    "群图原尺寸转 LZW：%d 字节 / %d 块（%d×%d）",
                    len(blob), _blocks(blob), picture.width(), picture.height(),
                )
            return blob
        log.info(
            "群图按长边 %d 是 %d 块（上限 %d），继续往下降…",
            side, _blocks(blob), max_chunks,
        )
    # ★ 这里**不再"照发"**：群图超限发出去会把原版打崩（§2.171 的血债）。
    #   如实返回 None，由引擎提示用户先裁剪/压缩 —— 发不出去比把人打崩好。
    log.warning(
        "群图压到最小档仍超过 %d 块，放弃发送（发出去会打崩对端，§2.171）",
        max_chunks,
    )
    return None

