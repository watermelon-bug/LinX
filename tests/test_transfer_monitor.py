"""传输面板进度文案（1.10.12）。

真实故障（deepin 用户日志）：
``ValueError: Invalid format specifier ':.0f' for object of type 'float'``
翻译串写成 ``{0::.0f}``（多一个冒号），只有"发送中"这一种组合会走到，
所以平时没人发现，一发文件就抛异常、那一行永远是空的。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from linx.model.message import Direction, TransferState
from linx.ui.transfer_monitor import _progress_text


def _task(state, direction, percent):
    return SimpleNamespace(state=state, direction=direction, percent=percent)


class TestProgressText(unittest.TestCase):
    def test_outgoing_active_formats_percent(self) -> None:
        text = _progress_text(_task(TransferState.ACTIVE, Direction.OUT, 37.0))
        self.assertIn("37", text)
        self.assertIn("对方", text)

    def test_incoming_active_uses_state_name(self) -> None:
        text = _progress_text(_task(TransferState.ACTIVE, Direction.IN, 12.4))
        self.assertIn("12", text)

    def test_outgoing_done_says_received(self) -> None:
        text = _progress_text(_task(TransferState.DONE, Direction.OUT, 100.0))
        self.assertEqual(text, "对方已接收")

    def test_failed_outgoing_shows_state(self) -> None:
        text = _progress_text(_task(TransferState.FAILED, Direction.OUT, 0.0))
        self.assertTrue(text)
        self.assertNotIn("对方已接收", text)


if __name__ == "__main__":
    unittest.main()
