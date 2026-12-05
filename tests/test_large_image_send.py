"""发大图不缩、显示不缩、降级有据（README §2.168 / §2.169）。

这几条全是用户实测出来的，**不是**从文档推的：

1. **「复刻版给原版发大图完全没反应」**（§2.168）——
   :func:`linx.core.imaging.encode_jpeg` 里曾写 ``image.scaled(1600, 1600, 1, 1)``。
   PySide6 6.12 起 ``scaled(int, int, int, int)`` 重载**没了**，抛 ``TypeError``。
   异常发生在"选图 → 切 JPEG → 分块"的第一步，界面什么都不显示，
   只有 ``linx.log`` 一条未捕获异常 ⇒ 用户看到的就是"点了发送没反应"。

2. **「能收到 200K 的图了，但大小被缩了」**（§2.168）—— 收侧
   ``MessageView._register_image`` 把位图**固定缩到 280 宽**。

3. **「另外群聊的大图也被缩了」+「1600 上限放开」**（§2.169）——
   发侧原来按**尺寸**硬缩（单聊 1600、群图 1200），1920 的截图必然被改小。
   现在改成按**块数**兜底：常规截图原样发，只有块数超限才逐级降级（有日志）。

离屏跑（``QT_QPA_PLATFORM=offscreen``）；只做位图运算，没有剪贴板/模态框。
群图那条要真跑一次 LZW 编码（1080p 约 2 秒），所以整组不快，但它是
"群图不再被缩成 1200"的**唯一**硬证据。
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.core import imaging  # noqa: E402
from linx.protocol import lzw_image  # noqa: E402
from linx.ui import message_view as message_view_mod  # noqa: E402
from linx.ui.message_view import MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

_JPEG_MAGIC = b"\xff\xd8\xff"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _write_image(path: str, width: int, height: int) -> None:
    """写一张**像界面截图**的 PNG（不是噪点图）。

    ★ 造图必须仿真：第一版用"3px 一格的渐变 + 条纹"，1920×1080 编出 JPEG
    六百多 KB，于是被块数上限降级到 1600 —— 测出来的"被缩了"是**造图的锅**，
    真实 1080p 截图 q80 只有 250~400KB（原版自己那张 1366×768 是 328907 字节）。
    这里画标题栏 + 若干面板 + 几行"文字"，色块平整，JPEG/LZW 都能压得动。
    """
    from PySide6.QtCore import QRect, Qt
    from PySide6.QtGui import QColor, QFont, QPainter

    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor(0xF5, 0xF6, 0xF8))
    painter = QPainter(image)
    try:
        # 顶栏
        painter.fillRect(QRect(0, 0, width, max(24, height // 14)),
                         QColor(0x2B, 0x57, 0x9A))
        # 左侧列表
        painter.fillRect(QRect(0, height // 14, width // 4, height),
                         QColor(0xE8, 0xEC, 0xF2))
        # 右侧面板与几行"消息"
        panel = QRect(width // 3, height // 6, width // 2, height // 12)
        font = QFont()
        font.setPixelSize(max(9, height // 40))
        painter.setFont(font)
        for i in range(8):
            rect = QRect(
                panel.left(),
                panel.top() + i * (panel.height() + height // 30),
                panel.width() - (0 if i % 2 else width // 12),
                panel.height(),
            )
            painter.fillRect(rect, QColor(0xFF, 0xFF, 0xFF))
            painter.setPen(QColor(0x33, 0x33, 0x33))
            painter.drawText(rect.adjusted(6, 0, -6, 0),
                             Qt.AlignVCenter, f"消息第 {i + 1} 行 linx")
    finally:
        painter.end()
    if not image.save(path, "PNG"):
        raise RuntimeError(f"造图失败：{path}")


def _dib_size(blob: bytes) -> tuple[int, int]:
    """从 ``LZW!`` 字节里解出 DIB 头里的宽高（只读前 8 字节，不解像素）。"""
    dib = lzw_image.decompress(blob)
    width, height, _planes, _bpp = struct.unpack("<iiHH", dib[4:16])
    return width, height


class TestJpegPolicy(unittest.TestCase):
    """单聊 JPEG：常规截图原样发，超块数才降级。"""

    @classmethod
    def setUpClass(cls) -> None:
        _qapp()

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _path(self, name: str) -> str:
        return os.path.join(self.tmpdir.name, name)

    def test_1920_screenshot_is_capped_to_1280(self) -> None:
        """★ 单聊也统一到 1280×720（用户明确要求，§2.171）。

        用户原话：「**单聊也把超过 1280×720 的图片转成这个大小再发出去吧**」，
        以及更早那句「单聊发发大图原版闪退，群聊原版正常显示」。
        所以这条断言的**方向**跟 1.9.29 相反（那时要求"1920 原样发"）——
        真机结果推翻了 1.9.29 的判断，别再改回去。
        """
        src = self._path("shot1920.png")
        _write_image(src, 1920, 1080)
        data = imaging.encode_jpeg(src)
        self.assertIsNotNone(data, "大图编码返回 None")
        assert data is not None
        out = QImage.fromData(data, "JPEG")
        self.assertFalse(out.isNull(), "编出来的字节解不回位图")
        self.assertEqual(
            (out.width(), out.height()), (1280, 720),
            "单聊图没被压到 1280×720 —— 这版会打崩原版（§2.171）",
        )

    def test_large_jpeg_photo_is_reencoded_not_passed_through(self) -> None:
        """★ 已经是 JPEG 的照片也要过闸：3000 宽直发 = 原版闪退。"""
        src_png = self._path("photo.png")
        _write_image(src_png, 3000, 2000)
        src_jpg = self._path("photo.jpg")
        self.assertTrue(QImage(src_png).save(src_jpg, "JPEG", 90))
        data = imaging.encode_jpeg(src_jpg)
        self.assertIsNotNone(data)
        assert data is not None
        out = QImage.fromData(data, "JPEG")
        self.assertLessEqual(
            max(out.width(), out.height()), imaging.JPEG_MAX_SIDE,
            "超大 JPEG 被原样发走了（§2.171 的闪退就是这个）",
        )

    def test_huge_image_is_encoded_instead_of_raising(self) -> None:
        """编码过程不许抛异常（§2.168 那个 TypeError 的回归闸）。"""
        src = self._path("huge.png")
        _write_image(src, 2400, 1200)
        data = imaging.encode_jpeg(src)
        self.assertIsNotNone(data)
        assert data is not None
        self.assertTrue(data.startswith(_JPEG_MAGIC), "输出不是 JPEG")

    def test_already_jpeg_passes_through_untouched(self) -> None:
        """不大的 JPEG 进、字节完全一致地出 —— 原版就是切原图，重编码只掉画质。"""
        src_png = self._path("src.png")
        _write_image(src_png, 640, 480)
        src_jpg = self._path("src.jpg")
        self.assertTrue(QImage(src_png).save(src_jpg, "JPEG", 85))
        with open(src_jpg, "rb") as fp:
            original = fp.read()
        self.assertEqual(imaging.encode_jpeg(src_jpg), original)

    def test_oversized_falls_back_to_a_smaller_side(self) -> None:
        """块数超限时必须继续降级（用极小的 max_chunks 逼出降级分支）。"""
        src = self._path("shot1920.png")
        _write_image(src, 1920, 1080)
        data = imaging.encode_jpeg(src, max_chunks=1)  # 上限 = 512 字节，必然超
        self.assertIsNotNone(data)
        assert data is not None
        out = QImage.fromData(data, "JPEG")
        self.assertLess(
            max(out.width(), out.height()), imaging.JPEG_MAX_SIDE,
            "块数超限却没继续降级 —— 对端会收到一张凑不齐的图",
        )
        # 比例不能被改坏
        self.assertAlmostEqual(out.width() / out.height(), 1920 / 1080, delta=0.02)

    def test_block_limit_constants(self) -> None:
        """两条硬闸：长边 1280（真机打崩换来的、与原版群图一致）+ 块数 500。"""
        self.assertEqual(imaging.CHUNK_BYTES, 512)
        self.assertEqual(imaging.MAX_INLINE_CHUNKS, 500)
        self.assertEqual(imaging.JPEG_MAX_SIDE, 1280)
        self.assertEqual(imaging._blocks(b"\x00" * 512), 1)
        self.assertEqual(imaging._blocks(b"\x00" * 513), 2)

    def test_scaling_uses_enums_not_ints(self) -> None:
        """两条缩放路径都必须传枚举（PySide6 6.12 删了 int 重载）。"""
        with open(os.path.abspath(imaging.__file__), encoding="utf-8") as fp:
            source = fp.read()
        self.assertGreaterEqual(source.count("Qt.KeepAspectRatio"), 2)
        # 旧写法只出现在注释里说明历史，不能出现在可执行代码行：
        code_lines = [
            ln for ln in source.splitlines()
            if ln.strip().startswith(("image", "picture", "small"))
            and "scaled(" in ln
        ]
        for line in code_lines:
            self.assertNotIn("scaled(1600, 1600, 1, 1)", line.replace(" ", ""))


class TestGroupLzwPolicy(unittest.TestCase):
    """群图 LZW：按**原版自己会缩到的 1280** 发，不多传也不打崩。"""

    @classmethod
    def setUpClass(cls) -> None:
        _qapp()

    def test_1080p_group_image_is_capped_to_1280(self) -> None:
        """★ 原版收到 1920 群图会自己缩成 1280×720（用户 2026-11-22 实机）。

        所以我们就按 1280 发：用户看到的图与"原版发图"效果一致，
        同时不多传 400KB / 几百个分块。
        """
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "group1920.png")
        _write_image(src, 1920, 1080)
        blob = imaging.encode_lzw(src)
        self.assertIsNotNone(blob, "群图 LZW 编码失败")
        assert blob is not None
        width, height = _dib_size(blob)
        self.assertEqual((width, height), (1280, 720))
        self.assertLessEqual(
            imaging._blocks(blob), imaging.GROUP_MAX_CHUNKS,
            f"群图 {imaging._blocks(blob)} 块，超过上限 "
            f"{imaging.GROUP_MAX_CHUNKS}（没验过的规模不许发）",
        )

    def test_default_side_and_chunk_budget(self) -> None:
        self.assertEqual(imaging.LZW_MAX_SIDE, 1280)
        # ★★ 1.9.56（§2.210）：500 ⇒ **2600**。1.9.55 把发送形状全对齐原版
        #   （单播 / 2ms / 不补齐）之后真机**不再崩**，画质可以按原版的量级走：
        #   原版自己发 2551×1438 是 2470 块，所以上限给 2600。
        self.assertEqual(imaging.GROUP_MAX_CHUNKS, 2600)
        self.assertEqual(imaging.GROUP_MAX_SIDE, 2560)
        self.assertEqual(imaging.JPEG_MAX_SIDE, 1280,
                         "单聊那条 1280 有 §2.171 的血债，不许跟着放宽")
        self.assertEqual(imaging.MAX_INLINE_CHUNKS, 500)
        self.assertEqual(imaging.JPEG_MAX_SIDE, 1280)

    def test_history_image_refits_when_the_window_grows(self) -> None:
        """★★ 1.9.50（§2.203）：开窗加载历史时视口还没铺开，图会被按旧宽度挂死。

        实测：构造期视口 640 → 位图挂成 616 宽；窗口真正铺开 809 之后图仍是
        616 —— 用户的原话是「**前两张显示在聊天区的图片都是缩小后的**」
        （前两张正好是开窗时从历史里加载的）。
        修法：`resize`/`show` 之后 120ms 合并重挂（`_refit_images`）。
        """
        import time

        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QTextDocument

        from linx.model.message import (
            Direction, Message, MessageKind, MessageState,
        )
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import IMAGE_SCHEME

        _qapp()
        png = os.path.join(tempfile.mkdtemp(), "huge.png")
        QImage(1280, 868, QImage.Format_RGB32).save(png)
        msg = Message(
            peer_ip="172.26.50.37", peer_name="PC", text="",
            direction=Direction.IN, kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            attachments=[Attachment(
                file_id=0, name="huge.png",
                size=os.path.getsize(png), local_path=png,
            )],
        )
        view = MessageView(get_palette("linx"))
        view.resize(640, 500)
        view.append_message(msg, "PC")

        def shown_width() -> int:
            res = view.document().resource(
                QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + msg.uid)
            )
            return res.width() if hasattr(res, "width") else 0

        before = shown_width()
        self.assertGreater(before, 0, "图片没挂进文档")

        view.resize(1000, 700)
        view.show()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            time.sleep(0.02)
        after = shown_width()
        self.assertGreater(
            after, before,
            f"窗口变大后图片没重挂（{before} → {after}），历史里的图会一直偏小",
        )
        view.close()

    def test_oversized_group_image_shrinks_to_fit(self) -> None:
        """硬上限逼小时要降级，但不许返回半张图。"""
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "group800.png")
        _write_image(src, 800, 600)
        blob = imaging.encode_lzw(src, max_side=400)
        self.assertIsNotNone(blob)
        assert blob is not None
        width, height = _dib_size(blob)
        self.assertLessEqual(max(width, height), 400)
        self.assertAlmostEqual(width / height, 800 / 600, delta=0.03)

    def test_small_photo_still_shrinks_below_its_own_size(self) -> None:
        """★★ 1.9.42（§2.193）回归：**小图也可能超块数**，必须能降到比原图还小。

        现场：用户往群里贴了一张 185×419 的照片，日志里四个档位的块数
        **一模一样**（554/555/554/555）—— 因为旧代码只在"原图比档位大"时
        才降（``over = max(w,h) > side``），而这张图比 640 还小，一档都没降，
        四次编出来是同一份字节，最后被"压缩后仍超限"拒发。

        LZW 对照片类数据是**膨胀**的（554 块 = 283KB，原始 DIB 才 232KB），
        所以"图小 ⇒ 块少"这个直觉不成立。判据：结果必须**真的变小了**。
        """
        from PySide6.QtGui import QColor, QImage

        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "small-photo.png")
        image = QImage(185, 419, QImage.Format_RGB32)
        # 伪随机噪点：模拟照片。用固定种子，免得偶发通过/失败。
        seed = 12345
        for y in range(image.height()):
            for x in range(image.width()):
                seed = (1103515245 * seed + 12345) & 0x7FFFFFFF
                image.setPixelColor(x, y, QColor(seed & 0xFF, (seed >> 8) & 0xFF,
                                                 (seed >> 16) & 0xFF))
        self.assertTrue(image.save(src, "PNG"))

        blob = imaging.encode_lzw(src)          # 默认 max_chunks=500（单聊口）
        self.assertIsNotNone(blob, "小照片被整张拒发了 —— 档位没有真的往下降")
        assert blob is not None
        width, height = _dib_size(blob)
        self.assertLess(
            max(width, height), max(185, 419),
            f"结果 {width}×{height} 没有比原图 185×419 小 ⇒ 降档没生效",
        )
        self.assertLessEqual(imaging._blocks(blob), imaging.MAX_INLINE_CHUNKS)

    def test_over_budget_group_image_is_refused_not_sent(self) -> None:
        """★ 压到最小档还超限 ⇒ 返回 None，**绝不**照发（§2.171 的血债）。

        以前这里是"照发 —— 对端可能收不全"，对群图来说那等于把原版打崩。
        """
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "group800.png")
        _write_image(src, 800, 600)
        self.assertIsNone(
            imaging.encode_lzw(src, max_chunks=1),
            "超限仍返回了字节 ⇒ 会把过大的群图发出去",
        )


class TestFitImageWidth(unittest.TestCase):
    """显示侧：图片按聊天区宽度显示，不再固定 280。"""

    @classmethod
    def setUpClass(cls) -> None:
        app = _qapp()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        # 不碰真实配置：MessageView 里的主题/QSS 查找会读这些目录
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA"):
            os.makedirs(os.environ[key], exist_ok=True)
        cls.app = app

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def _view(self, width: int) -> MessageView:
        view = MessageView(get_palette("fluent"), self_name="PC")
        view.resize(width, 480)
        view.show()
        QApplication.processEvents()
        self.addCleanup(view.deleteLater)
        return view

    @staticmethod
    def _bitmap(width: int, height: int) -> QImage:
        image = QImage(width, height, QImage.Format_RGB32)
        image.fill(0xFF3366FF)
        return image

    def test_wide_viewport_expands_beyond_the_old_280_cap(self) -> None:
        """900 宽的聊天区里，1920 宽的图要铺满，不能还是 280。"""
        view = self._view(900)
        vw = view.viewport().width()
        self.assertGreater(vw, 600, f"视口没布局出来（{vw}），判据不成立")
        out = view.fit_image_width(self._bitmap(1920, 1080))
        self.assertGreater(
            out.width(), message_view_mod._MAX_IMAGE_WIDTH,
            "宽视口下还是被压到 280 兜底宽度（§2.168 回归）",
        )
        self.assertEqual(out.width(), vw - 24)
        self.assertAlmostEqual(out.width() / out.height(), 1920 / 1080, delta=0.02)

    def test_narrow_viewport_still_shrinks_to_fit(self) -> None:
        """360 宽的聊天区里必须缩进视口，不许撑出横向滚动条。"""
        view = self._view(360)
        vw = view.viewport().width()
        out = view.fit_image_width(self._bitmap(1920, 1080))
        self.assertLessEqual(out.width(), vw)
        self.assertGreater(out.width(), 0)

    def test_small_image_is_not_upscaled(self) -> None:
        """80 宽的小图不许放大糊边。"""
        view = self._view(900)
        out = view.fit_image_width(self._bitmap(80, 60))
        self.assertEqual((out.width(), out.height()), (80, 60))

    def test_never_collapses_below_the_floor(self) -> None:
        """视口异常窄时兜底到 ``_MAX_IMAGE_WIDTH``，不许跟着缩成一条缝。"""
        view = self._view(200)
        vw = view.viewport().width()
        self.assertLess(vw - 24, message_view_mod._MAX_IMAGE_WIDTH,
                        f"视口 {vw} 没窄到能验兜底，判据不成立")
        out = view.fit_image_width(self._bitmap(400, 200))
        self.assertEqual(out.width(), message_view_mod._MAX_IMAGE_WIDTH)
        self.assertEqual(out.height(), 200 * message_view_mod._MAX_IMAGE_WIDTH // 400)


if __name__ == "__main__":
    unittest.main()
