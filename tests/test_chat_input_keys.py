"""聊天输入框的按键规则（1.5.12，README §2.75）。

**用户原话**：`聊天窗录入信息后按回车不要发送消息，必须点击发送键或者alt+s`

所以这里钉住四条：

  * Enter / Shift+Enter / Ctrl+Enter 都**只换行**，不许发消息；
  * **Alt+S 发送**；
  * 用户自己在设置里打开"Enter 直接发送"之后，Enter 才恢复成发送；
  * 老配置（``send_with_enter: true``）加载时**强制迁成 False** ——
    只改 dataclass 默认值对老用户无效，``cls(**clean)`` 会把 True 读回来。

全部离屏，不需要引擎/网络。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent, QTextCursor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.store.config import Settings  # noqa: E402
from linx.ui.chat_window import ChatInput  # noqa: E402


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _press(widget: ChatInput, key, mods=Qt.NoModifier, text: str = "") -> None:
    widget.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, key, mods, text))


class TestChatInputEnter(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.input = ChatInput()
        self.addCleanup(self.input.deleteLater)
        self.sent = 0
        self.input.sendRequested.connect(self._count)

    def _count(self) -> None:
        self.sent += 1

    def _type(self, text: str) -> None:
        """像用户那样先敲进去（光标停在末尾），否则 Enter 会插在文首。"""
        self.input.setPlainText(text)
        self.input.moveCursor(QTextCursor.End)

    # ---- 默认：Enter 只换行 ----

    def test_enter_inserts_a_newline_and_does_not_send(self) -> None:
        self._type("第一行")
        _press(self.input, Qt.Key_Return)
        self.assertEqual(self.sent, 0, "回车不许发消息")
        self.assertEqual(self.input.toPlainText(), "第一行\n")

    def test_shift_enter_also_inserts_a_newline(self) -> None:
        self._type("第一行")
        _press(self.input, Qt.Key_Return, Qt.ShiftModifier)
        self.assertEqual(self.sent, 0)
        self.assertIn("\n", self.input.toPlainText())

    def test_ctrl_enter_is_no_longer_a_send_shortcut(self) -> None:
        self._type("第一行")
        _press(self.input, Qt.Key_Return, Qt.ControlModifier)
        self.assertEqual(self.sent, 0, "1.5.12 起 Ctrl+Enter 不再发送")

    def test_keypad_enter_behaves_like_return(self) -> None:
        self._type("x")
        _press(self.input, Qt.Key_Enter)
        self.assertEqual(self.sent, 0)
        self.assertIn("\n", self.input.toPlainText())

    # ---- Alt+S 发送 ----

    def test_alt_s_sends(self) -> None:
        self._type("你好")
        _press(self.input, Qt.Key_S, Qt.AltModifier, "s")
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.input.toPlainText(), "你好", "Alt+S 不该改动正文")

    def test_plain_s_is_still_typing(self) -> None:
        _press(self.input, Qt.Key_S, Qt.NoModifier, "s")
        self.assertEqual(self.sent, 0, "不带 Alt 的 s 是打字")

    # ---- 用户自己打开"Enter 直接发送" ----

    def test_enter_sends_when_the_user_enables_it(self) -> None:
        self.input.send_with_enter = True
        self._type("好")
        _press(self.input, Qt.Key_Return)
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.input.toPlainText(), "好", "发送不该顺手插一个换行")

    def test_shift_enter_still_wraps_when_enter_sends(self) -> None:
        self.input.send_with_enter = True
        self._type("好")
        _press(self.input, Qt.Key_Return, Qt.ShiftModifier)
        self.assertEqual(self.sent, 0)
        self.assertIn("\n", self.input.toPlainText())


class TestSendOptionMigration(unittest.TestCase):
    """``send_with_enter`` 默认 False，且老配置要被强制改过来。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")

    def _write(self, payload: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def test_default_is_enter_wraps(self) -> None:
        self.assertFalse(Settings().send_with_enter)
        self.assertGreaterEqual(Settings().version, 3)

    def test_old_config_with_enter_send_is_forced_off(self) -> None:
        self._write({"version": 2, "send_with_enter": True, "user_name": "张三"})
        loaded = Settings.load(self.path)
        self.assertFalse(loaded.send_with_enter, "老配置存的是原版默认值，必须迁掉")
        # ★ 这里原来写死 ``assertEqual(loaded.version, 3)``，1.8.23 把版本提到 4
        #   之后就一直红着。断言的本意是"迁移链跑到了最新"，所以对着当前
        #   默认值比 —— 以后再加版本也不用手改这条。
        self.assertEqual(loaded.version, Settings().version)

    def test_old_config_without_version_is_forced_off_too(self) -> None:
        self._write({"send_with_enter": True})
        self.assertFalse(Settings.load(self.path).send_with_enter)

    def test_user_choice_after_upgrade_is_kept(self) -> None:
        """迁过一次之后，用户自己再打开开关不许被覆盖。"""
        self._write({"version": 3, "send_with_enter": True})
        self.assertTrue(Settings.load(self.path).send_with_enter)


if __name__ == "__main__":
    unittest.main()
