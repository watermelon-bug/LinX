"""``linx.protocol.inline_image`` 的单元测试：飞秋私有分块图片协议。

样本全部来自**真机抓包**（README §2.25），包括那两个真实的头部字符串 ——
拿实测样本当夹具，比手写"看起来像"的样本可靠得多。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.protocol.inline_image import (  # noqa: E402
    CHUNK_SIZE,
    ImageAssembler,
    ImageHeader,
    guess_mime,
    make_ack,
    make_marker,
    parse_ack,
    save_image,
    split_image,
    split_marker,
)

#: 真机抓到的两个头部（同一张 1366×768 截图，总长 328907）
REAL_HEADERS = [
    "1fea7b37|328907|328192|643|642|512|0|2|0|00000000#",
    "1fea7b37|328907|328704|643|643|203|0|2|0|00000000#",
]

#: 只够判 magic 的最小 JPEG 头
JPEG_MAGIC = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01"


class TestImageHeader(unittest.TestCase):
    def test_parse_real_samples(self) -> None:
        first, last = (ImageHeader.parse(t) for t in REAL_HEADERS)
        self.assertIsNotNone(first)
        self.assertIsNotNone(last)
        assert first is not None and last is not None
        self.assertEqual(first.transfer_id, "1fea7b37")
        self.assertEqual(first.total, 328907)
        self.assertEqual(first.chunk_total, 643)
        # 偏移是**绝对偏移**，可以直接往总缓冲里填
        self.assertEqual(first.offset, 328192)
        self.assertEqual(first.chunk_size, 512)
        # 块序号是 1 基的，且与偏移自洽：offset / CHUNK_SIZE + 1
        self.assertEqual(first.chunk_index, first.offset // CHUNK_SIZE + 1)
        self.assertEqual(last.offset, 328704)
        self.assertEqual(last.chunk_index, last.offset // CHUNK_SIZE + 1)
        self.assertEqual(last.chunk_size, 203)
        # 总字节数 = 前面所有整块 + 最后一块
        self.assertEqual((643 - 1) * 512 + 203, first.total)

    def test_roundtrip(self) -> None:
        header = ImageHeader.parse(REAL_HEADERS[0])
        assert header is not None
        self.assertEqual(header.format(), REAL_HEADERS[0])

    def test_rejects_attachment_list(self) -> None:
        """§2.24 那四个变体为什么全灭：载荷塞的是附件清单，头部解析必须失败。"""
        self.assertIsNone(ImageHeader.parse("1:pic.png:2000:20\x07"))
        self.assertIsNone(ImageHeader.parse(""))
        self.assertIsNone(ImageHeader.parse("1fea7b37|328907|328192#"))

    def test_accepts_other_const_fields(self) -> None:
        """真机实测：原版发来的第 7 字段是 **1**，不是我们抓包样本里的 2。

        172.22.20.149（原版 3.0.0.1 虚机）实发：

            d9485e86|2100|0|5|1|512|0|1|0|00000000
            08c0dd6b|123848|0|242|1|512|0|1|0|00000000

        1.3.8 及以前写死 ``fields[6:9] == ("0","2","0")``，于是对端每一块都被
        判"头部无法解析"、整张图被静默丢弃 —— 用户只看到"收到消息"，图永远
        不出现。收端必须宽容：结构性字段（数量/整数）+ 传输号合法即可。
        """
        for text in (
            "d9485e86|2100|0|5|1|512|0|1|0|00000000#",
            "08c0dd6b|123848|0|242|1|512|0|1|0|00000000#",
        ):
            header = ImageHeader.parse(text)
            self.assertIsNotNone(header, f"应接受真机报文：{text}")
            assert header is not None
            self.assertEqual(header.transfer_id, text[:8])
            self.assertEqual(header.chunk_index, 1)

    def test_still_rejects_structurally_broken_headers(self) -> None:
        """宽容 ≠ 什么都收：结构不对的（含附件清单/缺字段/非整数）照样拒绝。"""
        for bad in (
            "1fea7b37|328907|0|643|1|512|x|2|0|00000000#",   # 恒定字段不是整数
            "1fea7b37|999999999|0|643|1|512|0|2|0|00000000#",  # 总长超上限
            "1fea7b37|328907|0|643|1|512|0|2|0#",            # 只有 9 段
            "|328907|0|643|1|512|0|2|0|00000000#",           # 传输号为空
            "zzzzzzzz|328907|0|643|1|512|0|2|0|00000000#",   # 传输号非十六进制
            "1fea7b37|0|0|643|1|512|0|2|0|00000000#",        # 总长为 0
        ):
            self.assertIsNone(ImageHeader.parse(bad), f"不该接受：{bad}")


class TestSplitImage(unittest.TestCase):
    def test_chunking_matches_original(self) -> None:
        data = bytes(328907)
        chunks = split_image(data, transfer_id="1fea7b37")
        self.assertEqual(len(chunks), 643)
        first = ImageHeader.parse(chunks[0][0])
        last = ImageHeader.parse(chunks[-1][0])
        assert first is not None and last is not None
        self.assertEqual((first.offset, first.chunk_size), (0, 512))
        self.assertEqual((last.offset, last.chunk_size), (328704, 203))
        self.assertEqual(len(chunks[0][1]), 512)
        self.assertEqual(len(chunks[-1][1]), 203)

    def test_empty_data_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            split_image(b"")


class TestImageAssembler(unittest.TestCase):
    def _chunks(self, data: bytes) -> list[tuple[str, bytes]]:
        return split_image(data, transfer_id="deadbeef")

    def test_out_of_order_with_duplicates(self) -> None:
        """原版每块发 3 遍、且 UDP 会乱序 —— 两种都要能扛。"""
        payload = JPEG_MAGIC + bytes(range(256)) * 9  # 2310 字节 = 5 块
        chunks = self._chunks(payload)
        asm = ImageAssembler()
        got = None
        for header_text, blob in reversed(chunks):
            header = ImageHeader.parse(header_text)
            assert header is not None
            for _ in range(3):  # 完全照原版的重复策略
                result = asm.feed("10.0.0.9", header, blob)
                if result is not None:
                    got = result
        self.assertEqual(got, payload)
        self.assertEqual(asm.pending(), 0, "收齐后不该再留着半成品")

    def test_incomplete_returns_none(self) -> None:
        payload = JPEG_MAGIC + b"\x00" * 5000
        chunks = self._chunks(payload)
        asm = ImageAssembler()
        header = ImageHeader.parse(chunks[0][0])
        assert header is not None
        self.assertIsNone(asm.feed("10.0.0.9", header, chunks[0][1]))
        self.assertEqual(asm.pending(), 1)
        self.assertEqual(asm.sweep(), 1)
        self.assertEqual(asm.pending(), 0)

    def test_rejects_out_of_range(self) -> None:
        """头部说总长 10 却送来 512 字节 —— 头部与载荷对不上，这包不能信。"""
        asm = ImageAssembler()
        header = ImageHeader(
            transfer_id="x", total=10, offset=0, chunk_total=1,
            chunk_index=1, chunk_size=512,
        )
        self.assertIsNone(asm.feed("10.0.0.9", header, b"\xff" * 512))
        self.assertEqual(asm.pending(), 0)

    def test_huge_header_does_not_allocate(self) -> None:
        """对端声明 1GB 总长：不建缓冲、不留半成品（原来会直接 bytearray(1GB)）。"""
        asm = ImageAssembler()
        header = ImageHeader(
            transfer_id="x", total=10**9, offset=0, chunk_total=1,
            chunk_index=1, chunk_size=512,
        )
        self.assertIsNone(asm.feed("10.0.0.9", header, b"\xff" * 512))
        self.assertEqual(asm.pending(), 0)


class TestSaveImage(unittest.TestCase):
    def test_extension_comes_from_magic_not_from_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = save_image(JPEG_MAGIC, tmp, name_hint="骗人的.png")
            self.assertTrue(path.endswith(".jpg"), path)
            self.assertTrue(os.path.isfile(path))
            # 名字里的点不能让文件掉进子目录
            self.assertEqual(os.path.dirname(path), tmp)

    def test_guess_mime(self) -> None:
        self.assertEqual(guess_mime(JPEG_MAGIC), ".jpg")
        self.assertEqual(guess_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8), ".png")
        self.assertEqual(guess_mime(b"GIF89a" + b"\x00" * 8), ".gif")
        self.assertEqual(guess_mime(b"BM" + b"\x00" * 8), ".bmp")


class TestImageMarker(unittest.TestCase):
    """正文里的占位标记 ``/~#>tid<B~``：没有它，飞秋收下数据也不显示（§2.25）。"""

    def test_real_sample_alone(self) -> None:
        tid, rest = split_marker("/~#>1fea7b37<B~")
        self.assertEqual(tid, "1fea7b37")
        self.assertEqual(rest, "")

    def test_marker_among_text(self) -> None:
        tid, rest = split_marker("看图 /~#>deadbeef<B~ 谢谢")
        self.assertEqual(tid, "deadbeef")
        self.assertEqual(rest, "看图 谢谢")

    def test_no_marker(self) -> None:
        self.assertEqual(split_marker("普通消息"), (None, "普通消息"))
        self.assertEqual(split_marker(""), (None, ""))

    def test_make_roundtrip(self) -> None:
        self.assertEqual(split_marker(make_marker("cafe0001"))[0], "cafe0001")


class TestImageAck(unittest.TestCase):
    def test_parse_real_ack(self) -> None:
        # 真机抓包：我们发 51 个分块包，飞秋回 51 个这个
        self.assertEqual(parse_ack("8735ab04|1#"), ("8735ab04", "1"))

    def test_parse_ack_with_trailing_nul(self) -> None:
        self.assertEqual(parse_ack("8735ab04|1#\x00"), ("8735ab04", "1"))

    def test_reject_garbage(self) -> None:
        self.assertIsNone(parse_ack(""))
        self.assertIsNone(parse_ack("8735ab04"))
        self.assertIsNone(parse_ack("1|2|3#"))

    def test_make_ack(self) -> None:
        self.assertEqual(make_ack("8735ab04"), "8735ab04|1#")


if __name__ == "__main__":
    unittest.main()
