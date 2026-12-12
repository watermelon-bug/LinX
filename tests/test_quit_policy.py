"""关窗口不许连程序一起退（1.10.13）。

真实故障（Linux）：主界面贴顶收起 → 打开单聊 → 关掉单聊窗 → 整个软件退出。
原因：收起时主窗被设成 ``Qt.Tool``（为了不占任务栏），而 Qt 的
``quitOnLastWindowClosed`` 只统计普通窗口，于是"最后一个普通窗口"变成聊天窗，
关掉它 Qt 就退出整个应用。
"""

from __future__ import annotations

import unittest


class _FakeApp:
    def __init__(self) -> None:
        self.quit_on_last = None

    def setQuitOnLastWindowClosed(self, value: bool) -> None:  # noqa: N802
        self.quit_on_last = value


class TestQuitPolicy(unittest.TestCase):
    def test_tray_available_never_quits_on_last_window(self) -> None:
        import main

        app = _FakeApp()
        quit_on_last = main.apply_quit_policy(app, tray_available=True)
        self.assertFalse(quit_on_last)
        self.assertFalse(app.quit_on_last)

    def test_without_tray_keeps_qt_default(self) -> None:
        import main

        app = _FakeApp()
        quit_on_last = main.apply_quit_policy(app, tray_available=False)
        self.assertTrue(quit_on_last)
        self.assertTrue(app.quit_on_last)


class TestLastWindowCloseDoesNotQuit(unittest.TestCase):
    """真跑一次 Qt：关掉最后一个窗口后，事件循环不该被要求退出。"""

    def test_closing_last_window_keeps_app_alive(self) -> None:
        import main
        from PySide6.QtWidgets import QApplication, QWidget

        qapp = QApplication.instance() or QApplication([])
        main.apply_quit_policy(qapp, tray_available=True)
        try:
            w = QWidget()
            w.show()
            w.close()
            qapp.processEvents()
            self.assertFalse(qapp.closingDown(), "关掉最后一个窗口后 Qt 不该准备退出")
        finally:
            main.apply_quit_policy(qapp, tray_available=True)


if __name__ == "__main__":
    unittest.main()
