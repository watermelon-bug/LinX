# -*- coding: utf-8 -*-
"""Ctrl+V 粘贴图片 = 待发送图片（§2.172，1.9.31）。

用户原话：「**单聊和群聊都不支持复制粘贴图片发送？**」

以前 ``ChatInput``（``QTextEdit`` 子类）只重写了 ``keyPressEvent`` /
``changeEvent``，对剪贴板里的**位图**完全没有处理 —— ``QTextEdit`` 默认只认
文本和 URL，浏览器里 Ctrl+C 一张图再 Ctrl+V，输入框里什么都不会出现。这不是
"配错了"，是**根本没实现**。

现在的边界（写进用例，别越界）：

* 剪贴板有**位图**（浏览器 / 截图工具 / 看图软件）→ 落盘 PNG、光标处插缩略图、
  发 ``imagePasted(path)`` 让窗口登记待发送；
* 剪贴板是**图片文件**（资源管理器 Ctrl+C 一个 png）→ 同一条路；
* 剪贴板是**文件**（非单个图片，2026-12-19 用户）→ 发 ``filesPasted``，
  进对应窗口的待发送队列（单聊待发送面板 / 群聊待发送列表 / 多聊发送资料），
  **不把文件路径名写进输入框**；
* 纯文本 → 走基类默认行为；
* 缩略图只插一次（``ChatInput`` 插，窗口只登记）—— 两边都插会变成两张图；
* 落盘失败时什么都不做：输入框里不许出现"看着在、发出去是空"的图。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_image_paste -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_paste_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QMimeData, QUrl  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.ui.chat_window import ChatInput, ChatWindow  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.screenshot import save_image_to_temp  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_IP = "172.19.118.198"
GROUP_ID = "g1"


def _image(width: int = 400, height: int = 300) -> QImage:
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(0xFF3366CC)
    return image


def _image_mime(width: int = 400, height: int = 300) -> QMimeData:
    """浏览器里 Ctrl+C 一张图：剪贴板里只有位图。"""
    mime = QMimeData()
    mime.setImageData(_image(width, height))
    return mime


def _file_mime(path: str) -> QMimeData:
    """资源管理器里 Ctrl+C 一个文件：剪贴板里是 uri-list。"""
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path)])
    return mime


def _text_mime(text: str) -> QMimeData:
    mime = QMimeData()
    mime.setText(text)
    return mime


def _png_on_disk(width: int = 120, height: int = 90) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="linx_paste_file_"), "pic.png")
    assert _image(width, height).save(path, "PNG")
    return path


class _Recorder:
    """记下完整的调用参数。

    返回值对齐 ``send_group_image`` 的 ``(张数, 到达的 IP)`` —— 群窗发送
    会解包它，返回 ``None`` 会掉进异常分支。
    """

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __call__(self, *args, **kwargs):  # noqa: ANN001
        self.calls.append(args)
        return (1, {PEER_IP})

    def first(self) -> tuple:
        assert self.calls, "没有被调用过"
        return self.calls[0]


class TestChatInputPasteImage(unittest.TestCase):
    """输入框本身：位图进得来、文本不受影响。"""

    def setUp(self) -> None:
        self.input = ChatInput()
        self.input.resize(320, 90)
        self.input.show()
        QApplication.processEvents()
        self.addCleanup(self.input.deleteLater)
        self.rec = _Recorder()
        self.input.imagePasted.connect(self.rec)

    def test_paste_bitmap_emits_a_real_png(self) -> None:
        self.input.insertFromMimeData(_image_mime(400, 300))
        self.assertEqual(len(self.rec.calls), 1, "★ Ctrl+V 一张位图没有进待发队列")
        path = self.rec.first()[0]
        self.assertTrue(os.path.isfile(path), f"落盘的 PNG 不存在：{path}")
        self.assertTrue(path.lower().endswith(".png"))
        self.assertTrue(os.path.basename(path).startswith("粘贴-"),
                        "粘贴的图要和截图区分开（§2.172）")
        on_disk = QImage(path)
        self.assertEqual((on_disk.width(), on_disk.height()), (400, 300),
                         "落盘的必须是原图，不是缩略图")

    def test_paste_bitmap_inserts_a_thumbnail_at_the_cursor(self) -> None:
        self.input.setPlainText("前面")
        cursor = self.input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.input.setTextCursor(cursor)

        self.input.insertFromMimeData(_image_mime(400, 300))
        text = self.input.toPlainText()
        self.assertIn("\ufffc", text, "输入框里没有图片字符 = 用户看不到缩略图")
        self.assertTrue(text.startswith("前面"), "粘图不该把已输入的文字吞掉")
        # ★ 1.9.57（§2.211）：用户两次反馈"粘进录入区的图被缩小了"，
        #   预览从 240 放大到 360（发出去的仍是原文件，这里只管看得清）。
        self.assertEqual(ChatInput.THUMB_WIDTH, 360, "录入区预览宽度 = 360")

    def test_paste_image_file_url_goes_the_same_way(self) -> None:
        png = _png_on_disk()
        self.input.insertFromMimeData(_file_mime(png))
        self.assertEqual(len(self.rec.calls), 1, "★ 粘贴图片文件没走待发图片")
        self.assertTrue(os.path.isfile(self.rec.first()[0]))
        self.assertIn("\ufffc", self.input.toPlainText())

    def test_paste_plain_text_is_left_to_the_base_class(self) -> None:
        self.input.insertFromMimeData(_text_mime("你好，世界"))
        self.assertEqual(self.rec.calls, [], "纯文本粘贴不该变成图片")
        self.assertEqual(self.input.toPlainText(), "你好，世界")

    def test_paste_non_image_file_goes_to_files_queue_not_text(self) -> None:
        """2026-12-19：剪贴板是文件 → filesPasted，输入框里不写路径。"""
        doc = os.path.join(tempfile.mkdtemp(prefix="linx_paste_txt_"), "a.txt")
        with open(doc, "w", encoding="utf-8") as handle:
            handle.write("x")
        files: list[list[str]] = []
        self.input.filesPasted.connect(files.append)
        self.input.insertFromMimeData(_file_mime(doc))
        self.assertEqual(self.rec.calls, [], "非图片文件不该被当成待发图片")
        self.assertEqual(files, [[os.path.normpath(doc)]], "应发 filesPasted 带路径")
        self.assertEqual(self.input.toPlainText(), "", "文件路径不许写进输入框")

    def test_paste_multiple_files_emits_all(self) -> None:
        folder = tempfile.mkdtemp(prefix="linx_paste_multi_")
        a = os.path.join(folder, "a.txt")
        b = os.path.join(folder, "b.txt")
        for path in (a, b):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(a), QUrl.fromLocalFile(b)])
        files: list[list[str]] = []
        self.input.filesPasted.connect(files.append)
        self.input.insertFromMimeData(mime)
        self.assertEqual(files, [[os.path.normpath(a), os.path.normpath(b)]])
        self.assertEqual(self.input.toPlainText(), "")

    def test_can_insert_allows_file_list(self) -> None:
        """剪贴板是文件时 Ctrl+V 菜单项不能变灰。"""
        doc = os.path.join(tempfile.mkdtemp(prefix="linx_paste_can_"), "a.txt")
        with open(doc, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.assertTrue(self.input.canInsertFromMimeData(_file_mime(doc)))

    def test_can_insert_reports_images_as_allowed(self) -> None:
        """``canInsertFromMimeData`` 决定 Ctrl+V 那颗菜单项是不是灰的。"""
        self.assertTrue(self.input.canInsertFromMimeData(_image_mime()))
        self.assertTrue(self.input.canInsertFromMimeData(_text_mime("hi")))

    def test_save_failure_leaves_the_input_untouched(self) -> None:
        """写盘失败：不许插图、不许登记（否则是"看着在、发出去是空"）。"""
        with patch("linx.ui.screenshot.save_image_to_temp", return_value=None):
            self.input.insertFromMimeData(_image_mime())
        self.assertEqual(self.rec.calls, [])
        self.assertNotIn("\ufffc", self.input.toPlainText())

    def test_same_second_pastes_do_not_overwrite_each_other(self) -> None:
        """连粘两张：文件名不能撞（以前同秒重名会**盖掉**前一张）。"""
        first = save_image_to_temp(_image(40, 30), prefix="粘贴")
        second = save_image_to_temp(_image(50, 40), prefix="粘贴")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second, "同一秒的两次落盘撞名了")
        self.assertEqual(QImage(second).width(), 50, "第二张被第一张盖掉了")


class TestSingleChatPaste(unittest.TestCase):
    """单聊窗：粘来的图进 ``_pending_images``，点「发送」才走 ``send_image``。"""

    def setUp(self) -> None:
        self.app = LinxApp()
        self.win = ChatWindow(self.app, PEER_IP, palette=get_palette("steel"))
        self.addCleanup(self.win.deleteLater)
        self.sent = _Recorder()
        self.app.send_image = self.sent

    def test_paste_registers_one_pending_image(self) -> None:
        self.win.input.insertFromMimeData(_image_mime())
        self.assertEqual(self.win.pending_image_count(), 1)
        self.assertIn("\ufffc", self.win.input.toPlainText(),
                      "缩略图没插进输入框")
        self.assertEqual(self.win.input.toPlainText().count("\ufffc"), 1,
                         "同一张图插了两次（窗口别自己再插一遍）")

    def test_send_button_actually_sends_the_pasted_image(self) -> None:
        self.win.input.insertFromMimeData(_image_mime())
        self.win._on_send()                     # noqa: SLF001
        self.assertEqual(len(self.sent.calls), 1, "★ 点「发送」没把粘来的图发出去")
        peer_ip, image_path = self.sent.first()
        self.assertEqual(peer_ip, PEER_IP)
        self.assertTrue(os.path.isfile(image_path),
                        f"发出去的是不存在的文件：{image_path}")
        self.assertEqual(self.win.pending_image_count(), 0, "发完必须清队列")
        self.assertNotIn("\ufffc", self.win.input.toPlainText(), "发完必须清输入框")

    def test_paste_then_type_sends_both(self) -> None:
        self.win.input.setPlainText("看这张图")
        self.win.input.insertFromMimeData(_image_mime())
        self.win._on_send()                     # noqa: SLF001
        self.assertEqual(len(self.sent.calls), 1)

    def test_paste_file_enters_pending_files_not_input(self) -> None:
        """2026-12-19：单聊粘来文件 → 进待发送队列，输入框不写路径。"""
        doc = os.path.join(tempfile.mkdtemp(prefix="linx_paste_single_"), "报告.txt")
        with open(doc, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.win.input.insertFromMimeData(_file_mime(doc))
        self.assertEqual(self.win.pending_files(), [os.path.abspath(doc)])
        self.assertEqual(self.win.input.toPlainText(), "", "文件路径不许写进输入框")


class TestGroupChatPaste(unittest.TestCase):
    """群聊窗：同一个 ``ChatInput``，共用一条待发图片链路。"""

    def setUp(self) -> None:
        self.app = LinxApp()
        self.app.settings.chat_groups = [
            {"id": GROUP_ID, "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        self.app.engine._groups = None          # noqa: SLF001
        self.win = GroupChatWindow(
            self.app, GROUP_ID, palette=get_palette("steel")
        )
        self.addCleanup(self.win.deleteLater)

    def test_group_window_uses_the_same_input_class(self) -> None:
        """群窗**没有**自己的输入框实现 —— 否则两边会分叉（§2.164 的坑）。"""
        self.assertIsInstance(self.win.input_edit, ChatInput)

    def test_paste_registers_one_pending_image(self) -> None:
        self.win.input_edit.insertFromMimeData(_image_mime())
        self.assertEqual(self.win.pending_image_count(), 1,
                         "★ 群聊窗粘贴图片没进待发队列")
        self.assertIn("\ufffc", self.win.input_edit.toPlainText())
        self.assertIn("点「发送」", self.win.status_label.text())

    def test_group_sender_uses_group_wire_not_single_chat(self) -> None:
        """群图必须走群通道（``send_group_image``），不许偷偷降级成单聊。"""
        single = _Recorder()
        grouped = _Recorder()
        self.app.send_image = single
        self.app.send_group_image = grouped
        self.win.input_edit.insertFromMimeData(_image_mime())
        self.win.send_current()
        # ★ 1.9.44（§2.196）：群图在后台线程发，必须等它收尾再断言。
        self.assertTrue(self.win.wait_pending_image_send(), "后台群图发送没收尾")
        self.assertEqual(single.calls, [], "★★ 群图被降级成单聊（§2.157）")
        self.assertEqual(len(grouped.calls), 1, "群图没走群通道")
        group_id, image_path = grouped.first()
        self.assertEqual(group_id, GROUP_ID, "群图没带上群 id")
        self.assertTrue(os.path.isfile(image_path), "群图路径不存在")

    def test_paste_file_enters_pending_files_and_sends_on_click(self) -> None:
        """2026-12-19：群聊粘来文件 → 待发送列表，点「发送」才发给群成员。"""
        doc = os.path.join(tempfile.mkdtemp(prefix="linx_paste_group_"), "资料.txt")
        with open(doc, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.win.input_edit.insertFromMimeData(_file_mime(doc))
        self.assertEqual(self.win._pending_files, [os.path.normpath(doc)])  # noqa: SLF001
        self.assertEqual(self.win.input_edit.toPlainText(), "", "路径不许写进输入框")

        calls: list[tuple] = []
        with patch.object(self.app, "is_online", return_value=True), patch.object(
            self.app.engine, "send_files",
            side_effect=lambda ip, paths, *a, **k: calls.append((ip, list(paths))),
        ):
            self.win.send_current()
        self.assertEqual(calls, [(PEER_IP, [os.path.normpath(doc)])])
        self.assertEqual(self.win._pending_files, [])  # noqa: SLF001


class TestMultiChatPaste(unittest.TestCase):
    """多人对话窗：粘来文件 → 「发送资料」队列。"""

    def setUp(self) -> None:
        from linx.ui.multi_chat import MultiChatWindow

        self.app = LinxApp()
        self.win = MultiChatWindow(self.app, palette=get_palette("steel"))
        self.addCleanup(self.win.deleteLater)

    def test_paste_file_enters_send_list_not_input(self) -> None:
        doc = os.path.join(tempfile.mkdtemp(prefix="linx_paste_multi_"), "资料.txt")
        with open(doc, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.win.input.insertFromMimeData(_file_mime(doc))
        self.assertIn(os.path.normpath(doc), self.win._files)  # noqa: SLF001
        self.assertEqual(self.win.input.toPlainText(), "", "路径不许写进输入框")


if __name__ == "__main__":
    unittest.main()
