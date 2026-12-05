# -*- coding: utf-8 -*-
"""编辑条第 4 颗 = **发送图片**，不是「添加自定义表情」（§2.174，1.9.32）。

用户原话：「**复刻版没有发送图片按钮，现在的按钮点下去是添加自定义表情图片。**」

编辑条那 7 颗位图是按原版 1:1 抠的，第 4 颗（``chat-input-4``，原版那枚"照片"）
以前接的是 ``_import_faces`` —— 点开是"选图存进表情库"，跟"把这张图发给对方"
完全是两件事。现在接 ``_pick_image``：选图 → 放进输入区等发送，与截图（§2.36）、
Ctrl+V 粘贴（§2.172）**同一条路**。

「添加自定义表情」没丢：工具栏（原版那 8 颗快捷入口）第 6 颗还是它，
表情选择器里的「表情管理…」也能导入。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_send_image_button -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_sendimg_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.ui import chat_window as cw  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_IP = "172.19.118.198"


def _png(name: str = "a.png", width: int = 120, height: int = 90) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="linx_sendimg_"), name)
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(0xFF3366CC)
    assert image.save(path, "PNG")
    return path


class _FaceStore:
    """替身：证明"点按钮没有偷偷往表情库里塞图"。"""

    def __init__(self) -> None:
        self.calls: list[list] = []

    def add_faces(self, paths, group=0):  # noqa: ANN001
        self.calls.append(list(paths))
        return (len(list(paths)), 0)


class TestSendImageButton(unittest.TestCase):
    def setUp(self) -> None:
        self.app = LinxApp()
        self.win = cw.ChatWindow(self.app, PEER_IP, palette=get_palette("fluent"))
        self.addCleanup(self.win.deleteLater)
        self.store = _FaceStore()

    def _click_with(self, paths: list[str]) -> None:
        with patch.object(cw.QFileDialog, "getOpenFileNames",
                          return_value=(paths, "图片 (*.png)")), \
             patch.object(cw.emo, "store", lambda: self.store):
            self.win.image_btn.click()

    def test_fourth_button_sends_images_not_faces(self) -> None:
        self._click_with([_png()])
        self.assertEqual(self.win.pending_image_count(), 1,
                         "★ 点第 4 颗按钮没有把图放进待发送队列")
        self.assertEqual(self.store.calls, [],
                         "★ 点下去还是往表情库里塞图（用户报的就是这个）")
        self.assertIn("\ufffc", self.win.input.toPlainText(),
                      "输入区没出现缩略图，用户看不到要发什么")

    def test_tooltip_says_send_image(self) -> None:
        self.assertIn("发送图片", self.win.image_btn.toolTip())
        self.assertIn("点「发送」", self.win.image_btn.toolTip())

    def test_multiple_selection_queues_them_all(self) -> None:
        self._click_with([_png("a.png"), _png("b.png", 60, 40)])
        self.assertEqual(self.win.pending_image_count(), 2)

    def test_cancel_changes_nothing(self) -> None:
        self._click_with([])
        self.assertEqual(self.win.pending_image_count(), 0)
        self.assertEqual(self.win.input.toPlainText(), "")

    def test_picked_image_is_sent_by_the_send_button(self) -> None:
        """选了图只是"排队"，点「发送」才真发 —— 与截图 / 粘贴一致。"""
        sent: list[tuple] = []
        self.app.send_image = lambda *a, **k: sent.append(a)
        self._click_with([_png()])
        self.assertEqual(sent, [], "选完图就自动发出去了，用户没机会确认")
        self.win._on_send()                      # noqa: SLF001
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], PEER_IP)
        self.assertTrue(os.path.isfile(sent[0][1]))

    def test_import_faces_is_still_reachable(self) -> None:
        """「添加自定义表情」不许凭空消失：工具栏 / 菜单里还得有入口。"""
        self.assertIn("_import_faces", cw.ChatWindow.__dict__)
        tips = [a.toolTip() for a, _name in self.win._tool_actions]  # noqa: SLF001
        self.assertTrue(any("自定义表情" in t for t in tips),
                        "工具栏里那颗「添加自定义表情图片」不见了")


if __name__ == "__main__":
    unittest.main()
