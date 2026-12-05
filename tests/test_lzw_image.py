"""飞秋 ``LZW!`` 图片格式的回归测试（README §2.41）。

无 Qt 也应当能跑：解码和 BMP 包装都在协议层，不依赖 PySide6。
真机样本存在时（``tests/fixtures/linx-*.img``，或本机
``Desktop/images/linx-*.img``）会额外校验真实数据 ——
那是唯一能证明"算法照抄对了"的证据，缺了就只能靠自造码流。
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.protocol import inline_image, lzw_image  # noqa: E402
from linx.protocol.lzw_image import LzwError  # noqa: E402

#: 本机真机样本（原版飞秋 3.0.0.1 → 复刻版，2026-10-18 收下的两张截图）。
#: 文件不在就跳过，不让 CI/别的机器上红。
#: 已知的真机样本：文件名 -> (头里声明的 DIB 字节数, (宽, 高))。
#:
#: 2026-11-08 用虚机里的原版重新抓了一张（原来那两张随系统重装丢了）：
#: 文件 54602 字节的 ``LZW!`` 压缩图，解开是 246×166 的 DIB（122880 字节），
#: 画的是飞秋底排工具栏 + 桌面壁纸一角。
#: ⚠️ 元组第一项是 ``expected_size()`` 的值（**解压后**的 DIB 长度），不是文件长度 ——
#: 老的那两张样本当年是把解压后的裸 DIB 存成 ``.img``，两者恰好相等，别被误导。
#: 查找顺序 = 工程内 fixture（随代码走）→ 桌面抓图目录（历史上抓包放那儿）。
_KNOWN_SAMPLES = {
    "linx-378a13f7-164501.img": (122880, (246, 166)),
}


def _real_samples() -> list[tuple[str, int, tuple[int, int]]]:
    fixture_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
    desktop_dir = os.path.join(os.path.expanduser("~"), "Desktop", "images")
    out: list[tuple[str, int, tuple[int, int]]] = []
    for name, (size, dims) in _KNOWN_SAMPLES.items():
        for folder in (fixture_dir, desktop_dir):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                out.append((path, size, dims))
                break
    return out


REAL_SAMPLES = _real_samples()


def make_dib(width: int, height: int, bpp: int = 24) -> bytes:
    """造一个标准的 40 字节头 DIB（行对齐到 4 字节，与飞秋一致）。"""
    row = ((width * bpp // 8) + 3) // 4 * 4
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixels += bytes(((x * 17) % 256, (y * 23) % 256, 0x40))
        pixels += b"\x00" * (row - width * bpp // 8)
    header = struct.pack(
        "<IiiHHIIiiII", 40, width, height, 1, bpp, 0, len(pixels), 0, 0, 0, 0
    )
    return header + bytes(pixels)


def pack_codes(codes: list[int], start_width: int = 9) -> bytes:
    """按飞秋的打包规则把码流写出去：**每字节高位先出**，码内位序低位先出。

    码宽增长规则和解码器必须严格一致：``nextCode == 1<<width`` 时 +1。
    这样"自造码流 → 解码"才能闭环验证位序与增宽时机。
    """
    bits: list[int] = []
    width = start_width
    next_code = 0x100
    for code in codes:
        for i in range(width):
            bits.append((code >> i) & 1)
        next_code += 1
        if next_code == (1 << width) and width < 12:
            width += 1
    out = bytearray((len(bits) + 7) // 8)
    for index, value in enumerate(bits):
        if value:
            out[index >> 3] |= 1 << (7 - (index & 7))
    return bytes(out)


def make_lzw(dib: bytes, codes: list[int], check: int = 0xDEADBEEF) -> bytes:
    return b"LZW!" + struct.pack("<II", len(dib), check) + pack_codes(codes)


class TestLzwDetect(unittest.TestCase):
    def test_recognises_magic(self) -> None:
        self.assertTrue(lzw_image.is_lzw_image(b"LZW!" + b"\x00" * 16))
        self.assertFalse(lzw_image.is_lzw_image(b"\xff\xd8\xff\xe0"))
        self.assertEqual(lzw_image.expected_size(b"LZW!" + struct.pack("<II", 99, 0)), 99)
        self.assertEqual(lzw_image.expected_size(b"nope"), 0)

    def test_rejects_garbage(self) -> None:
        with self.assertRaises(LzwError):
            lzw_image.decompress(b"\xff\xd8\xff\xe0" + b"\x00" * 16)
        with self.assertRaises(LzwError):
            lzw_image.decompress(b"LZW!" + struct.pack("<II", 100, 0))


class TestLzwDecode(unittest.TestCase):
    def test_literal_only_roundtrip(self) -> None:
        """全是字面量的码流必须原样还原（验证位序 + 增宽时机）。"""
        dib = make_dib(20, 20)
        self.assertGreater(len(dib), 512, "用例前提：码数要跨过 9→10 位的增宽点")
        codes = list(dib)
        data = make_lzw(dib, codes)
        self.assertEqual(lzw_image.decompress(data), dib)

    def test_dictionary_reference(self) -> None:
        """显式引用字典项：'AB' + 256 + 256 应解成 'ABABAB'。"""
        codes = [0x41, 0x42, 0x100, 0x100]
        data = b"LZW!" + struct.pack("<II", 6, 0) + pack_codes(codes)
        self.assertEqual(lzw_image.decompress(data), b"ABABAB")

    def test_truncated_stream_raises(self) -> None:
        """码流断了要报错，不能返回半张图（半张图更难排查）。"""
        dib = make_dib(8, 8)
        data = make_lzw(dib, list(dib))
        with self.assertRaises(LzwError):
            lzw_image.decompress(data[: len(data) // 2])

    def test_bad_declared_size_raises(self) -> None:
        data = b"LZW!" + struct.pack("<II", 0, 0) + b"\x00" * 32
        with self.assertRaises(LzwError):
            lzw_image.decompress(data)


class TestDibToBmp(unittest.TestCase):
    def test_wraps_file_header(self) -> None:
        dib = make_dib(5, 3)
        bmp = lzw_image.dib_to_bmp(dib)
        self.assertEqual(bmp[:2], b"BM")
        size, _r1, _r2, offset = struct.unpack_from("<IHHI", bmp, 2)
        self.assertEqual(size, len(bmp))
        self.assertEqual(offset, 14 + 40)
        self.assertEqual(bmp[14:], dib, "DIB 部分要原样保留")

    def test_to_bmp_returns_none_for_other_formats(self) -> None:
        self.assertIsNone(lzw_image.to_bmp(b"\xff\xd8\xff\xe0jpeg"))

    def test_image_size_reads_dib_header(self) -> None:
        data = make_lzw(make_dib(12, 7), list(make_dib(12, 7)))
        self.assertEqual(lzw_image.image_size(data), (12, 7))


class TestInlineImageNormalize(unittest.TestCase):
    def test_lzw_becomes_bmp(self) -> None:
        dib = make_dib(9, 5)
        data = make_lzw(dib, list(dib))
        blob, note = inline_image.normalize_image(data)
        self.assertEqual(blob[:2], b"BM")
        self.assertIn("LZW", note)
        self.assertEqual(inline_image.guess_mime(blob), ".bmp")

    def test_jpeg_passes_through_untouched(self) -> None:
        jpeg = b"\xff\xd8\xff\xe0" + b"\x11" * 64
        blob, note = inline_image.normalize_image(jpeg)
        self.assertEqual(blob, jpeg)
        self.assertEqual(note, "")

    def test_save_image_uses_bmp_suffix(self) -> None:
        dib = make_dib(4, 4)
        data = make_lzw(dib, list(dib))
        with tempfile.TemporaryDirectory() as tmp:
            path = inline_image.save_image(data, tmp, name_hint="linx-abc")
            self.assertTrue(path.endswith(".bmp"), path)
            with open(path, "rb") as fp:
                self.assertEqual(fp.read(2), b"BM")

    def test_save_image_keeps_raw_bytes_when_decode_fails(self) -> None:
        """解不开也别丢数据：原样落盘，后缀仍是 .img。"""
        broken = b"LZW!" + struct.pack("<II", 4096, 0) + b"\x00" * 8
        with tempfile.TemporaryDirectory() as tmp:
            path = inline_image.save_image(broken, tmp)
            self.assertTrue(path.endswith(".img"), path)
            with open(path, "rb") as fp:
                self.assertEqual(fp.read(), broken)


class TestLzwEncode(unittest.TestCase):
    """1.9.20（§2.160）：补上 ``compress``，让发侧能说原版的原生格式。

    硬判据只有本地可观测事实：CRC32 对得上、码流能被本仓那份从
    ``feiq.exe 0x368670`` 抄出来的解码器逐字节解回、DIB 自洽。
    **不**在这里断言"原版收到一定会画出来" —— 那是推论，要真机判。
    """

    def test_compress_roundtrip_small(self) -> None:
        dib = make_dib(20, 20)
        blob = lzw_image.compress(dib)
        self.assertTrue(lzw_image.is_lzw_image(blob))
        self.assertEqual(lzw_image.expected_size(blob), len(dib))
        self.assertEqual(struct.unpack_from("<I", blob, 8)[0],
                         zlib.crc32(dib) & 0xFFFFFFFF,
                         "头第三字段必须是解压后 DIB 的 CRC32")
        self.assertTrue(lzw_image.verify(blob))
        self.assertEqual(lzw_image.decompress(blob), dib)

    def test_compress_roundtrip_crosses_dict_wrap(self) -> None:
        """码数必须越过 0xF00 回绕点，否则测的是"没回绕"那条简单路径。"""
        dib = bytes((i * 37 + (i >> 5)) & 0xFF for i in range(20000))
        blob = lzw_image.compress(dib)
        self.assertGreater(len(blob), 0xF00 * 9 // 8,
                           "用例前提：码数要跨过字典回绕")
        self.assertTrue(lzw_image.verify(blob))
        self.assertEqual(lzw_image.decompress(blob), dib)

    def test_verify_rejects_wrong_crc(self) -> None:
        blob = bytearray(lzw_image.compress(make_dib(8, 8)))
        blob[8] ^= 0xFF
        self.assertFalse(lzw_image.verify(bytes(blob)))

    def test_verify_rejects_non_lzw(self) -> None:
        self.assertFalse(lzw_image.verify(b"\xff\xd8\xff\xe0jpeg"))
        self.assertFalse(lzw_image.verify(b"LZW!"))

    def test_real_sample_reencodes_losslessly(self) -> None:
        """真机样本解开 → 再压 → 再解，必须逐字节回到同一张 DIB。"""
        if not REAL_SAMPLES:
            self.skipTest("本机没有真机样本，跳过")
        for path, _size, dims in REAL_SAMPLES:
            with open(path, "rb") as fp:
                original = fp.read()
            dib = lzw_image.decompress(original)
            blob = lzw_image.compress(dib)
            self.assertTrue(lzw_image.verify(blob), path)
            self.assertEqual(lzw_image.decompress(blob), dib, path)
            self.assertEqual(lzw_image.image_size(blob), dims, path)
            self.assertEqual(
                struct.unpack_from("<I", blob, 8)[0],
                struct.unpack_from("<I", original, 8)[0],
                "CRC 必须与真机样本头逐位一致",
            )


class TestRealFeishuSamples(unittest.TestCase):
    """真机样本：飞秋原版发来的 ``LZW!`` 截图。"""

    def test_samples_decode_to_declared_size(self) -> None:
        for path, size, dims in REAL_SAMPLES:
            if not os.path.exists(path):
                self.skipTest("本机没有真机样本，跳过")
            with open(path, "rb") as fp:
                data = fp.read()
            self.assertTrue(lzw_image.is_lzw_image(data), path)
            self.assertEqual(lzw_image.expected_size(data), size, path)
            dib = lzw_image.decompress(data)
            self.assertEqual(len(dib), size, "解出的字节数必须等于头里声明的长度")
            self.assertEqual(lzw_image.image_size(data), dims, path)
            bmp = lzw_image.dib_to_bmp(dib)
            self.assertEqual(bmp[:2], b"BM")


if __name__ == "__main__":
    unittest.main()
