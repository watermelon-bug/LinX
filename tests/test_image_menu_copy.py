# -*- coding: utf-8 -*-
"""右键图片「复制」= 复制**图片**，不是复制路径（§2.173，1.9.31）。

用户原话：「**右键点击消息接收区的图片选择复制，应该复制图片，而不是复制图片的
完整路径。**」

以前 :func:`linx.ui.message_menu.copy_image_file` 写的是
``setUrls([file://…]) + setText(path)``。实测（``tools/_check_clipboard_image.py``
用 ``EnumClipboardFormats`` 读 Windows 剪贴板真实格式）：

    旧写法 → CF_HDROP + CF_UNICODETEXT + CF_TEXT，**没有** CF_DIB
    新写法 → CF_HDROP + CF_DIB + CF_DIBV5 + CF_BITMAP，**没有**文本

所以旧写法粘到输入框 / 记事本 / 任何"优先取文本"的地方，出来的是一行路径；
现在剪贴板里同时有**位图**和**文件**，粘到 Word / 画图 / 聊天窗就是那张图，
粘到资源管理器还是一个文件。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_image_menu_copy -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import time
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_menucopy_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.model.message import (  # noqa: E402
    Attachment, Direction, Message, MessageKind, MessageState,
)
from linx.ui import message_menu  # noqa: E402
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.message_view import MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_IP = "172.19.118.198"


def _make_png(width: int = 64, height: int = 48) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="linx_menucopy_"), "shot.png")
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(0xFF3366CC)
    assert image.save(path, "PNG")
    return path


class _FakeClipboard:
    """接住 ``setMimeData`` —— 直接看**我们设进去的那份** ``QMimeData``。

    ⚠️ 别拿 ``QApplication.clipboard().mimeData()`` 回读来断言"有没有文本"：
    Qt 会把 ``text/uri-list`` **合成为** ``text/plain``（offscreen 和 Windows
    都会），回读出来的 ``hasText()`` 永远是 True，判据会假失败。平台层真相
    用 ``tools/_check_clipboard_image.py`` 查（``EnumClipboardFormats``）。
    """

    def __init__(self) -> None:
        self.mime = None
        self.image = None

    def setMimeData(self, mime) -> None:  # noqa: ANN001
        self.mime = mime

    def setImage(self, image) -> None:  # noqa: ANN001
        self.image = image


class TestImageMenuCopy(unittest.TestCase):
    """``copy_image_file`` 往剪贴板里放什么。"""

    def setUp(self) -> None:
        self.view = MessageView(get_palette("fluent"), self_name="PC")
        self.view.resize(420, 460)
        self.view.show()
        QApplication.processEvents()
        self.addCleanup(self.view.deleteLater)
        self.png = _make_png()
        msg = Message(
            uid="img-copy",
            peer_ip=PEER_IP,
            kind=MessageKind.IMAGE,
            direction=Direction.IN,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[
                Attachment(file_id=1, name=os.path.basename(self.png),
                           local_path=self.png, size=os.path.getsize(self.png))
            ],
        )
        self.view.append_message(msg, "tester")
        QApplication.processEvents()
        self.uid = msg.uid

    def _capture(self) -> _FakeClipboard:
        clip = _FakeClipboard()
        with patch.object(message_menu.QApplication, "clipboard",
                          staticmethod(lambda: clip)):
            message_menu.copy_image_file(self.uid, self.view)
        self.assertIsNotNone(clip.mime, "「复制」根本没往剪贴板放东西")
        return clip

    def test_copy_puts_a_bitmap_on_the_clipboard(self) -> None:
        clip = self._capture()
        self.assertTrue(clip.mime.hasImage(), "★ 右键「复制」剪贴板里没有位图")
        image = clip.mime.imageData()
        self.assertIsInstance(image, QImage)
        self.assertEqual((image.width(), image.height()), (64, 48),
                         "剪贴板里的位图不是那张图")

    def test_copy_no_longer_writes_the_path_as_text(self) -> None:
        """「粘出来一行 C:\\...\\xxx.jpg」就是从这来的，必须没有。"""
        clip = self._capture()
        self.assertNotIn("text/plain", clip.mime.formats(),
                         "还在往剪贴板里塞纯文本路径")

    def test_copy_still_offers_the_file_for_explorer(self) -> None:
        """粘到资源管理器应该还是一个**文件**，这条不能为了图而丢掉。"""
        clip = self._capture()
        self.assertTrue(clip.mime.hasUrls(), "文件 URL 丢了：粘到资源管理器就成空的了")
        self.assertEqual(
            os.path.normcase(os.path.abspath(clip.mime.urls()[0].toLocalFile())),
            os.path.normcase(os.path.abspath(self.png)),
        )

    def test_broken_image_falls_back_to_the_file_only(self) -> None:
        """位图读不出来：退回只放文件 URL，且仍然不许塞路径文本。"""
        original = self.view.image_bitmap
        self.view.image_bitmap = lambda uid: QImage()   # noqa: SLF001
        self.addCleanup(setattr, self.view, "image_bitmap", original)
        clip = self._capture()
        self.assertTrue(clip.mime.hasUrls())
        self.assertFalse(clip.mime.hasImage())
        self.assertNotIn("text/plain", clip.mime.formats())

    def test_copy_then_paste_into_chat_becomes_a_pending_image(self) -> None:
        """★ 用户真实路径：右键复制 → 到聊天框 Ctrl+V → 应该出现待发图片。"""
        message_menu.copy_image_file(self.uid, self.view)
        app = LinxApp()
        win = ChatWindow(app, PEER_IP, palette=get_palette("fluent"))
        self.addCleanup(win.deleteLater)
        win.input.insertFromMimeData(QApplication.clipboard().mimeData())
        self.assertEqual(win.pending_image_count(), 1,
                         "复制图片后粘到聊天框没有变成待发图片")
        self.assertIn("\ufffc", win.input.toPlainText())


if __name__ == "__main__":
    unittest.main()
