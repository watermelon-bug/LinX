"""跨平台兼容性回归（README §2.45）。

这些用例在 Windows / Linux / macOS 上都能跑：需要"另一个平台"的分支用
``mock.patch.object(sys, "platform", ...)`` 临时改判定，而不是只靠 CI 矩阵。

三条固定的规矩（都是踩过或差点踩的）：

1. **平台分支不许抛异常**。非 Windows 上没有 ``ctypes.WinDLL`` /
   ``os.startfile``，用到它们的地方必须**先判断再调用**，判据是"属性存不存在"
   或 ``sys.platform``；写成 ``except OSError`` 拦不住 ``AttributeError``
   （``os.startfile`` 在 Linux 上就是 AttributeError —— 日志窗"打开文件夹"
   曾因此静默失效）。
2. **"不支持"要和"失败"分开报**。全局热键只有 Windows 有，Linux/macOS 上
   不能再提示"可能被其他程序占用"。
3. **配置/数据目录按平台约定走**：Windows ``%APPDATA%``、
   macOS ``~/Library/Application Support``、Linux XDG。
"""

from __future__ import annotations

import inspect
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _platform(value: str):
    return mock.patch.object(sys, "platform", value)


class TestConfigAndDataDirs(unittest.TestCase):
    """三个平台的目录约定（`store/config.py`）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def test_linux_uses_xdg(self) -> None:
        from linx.store import config as cfg

        with _platform("linux"), mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": os.path.join(self.root, "cfg"),
                "XDG_DATA_HOME": os.path.join(self.root, "data"),
            },
        ):
            self.assertEqual(cfg.config_dir(), os.path.join(self.root, "cfg", "linx"))
            self.assertEqual(cfg.data_dir(), os.path.join(self.root, "data", "linx"))

    def test_linux_falls_back_to_dot_config(self) -> None:
        from linx.store import config as cfg

        with _platform("linux"), mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": ""}
        ), mock.patch(
            "os.path.expanduser", lambda p: p.replace("~", self.root)
        ):
            # 空字符串在 Python 里是 falsy ⇒ 走 "~/.config" 兜底
            self.assertEqual(
                os.path.normpath(cfg.config_dir()),
                os.path.normpath(os.path.join(self.root, ".config", "linx")),
            )
            self.assertEqual(
                os.path.normpath(cfg.data_dir()),
                os.path.normpath(os.path.join(self.root, ".local", "share", "linx")),
            )

    def test_macos_uses_library_application_support(self) -> None:
        from linx.store import config as cfg

        with _platform("darwin"), mock.patch(
            "os.path.expanduser", lambda p: p.replace("~", self.root)
        ):
            # 期望值用 normpath 归一 —— 这个断言验的是"落到哪个目录"，
            # 不是"分隔符是 / 还是 \"（macOS 分支的字符串里带正斜杠）
            expected = os.path.normpath(
                os.path.join(self.root, "Library", "Application Support", "LinX")
            )
            self.assertEqual(os.path.normpath(cfg.config_dir()), expected)
            self.assertEqual(os.path.normpath(cfg.data_dir()), expected)

    def test_windows_uses_appdata(self) -> None:
        from linx.store import config as cfg

        appdata = os.path.join(self.root, "Roaming")
        local = os.path.join(self.root, "Local")
        with _platform("win32"), mock.patch.dict(
            os.environ, {"APPDATA": appdata, "LOCALAPPDATA": local}
        ):
            self.assertEqual(cfg.config_dir(), os.path.join(appdata, "LinX"))
            self.assertEqual(cfg.data_dir(), os.path.join(local, "LinX"))


class TestFontFacesPerPlatform(unittest.TestCase):
    def test_faces(self) -> None:
        from linx.ui import theme

        with _platform("win32"):
            # §2.61：**宋体必须排第一**。原版是 VCL 应用，中文系统上 FaceName
            # 就是「宋体」，连数字/英文也是宋体字形（`LinX.zip`、`172.x`
            # 都带衬线）。以前写的 `["Tahoma", "SimSun"]` 让拉丁落 Tahoma
            # （无衬线、还更窄），和原版的中西文混排完全不同形 —— 用户反馈
            # "字体又小又丑"里，一半就是这条造成的。
            self.assertEqual(theme._default_font_faces(), ["SimSun", "Tahoma"])
        with _platform("darwin"):
            self.assertEqual(theme._default_font_faces()[0], "PingFang SC")
        with _platform("linux"):
            faces = theme._default_font_faces()
        self.assertIn("Noto Sans CJK SC", faces)
        # CSS 写法要能直接塞进 QSS：带空格的族名加引号 + 兜底 sans-serif
        with _platform("linux"):
            css = theme._default_font_family()
        self.assertIn('"Noto Sans CJK SC"', css)
        self.assertTrue(css.endswith("sans-serif"))


class TestRevealInFileManager(unittest.TestCase):
    """`widgets.reveal_in_file_manager` 的三条分支（§2.45 的起因）。"""

    def test_linux_uses_xdg_open(self) -> None:
        from linx.ui.widgets import reveal_in_file_manager

        target = os.path.join(tempfile.gettempdir(), "某目录", "图.png")
        with _platform("linux"), mock.patch("subprocess.Popen") as popen:
            reveal_in_file_manager(target)
        argv = popen.call_args[0][0]
        self.assertEqual(argv[0], "xdg-open")
        # 定位文件 → 打开它所在的目录
        self.assertEqual(argv[1], os.path.dirname(target))

    def test_macos_uses_open_reveal(self) -> None:
        from linx.ui.widgets import reveal_in_file_manager

        with _platform("darwin"), mock.patch("subprocess.Popen") as popen:
            reveal_in_file_manager("/tmp/a.png")
        self.assertEqual(popen.call_args[0][0][:2], ["open", "-R"])

    @unittest.skipUnless(os.name == "nt", "os.startfile 只有 Windows 提供")
    def test_windows_uses_startfile_or_explorer(self) -> None:
        from linx.ui.widgets import reveal_in_file_manager

        with _platform("win32"), mock.patch("os.startfile", create=True) as startfile, mock.patch(
            "subprocess.Popen"
        ) as popen:
            reveal_in_file_manager("/tmp/not-a-real-dir")
        # 目录 → startfile；文件 → explorer /select,
        self.assertTrue(startfile.called or popen.called)

    def test_never_raises(self) -> None:
        """打开失败必须静默 —— 打包版无控制台，抛出去就是"点了没反应"。"""
        from linx.ui.widgets import reveal_in_file_manager

        with _platform("linux"), mock.patch(
            "subprocess.Popen", side_effect=OSError("没有 xdg-open")
        ):
            reveal_in_file_manager("/tmp/a.png")  # 不抛就算过


class TestLogViewerOpenDir(unittest.TestCase):
    """回归 §2.45 的真 bug：日志窗"打开文件夹"用了 Windows 专有的 os.startfile。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "cfg")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            os.makedirs(os.environ[key], exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_open_dir_goes_through_reveal_helper(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        from linx.ui.log_viewer import LogViewer

        viewer = LogViewer()
        try:
            with mock.patch(
                "linx.ui.widgets.reveal_in_file_manager"
            ) as reveal:
                viewer._open_dir()  # noqa: SLF001
        finally:
            viewer.deleteLater()
        from linx.store.config import data_dir

        self.assertTrue(reveal.called)
        self.assertEqual(os.path.normpath(reveal.call_args[0][0]), os.path.normpath(data_dir()))

    def test_open_dir_does_not_call_startfile(self) -> None:
        from linx.ui.log_viewer import LogViewer

        src = inspect.getsource(LogViewer._open_dir)  # noqa: SLF001
        # 只看"调用"，注释里提到 os.startfile 是允许的（相反，注释就该写清楚原因）
        self.assertNotIn(
            "os.startfile(", src, "os.startfile 是 Windows 专有，跨平台会 AttributeError"
        )


class TestHotkeySupport(unittest.TestCase):
    def test_supported_matches_platform(self) -> None:
        from linx.ui import hotkey

        self.assertEqual(hotkey.supported(), hotkey._USER32 is not None)  # noqa: SLF001
        self.assertEqual(hotkey.supported(), sys.platform.startswith("win"))

    def test_degrades_without_user32(self) -> None:
        """把 user32 抹掉（等价于非 Windows）：解析与注册都只能"安静地失败"。"""
        from linx.ui import hotkey

        with mock.patch.object(hotkey, "_USER32", None):
            self.assertFalse(hotkey.supported())
            self.assertIsNone(hotkey.parse_accel("Ctrl+Alt+A"))
            keys = hotkey.GlobalHotkeys()
            try:
                self.assertFalse(keys.register("shot", "Ctrl+Alt+A"))
            finally:
                keys.deleteLater()

    def test_main_window_logs_platform_reason(self) -> None:
        """不支持时主窗要说明"平台不支持"，不能再说"被其他程序占用"。"""
        from linx.ui import main_window

        src = inspect.getsource(main_window.MainWindow._register_screenshot_hotkey)  # noqa: SLF001
        self.assertIn("hotkey.supported()", src)
        self.assertIn("当前平台不支持", src)


if __name__ == "__main__":
    unittest.main()
