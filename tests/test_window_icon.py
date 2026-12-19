"""任务栏 / 窗口图标：顶层窗口必须都用同一个应用图标。

用户 2026-12-19：LinX 运行一段时间后任务栏图标从蓝底白气泡变成系统默认的
“通用程序”图标。根因：只有主窗 ``setWindowIcon``，``QApplication.windowIcon()``
为空、聊天窗等顶层窗口自身的 ``windowIcon()`` 也是空的 —— 切到它们时 Windows
任务栏按钮退回系统兜底图标。修复：设应用级图标 + 同步所有顶层窗口。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401

    HAS_QT = True
except ImportError:  # pragma: no cover
    HAS_QT = False


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过界面测试")
class TestWindowIcon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            path = os.path.join(self.tmp.name, key.lower())
            os.makedirs(path, exist_ok=True)
            os.environ[key] = path

        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])

        from linx.core.application import LinxApp

        self.app = LinxApp()
        from linx.ui.main_window import MainWindow

        self.win = MainWindow(self.app)

    def tearDown(self) -> None:
        try:
            self.win._force_quit = True  # noqa: SLF001
            self.win.close()
        finally:
            try:
                self.app.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self.tmp.cleanup()

    def test_app_and_top_level_windows_share_the_app_icon(self) -> None:
        from PySide6.QtWidgets import QApplication

        app_icon = QApplication.windowIcon()
        self.assertFalse(app_icon.isNull(), "QApplication 必须有应用图标")
        self.assertFalse(self.win.windowIcon().isNull())
        self.assertEqual(self.win.windowIcon().cacheKey(), app_icon.cacheKey())

        chat = self.win.open_chat("192.168.1.55", focus=False)
        try:
            self.assertFalse(
                chat.windowIcon().isNull(),
                "聊天窗没有图标 → 切到它时任务栏会退回系统默认图标",
            )
            self.assertEqual(chat.windowIcon().cacheKey(), app_icon.cacheKey())
        finally:
            chat.close()

    def test_theme_switch_refreshes_app_icon_and_new_windows(self) -> None:
        from PySide6.QtWidgets import QApplication

        before = QApplication.windowIcon().cacheKey()
        self.app.settings.skin = "apple_dark"
        self.win.apply_theme()
        after = QApplication.windowIcon().cacheKey()
        self.assertNotEqual(before, after, "换肤后应用图标应当重画")
        self.assertEqual(self.win.windowIcon().cacheKey(), after)

        chat = self.win.open_chat("192.168.1.56", focus=False)
        try:
            self.assertEqual(
                chat.windowIcon().cacheKey(), after,
                "换肤后新开的聊天窗应继承新图标",
            )
        finally:
            chat.close()
