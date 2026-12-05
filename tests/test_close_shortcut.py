# -*- coding: utf-8 -*-
"""三个聊天窗都能用 **Alt+C 关闭**（§2.180，1.9.36）。

用户 2026-11-22：「**群聊的窗口无法通过 ALT+C 关闭**」。

根因是"文字看着一样、快捷键不一样"：

* 单聊窗 / 与多人对话窗：``QPushButton("关闭(&C)")`` —— ``&`` 是**助记符**，
  Qt 把 ``&`` 吃掉、把 C 画下划线，**Alt+C 直接触发这颗按钮**；
* 群聊窗：当初照着截图写成了 ``QPushButton("关闭(C)")`` —— 显示出来一模一样，
  但没有任何助记符 ⇒ Alt+C 没反应。

这类 bug 肉眼对不出来（两个按钮长完全一样），只能靠判据钉住 ``&C``。

★ 为什么不去模拟按键：助记符要经过窗口激活 + ``QShortcutEvent`` 的整条链路，
offscreen 下不稳定（跑过，时灵时不灵）。这里断言的是**助记符本身在不在**，
那是真正的根因；显示文本由 ``replace("&", "")`` 再对一遍，保证用户看到的还是
「关闭(C)」。

跑法::

    python -m unittest tests.test_close_shortcut -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_altc_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.multi_chat import MultiChatWindow  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_IP = "172.19.118.198"
GROUP_ID = "g1"


class TestAltCClosesEveryChatWindow(unittest.TestCase):
    def setUp(self) -> None:
        self.app = LinxApp()
        self.app.settings.chat_groups = [
            {"id": GROUP_ID, "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        self.app.engine._groups = None          # noqa: SLF001
        palette = get_palette("fluent")
        self.windows = {
            "单聊": ChatWindow(self.app, PEER_IP, palette=palette),
            "群聊": GroupChatWindow(self.app, GROUP_ID, palette=palette),
            "与多人对话": MultiChatWindow(self.app, palette=palette),
        }
        for win in self.windows.values():
            self.addCleanup(win.deleteLater)

    def test_every_window_has_the_mnemonic(self) -> None:
        for label, win in self.windows.items():
            with self.subTest(window=label):
                text = win.close_btn.text()
                self.assertIn(
                    "&C", text,
                    f"{label}：关闭按钮没有 Alt+C 助记符（文字是 {text!r}）",
                )

    def test_users_still_see_plain_text(self) -> None:
        """助记符不能把界面文字改掉 —— 显示出来还是「关闭(C)」。"""
        for label, win in self.windows.items():
            with self.subTest(window=label):
                self.assertEqual(win.close_btn.text().replace("&", ""), "关闭(C)")

    def test_mnemonic_actually_maps_to_the_button(self) -> None:
        """``&C`` 要能被 Qt 解析成 Alt+C（不是随便写个 ``&``）。"""
        from PySide6.QtGui import QKeySequence

        for label, win in self.windows.items():
            with self.subTest(window=label):
                self.assertEqual(
                    QKeySequence.mnemonic(win.close_btn.text()).toString(),
                    "Alt+C",
                )


if __name__ == "__main__":
    unittest.main()
