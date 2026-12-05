# -*- coding: utf-8 -*-
"""按钮 tooltip = 自绘浅色气泡（§2.179，1.9.35）。

用户 2026-11-22：「**悬停上去黑黢黢的一坨是个什么玩意，那个下三角也是，
群聊窗口里面也是这样**」。

根因：``QToolTip`` 在 Windows 上可能走系统原生气泡，那条路径只认 ``color``、
不画 ``background-color`` ⇒ 深色系统下就是「黑底 + 深字」，一团黑。
现在按钮的提示一律由 ``linx/ui/tooltip.py`` 自己画，颜色来自皮肤。

跑法::

    python -m unittest tests.test_tooltip_bubble -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_tip_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QPoint  # noqa: E402
from PySide6.QtGui import QAction, QColor, QHelpEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QToolButton, QTreeWidget  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.ui import tooltip as tip_mod  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402


def _tooltip_event(widget) -> QHelpEvent:
    return QHelpEvent(
        QEvent.ToolTip, QPoint(10, 10), widget.mapToGlobal(QPoint(10, 10))
    )


class TestTipBubble(unittest.TestCase):
    def setUp(self) -> None:
        tip_mod.install(_qapp)
        self.palette = get_palette("steel")
        tip_mod.apply_palette(self.palette)

    def tearDown(self) -> None:
        tip_mod._filter.bubble.hide()  # noqa: SLF001 - 测试清理

    def test_bubble_is_light_not_black(self) -> None:
        """★ 气泡必须是浅底深字 —— 这正是用户抱怨的黑块。

        断言 ``styleSheet`` 里的两个颜色**都是皮肤里的值**，并且背景**不是**
        深色。只断言"有样式表"没用：黑底也是样式表。
        """
        bubble = tip_mod._filter.bubble  # noqa: SLF001
        qss = bubble.styleSheet()
        self.assertIn(self.palette.panel_bg, qss, "气泡背景没跟皮肤走")
        self.assertIn(self.palette.text, qss, "气泡文字色没跟皮肤走")
        bg = QColor(self.palette.panel_bg)
        # 背景亮度要够高（浅色）—— 黑底的值是 0
        lum = 0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue()
        self.assertGreater(lum, 180, f"气泡背景太深（亮度 {lum:.0f}），又会是黑黢黢一坨")

    def test_button_tooltip_shows_our_bubble(self) -> None:
        btn = QToolButton()
        btn.setToolTip("截取屏幕（截完放进输入区待发送）")
        btn.show()
        self.addCleanup(btn.deleteLater)
        handled = _qapp.sendEvent(btn, _tooltip_event(btn))
        bubble = tip_mod._filter.bubble  # noqa: SLF001
        self.assertTrue(handled, "ToolTip 事件没被接住，画出来的还是系统那个")
        self.assertTrue(bubble.isVisible(), "气泡没显示")
        self.assertEqual(bubble.text(), "截取屏幕（截完放进输入区待发送）")

    def test_default_action_tooltip_is_used(self) -> None:
        """``setDefaultAction`` 的按钮（窗口抖动那颗）文本挂在 QAction 上。"""
        btn = QToolButton()
        action = QAction("窗口抖动")
        action.setToolTip("发送窗口抖动（抖一下对方的聊天窗口）")
        btn.setDefaultAction(action)
        btn.show()
        self.addCleanup(btn.deleteLater)
        _qapp.sendEvent(btn, _tooltip_event(btn))
        self.assertEqual(
            tip_mod._filter.bubble.text(),  # noqa: SLF001
            "发送窗口抖动（抖一下对方的聊天窗口）",
        )

    def test_leave_hides_the_bubble(self) -> None:
        btn = QToolButton()
        btn.setToolTip("x")
        btn.show()
        self.addCleanup(btn.deleteLater)
        _qapp.sendEvent(btn, _tooltip_event(btn))
        bubble = tip_mod._filter.bubble  # noqa: SLF001
        self.assertTrue(bubble.isVisible())
        _qapp.sendEvent(btn, QEvent(QEvent.Leave))
        self.assertFalse(bubble.isVisible(), "鼠标移开了气泡还挂着")

    def test_item_view_tooltips_are_left_alone(self) -> None:
        """树/表格的 item tooltip **不许**接管。

        它们的文本在 model 里，``view.toolTip()`` 多半是空串 —— 接管了会把
        "某一行的提示"变成"什么都没有"，那是功能丢失。
        """
        tree = QTreeWidget()
        tree.setToolTip("")          # 视图本身没有提示
        tree.show()
        self.addCleanup(tree.deleteLater)
        # ⚠️ 不能用 ``sendEvent`` 的返回值判断"有没有被接管"：它返回的是
        #    ``event.isAccepted()``，而 ToolTip 事件默认就是 accepted，永远是 True。
        _qapp.sendEvent(tree, _tooltip_event(tree))
        self.assertFalse(tip_mod._filter.bubble.isVisible(),  # noqa: SLF001
                         "接管了 QTreeWidget 的 ToolTip（item 提示会丢）")

    def test_rich_text_stays_rich(self) -> None:
        from PySide6.QtCore import Qt

        btn = QToolButton()
        btn.setToolTip("<b>粗体</b>说明")
        btn.show()
        self.addCleanup(btn.deleteLater)
        _qapp.sendEvent(btn, _tooltip_event(btn))
        bubble = tip_mod._filter.bubble  # noqa: SLF001
        self.assertEqual(bubble.textFormat(), Qt.RichText)

    def test_plain_text_is_not_parsed_as_html(self) -> None:
        """含 ``&`` / ``<`` 的纯文本说明不能被当成 HTML 吃掉。"""
        from PySide6.QtCore import Qt

        btn = QToolButton()
        btn.setToolTip("A & B < 3")
        btn.show()
        self.addCleanup(btn.deleteLater)
        _qapp.sendEvent(btn, _tooltip_event(btn))
        self.assertEqual(tip_mod._filter.bubble.textFormat(), Qt.PlainText)  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()
