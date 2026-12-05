"""限速输入框（``make_number_spin``）与"参数→速率"折算的回归测试（§2.49）。

用户实测两条，都在这里钉死：

1. **点进去不能直接覆盖** —— 框里已有 ``2230``，点一下光标就落在数字中间，
   这时敲 ``0`` 只是**插进去**变成 ``02230`` / ``20230``，值没变小反而跳成
   别的数，主观感受就是"这个框没法录入限速"。
2. **滚轮会把限速滚跑** —— 鼠标停在框上滚页面，每格 ±``singleStep``，
   用户完全没察觉限速就被改了（事后只会觉得"怎么突然这么慢"）。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.net.transfer import (  # noqa: E402
    LIMIT_RANGE,
    format_rate,
    limit_to_bytes_per_second,
    limit_to_delay,
)
from linx.ui.widgets import make_number_spin  # noqa: E402

_app = QApplication.instance() or QApplication([])


def _spin(value: int = 2230):
    spin = make_number_spin(
        minimum=0,
        maximum=LIMIT_RANGE,
        step=100,
        zero_text="不限制",
        width=120,
    )
    spin.setValue(value)
    spin.show()
    QTest.qWait(30)
    return spin


class TestLimitSpinInput(unittest.TestCase):
    def test_click_selects_whole_number(self) -> None:
        spin = _spin(2230)
        try:
            line = spin.lineEdit()
            line.setFocus()
            QTest.mouseClick(line, Qt.LeftButton, pos=QPoint(6, line.height() // 2))
            QTest.qWait(50)  # selectAll 是 singleShot(0) 补的
            self.assertEqual(line.selectedText(), "2230", "点进去必须全选，否则打字是插入")
        finally:
            spin.close()

    def test_typing_replaces_instead_of_inserting(self) -> None:
        """★ 本源用例：在 2230 上"输入 0"必须得到 0，而不是 02230/10000。"""
        spin = _spin(2230)
        try:
            line = spin.lineEdit()
            line.setFocus()
            QTest.mouseClick(line, Qt.LeftButton, pos=QPoint(6, line.height() // 2))
            QTest.qWait(50)
            QTest.keyClicks(line, "0")
            QTest.qWait(50)
            self.assertEqual(spin.value(), 0)
        finally:
            spin.close()

    def test_wheel_does_not_change_value(self) -> None:
        spin = _spin(2230)
        try:
            event = QWheelEvent(
                QPointF(10, 10),
                QPointF(10, 10),
                QPoint(0, 0),
                QPoint(0, 120),
                Qt.NoButton,
                Qt.NoModifier,
                Qt.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(spin, event)
            QApplication.sendEvent(spin.lineEdit(), event)
            QTest.qWait(30)
            self.assertEqual(spin.value(), 2230, "滚轮不许改限速值")
        finally:
            spin.close()

    def test_zero_shows_readable_text(self) -> None:
        spin = _spin(0)
        try:
            self.assertEqual(spin.text(), "不限制")
        finally:
            spin.close()


class TestLimitToRate(unittest.TestCase):
    def test_zero_means_unlimited(self) -> None:
        self.assertEqual(limit_to_delay(0), 0.0)
        self.assertEqual(limit_to_bytes_per_second(0), 0.0)
        self.assertEqual(format_rate(0), "不限速")

    def test_more_means_slower(self) -> None:
        rates = [limit_to_bytes_per_second(v) for v in (100, 1000, 5000, 10000)]
        self.assertEqual(rates, sorted(rates, reverse=True))

    def test_known_values(self) -> None:
        """2230 就是我们配置里那个值 —— 用户以为"1MB"，实际 ≈1.1 MB/s。"""
        bps = limit_to_bytes_per_second(2230)
        self.assertAlmostEqual(bps / (1024 * 1024), 1.12, places=1)
        self.assertEqual(format_rate(bps), "1.1 MB/s")
        # 满量程 10000 ≈ 256 KB/s（每 64KB 等 0.25 秒）
        self.assertEqual(format_rate(limit_to_bytes_per_second(LIMIT_RANGE)), "256 KB/s")

    def test_format_scales(self) -> None:
        self.assertEqual(format_rate(1024), "1 KB/s")
        self.assertEqual(format_rate(900 * 1024), "900 KB/s")
        self.assertEqual(format_rate(3 * 1024 * 1024), "3.0 MB/s")


class TestEditFieldIsVisible(unittest.TestCase):
    """★ §2.50 的本源回归：**有样式表在场时**，编辑区不能被压成 1px。

    这是"限速框完全看不出数字"的真因 —— 数字其实画了，只是被挤成一条线。
    离屏环境默认没有全局样式表，所以这里必须自己套一份，否则这个 bug 复现
    不出来（用无样式表的环境测是测不出来的，这点很关键）。
    """

    def setUp(self) -> None:
        from linx.ui.theme import DEFAULT_SKIN, ThemeState, get_palette

        self.app = QApplication.instance() or QApplication([])
        self.app.setStyleSheet(
            ThemeState(palette=get_palette(DEFAULT_SKIN), font_family="Tahoma",
                       font_size=9).qss()
        )
        self.addCleanup(self.app.setStyleSheet, "")

    def test_edit_field_survives_app_stylesheet(self) -> None:
        spin = make_number_spin(
            minimum=0, maximum=LIMIT_RANGE, step=100, zero_text="不限制",
            width=110, no_buttons=True,
        )
        spin.setValue(2312)
        spin.show()
        QTest.qWait(50)
        try:
            self.assertGreaterEqual(
                spin.lineEdit().width(), 60,
                "编辑区被样式表压成一条线了 —— 数字会看不见",
            )
        finally:
            spin.close()

    def test_edit_field_spans_the_box(self) -> None:
        """编辑区要**占满**整个框，而不是缩在一角。

        ⚠️ 别用"数颜色"当判据：实测旧写法（编辑区只剩 1px）渲染出来的像素
        颜色有 32 种（那 1px 里还残留着字的边缘），颜色数完全区分不出来。
        宽度才是本源。
        """
        spin = make_number_spin(
            minimum=0, maximum=LIMIT_RANGE, step=100, zero_text="不限制",
            width=110, no_buttons=True,
        )
        spin.setValue(2312)
        spin.show()
        QTest.qWait(50)
        try:
            self.assertGreaterEqual(
                spin.lineEdit().width(), spin.width() - 25,
                f"编辑区只有 {spin.lineEdit().width()}px，框有 {spin.width()}px",
            )
        finally:
            spin.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
