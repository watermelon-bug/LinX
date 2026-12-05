"""Windows 原生标题去后缀（§2.148）。

用户：`标题栏显示不全` —— 真因是 Windows 平台插件把 ``applicationDisplayName``
追加到了每个窗口的原生标题后面（``QWindowsWindow::formatWindowTitle()``）：

    Qt windowTitle()      = '与多人对话中---(在线人数: 2)'
    原生 GetWindowTextW() = '与多人对话中---(在线人数: 2) - 邻讯'

这几条的判据分两层：
  * **纯逻辑层**（不依赖窗口系统）：哪些平台该动手、什么时候该跳过；
  * **真窗口层**（``QT_QPA_PLATFORM=windows`` 才有原生标题）：装过滤器之后
    ``GetWindowTextW`` 必须与 ``windowTitle()`` 逐字相同。

★ 注意：``offscreen`` 平台下 ``SetWindowTextW`` 没有意义（压根没有 HWND），
所以真窗口那几条在别的平台会自动 skip —— 别把它们写成"必须跑过"。
"""

from __future__ import annotations

import ctypes
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from linx.ui import wintitle  # noqa: E402


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _native_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


class TestSkipRules(unittest.TestCase):
    """纯逻辑：不该动手的地方必须安静地什么都不做。"""

    def test_non_window_widget_is_ignored(self) -> None:
        _qapp()
        child = QWidget(None)
        child.setWindowTitle("子控件")
        child.resize(10, 10)
        # 不是顶层窗口 ⇒ 直接返回，不抛异常
        wintitle.strip_app_suffix(child)

    def test_none_is_ignored(self) -> None:
        _qapp()
        wintitle.strip_app_suffix(None)          # 不抛就是通过

    def test_install_is_idempotent(self) -> None:
        app = _qapp()
        wintitle.install(app)
        first = wintitle._guard                 # noqa: SLF001
        wintitle.install(app)
        self.assertIs(wintitle._guard, first)   # noqa: SLF001 - 不重复装


@unittest.skipUnless(
    sys.platform.startswith("win") and os.environ.get("QT_QPA_PLATFORM") == "windows",
    "原生标题要 windows 平台插件才有",
)
class TestNativeTitle(unittest.TestCase):
    """真窗口：装过滤器后原生标题 = windowTitle()，**不带** " - 邻讯"。"""

    def setUp(self) -> None:
        self.app = _qapp()
        self.app.setApplicationDisplayName("邻讯")
        wintitle.install(self.app)

    def test_suffix_is_stripped_on_a_plain_window(self) -> None:
        win = QWidget(None)
        win.setWindowTitle("设置")
        win.show()
        self.app.processEvents()
        native = _native_title(int(win.winId()))
        win.close()
        self.assertNotIn(wintitle.SUFFIX_SEPARATOR + "邻讯", native)
        self.assertEqual(native, "设置")

    def test_suffix_is_stripped_when_the_title_is_set_after_showing(self) -> None:
        """★ 最容易漏的一条：先 show（HWND 建好）再改标题。"""
        win = QWidget(None)
        win.setWindowTitle("临时")
        win.show()
        self.app.processEvents()
        win.setWindowTitle("查看聊天记录")
        self.app.processEvents()
        native = _native_title(int(win.winId()))
        win.close()
        self.assertEqual(native, "查看聊天记录")

    def test_offscreen_style_titles_are_untouched(self) -> None:
        """别把窗口标题本身改坏（我们只碰**原生**那一层）。"""
        win = QWidget(None)
        win.setWindowTitle("与多人对话中---(在线人数: 2)")
        win.show()
        self.app.processEvents()
        self.assertEqual(win.windowTitle(), "与多人对话中---(在线人数: 2)")
        win.close()


if __name__ == "__main__":                        # pragma: no cover
    unittest.main()
