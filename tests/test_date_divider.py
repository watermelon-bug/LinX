"""聊天区跨日要显示日期（§2.78，用户要求）。

**用户原话**：`历史聊天记录跨日了要显示日期`。

原版消息头只有 ``haha 21:41:26``，翻到前几天的记录时分不清是哪天；
这里要求"换天就先插一行 ``— 2026-10-25 —``"。钉住四条：

1. 同一天连着写多条 ⇒ **只有一处**日期（不许每条前面都来一行）；
2. 跨天 ⇒ 在换天的那条消息**之前**插日期，顺序是 旧日期 → 新日期；
3. ``clear_all()``（"清空显示"/"消空内容"都走它）之后再写，日期要回来；
4. ``reload_messages()``（重开聊天窗、换肤重刷）要重建整段，不能留下旧日期。
"""

from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.model.message import Direction, Message  # noqa: E402
from linx.ui.message_view import MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER = "192.168.1.20"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _at(day: str, hhmmss: str) -> float:
    """``("2026-10-24", "10:00:00")`` → 本地时间戳。"""
    return time.mktime(time.strptime(f"{day} {hhmmss}", "%Y-%m-%d %H:%M:%S"))


def _msg(text: str, stamp: float, *, out: bool = False) -> Message:
    return Message(
        peer_ip=PEER,
        peer_name="haha",
        text=text,
        direction=Direction.OUT if out else Direction.IN,
        timestamp=stamp,
    )


class TestDateDivider(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.view = MessageView(get_palette("fluent"), self_name="我")

    def tearDown(self) -> None:
        self.view.deleteLater()

    def _lines(self) -> list[str]:
        return [ln for ln in self.view.toPlainText().splitlines() if ln.strip()]

    def _days(self) -> list[str]:
        return [ln for ln in self._lines() if ln.startswith("—") and ln.endswith("—")]

    def test_same_day_writes_one_divider(self) -> None:
        for index, text in enumerate(("第一句", "第二句", "第三句")):
            self.view.append_message(
                _msg(text, _at("2026-10-25", f"10:0{index}:00")), "haha"
            )
        self.assertEqual(self._days(), ["— 2026-10-25 —"], "同一天只该出现一次日期")

    def test_cross_day_inserts_divider_before_the_new_day(self) -> None:
        self.view.append_message(_msg("昨天说的", _at("2026-10-24", "21:41:26")), "haha")
        self.view.append_message(_msg("今天说的", _at("2026-10-25", "09:02:03")), "haha")

        lines = self._lines()
        self.assertEqual(
            [ln for ln in lines if ln.startswith("—")],
            ["— 2026-10-24 —", "— 2026-10-25 —"],
        )
        # 顺序不能反：日期在它那天第一条消息**之前**
        self.assertEqual(lines[0], "— 2026-10-24 —")
        self.assertEqual(lines[1], "haha 21:41:26")
        self.assertEqual(lines[3], "— 2026-10-25 —")
        self.assertTrue(lines[4].startswith("haha 09:02:03"), lines[4])

    def test_divider_survives_clear_and_rewrite(self) -> None:
        self.view.append_message(_msg("清掉它", _at("2026-10-25", "10:00:00")), "haha")
        self.view.clear_all()
        self.assertEqual(self.view.toPlainText().strip(), "")

        self.view.append_message(_msg("重来一条", _at("2026-10-25", "11:00:00")), "haha")
        self.assertEqual(self._days(), ["— 2026-10-25 —"])

    def test_reload_rebuilds_a_single_series(self) -> None:
        """重开聊天窗是整段重建：不许旧日期残留、也不许同一天出现两次。"""
        self.view.append_message(_msg("旧的", _at("2026-10-23", "08:00:00")), "haha")
        messages = [
            _msg("第一天的消息", _at("2026-10-24", "10:00:00")),
            _msg("第一天的回复", _at("2026-10-24", "10:05:00"), out=True),
            _msg("第二天的消息", _at("2026-10-25", "21:41:26")),
        ]
        self.view.reload_messages(messages, "haha")

        self.assertNotIn("旧的", self.view.toPlainText())
        self.assertEqual(
            self._days(), ["— 2026-10-24 —", "— 2026-10-25 —"]
        )

    def test_first_divider_is_centered_too(self) -> None:
        """空文档的首块：插完文本后格式会被冲掉 —— 实测第一行曾左对齐。"""
        self.view.append_message(_msg("第一条", _at("2026-10-25", "10:00:00")), "haha")
        fmt = self.view.document().firstBlock().blockFormat()
        self.assertEqual(fmt.alignment(), Qt.AlignHCenter, "首条日期分隔应当居中")

    def test_out_and_in_share_one_divider(self) -> None:
        """自己发 / 对方发 都算同一天，别因为方向不同再插一次。"""
        self.view.append_message(_msg("对方", _at("2026-10-25", "09:00:00")), "haha")
        self.view.append_message(
            _msg("我", _at("2026-10-25", "09:00:30"), out=True), "haha"
        )
        self.assertEqual(len(self._days()), 1)


if __name__ == "__main__":
    unittest.main()
