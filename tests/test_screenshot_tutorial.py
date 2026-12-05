"""截图教程（官网帮助页）功能的回归测试。

覆盖教程四步对应的四块实现（README §2.27）：

  1. 方式二截图热键 —— ``linx.ui.hotkey``（parse_accel / GlobalHotkeys）
     与设置项三件套（``config.Settings`` / ``settings_dialog``）；
  2. 选区工具条 —— ``ScreenshotOverlay._bar_layout`` / ``_bar_button_at``
     / ``_run_bar_action``（编辑图片 / 保存 / 取消 / 确定完成）；
  3. 编辑图片对话框 —— ``ScreenshotPreview``（双色左/右键、形状+填充、
     橡皮擦、画笔）；
  4. ~~双击图片查看编辑~~ —— 已按用户要求**整套删除**，这里只留反向断言
     （不许再出现 ``imageActivated``、不许再有"温馨提醒"提示行）。

全部离屏（``QT_QPA_PLATFORM=offscreen``）跑；**不真弹模态框**：
涉及 ``QFileDialog`` / ``QMessageBox`` 的路径（保存）只测不触发。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.model.message import Direction, Message, MessageKind  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.store.config import Settings, SettingsManager  # noqa: E402
from linx.ui.hotkey import GlobalHotkeys, parse_accel  # noqa: E402
from linx.ui.screenshot import ScreenshotOverlay, ScreenshotPreview  # noqa: E402

try:  # 与 hotkey.py 同一判定：非 Windows 下 parse_accel 恒 None
    import ctypes

    _IS_WINDOWS = hasattr(ctypes, "WinDLL")
except ImportError:  # pragma: no cover
    _IS_WINDOWS = False


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _mouse_event(etype: QEvent.Type, pos: QPointF, button, buttons) -> QMouseEvent:
    return QMouseEvent(etype, pos, pos, button, buttons, Qt.NoModifier)


def _press(widget, pos: QPointF, button: Qt.MouseButton) -> None:
    """向控件投递一次按键事件（走 notify → 事件过滤器照常生效）。"""
    QApplication.sendEvent(widget, _mouse_event(QEvent.MouseButtonPress, pos, button, button))


def _move(widget, pos: QPointF) -> None:
    QApplication.sendEvent(
        widget, _mouse_event(QEvent.MouseMove, pos, Qt.NoButton, Qt.LeftButton)
    )


def _release(widget, pos: QPointF, button: Qt.MouseButton) -> None:
    QApplication.sendEvent(
        widget, _mouse_event(QEvent.MouseButtonRelease, pos, button, Qt.NoButton)
    )


class _FakeHistory:
    path = ""


class _FakeApp:
    """SettingsDialog 只需要 settings / update_settings / stats / history。"""

    def __init__(self) -> None:
        self.settings = Settings()
        self.history = _FakeHistory()

    def update_settings(self, **kwargs) -> None:
        for key, value in kwargs.items():
            setattr(self.settings, key, value)

    def stats(self) -> dict:
        return {"peers": 0, "messages": 0, "transfers": 0}


# ==========================================================================
# 1. 截图热键
# ==========================================================================


@unittest.skipUnless(_IS_WINDOWS, "parse_accel 依赖 Win32 虚拟键码")
class TestParseAccel(unittest.TestCase):
    def test_valid_combos(self) -> None:
        cases = {
            "Ctrl+Alt+A": (0x0002 | 0x0001, 0x41),
            "ctrl+shift+f5": (0x0002 | 0x0004, 0x70 + 5 - 1),
            "Alt+9": (0x0001, 0x39),
            "F12": (0, 0x70 + 12 - 1),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_accel(text), expected, text)

    def test_invalid(self) -> None:
        for text in (
            "", "Ctrl", "Ctrl+Space", "Ctrl+Alt+F25",
            "Ctrl+Alt+", "++A", "Ctrl++A",
        ):
            self.assertIsNone(parse_accel(text), text)


class TestGlobalHotkeys(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.hotkeys = GlobalHotkeys()
        self.addCleanup(self.hotkeys.unregister_all)

    @unittest.skipUnless(_IS_WINDOWS, "RegisterHotKey 仅 Windows")
    def test_register_unregister(self) -> None:
        # F22~F24 几乎不会被别的程序占；全被占就当环境噪声跳过
        registered = False
        for accel in ("Ctrl+Alt+F23", "Ctrl+Alt+F24", "Ctrl+Shift+F22"):
            if self.hotkeys.register("screenshot", accel):
                registered = True
                break
        if not registered:
            self.skipTest("候选热键全部被占用")
        self.assertEqual(self.hotkeys.active_names(), ["screenshot"])
        self.hotkeys.unregister("screenshot")
        self.assertEqual(self.hotkeys.active_names(), [])

    def test_register_invalid_accel_fails(self) -> None:
        self.assertFalse(self.hotkeys.register("screenshot", "not a hotkey"))
        self.assertEqual(self.hotkeys.active_names(), [])

    def test_unregister_unknown_is_safe(self) -> None:
        self.hotkeys.unregister("nothing")
        self.hotkeys.unregister_all()  # 不抛异常即可


class TestScreenshotConfigFields(unittest.TestCase):
    """字符串表 18696/18698/18700 的三个设置项：roundtrip 落盘。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")

    def test_defaults(self) -> None:
        s = Settings()
        self.assertEqual(s.screenshot_hotkey, "")
        self.assertFalse(s.screenshot_hide_window)
        self.assertEqual(s.screenshot_hide_delay_ms, 220)

    def test_roundtrip(self) -> None:
        first = SettingsManager(path=self.path)
        first.update(
            screenshot_hotkey="Ctrl+Alt+X",
            screenshot_hide_window=True,
            screenshot_hide_delay_ms=500,
        )
        first.flush()  # 防抖是异步的，测试里直接落盘

        second = SettingsManager(path=self.path)
        self.assertEqual(second.settings.screenshot_hotkey, "Ctrl+Alt+X")
        self.assertTrue(second.settings.screenshot_hide_window)
        self.assertEqual(second.settings.screenshot_hide_delay_ms, 500)

    def test_unknown_keys_ignored(self) -> None:
        manager = SettingsManager(path=self.path)
        manager.update(screenshot_hotkey="Ctrl+Alt+Z", bogus_field="x")
        self.assertEqual(manager.settings.screenshot_hotkey, "Ctrl+Alt+Z")


class TestSettingsDialogScreenshot(unittest.TestCase):
    """设置窗里的三项要能读出来、也能写回去（getattr 容错路径）。"""

    def setUp(self) -> None:
        _qapp()
        from linx.ui.settings_dialog import SettingsDialog

        self.app = _FakeApp()
        self.dialog = SettingsDialog(self.app, palette=None, parent=None)

    def test_load_defaults(self) -> None:
        self.assertEqual(self.dialog.screenshot_hotkey.text(), "")
        self.assertFalse(self.dialog.screenshot_hide_window.isChecked())
        self.assertEqual(self.dialog.screenshot_hide_delay_ms.value(), 220)

    def test_apply_writes_back(self) -> None:
        self.dialog.screenshot_hotkey.setText(" Ctrl+Alt+S ")
        self.dialog.screenshot_hide_window.setChecked(True)
        self.dialog.screenshot_hide_delay_ms.setValue(800)
        self.dialog._apply()
        self.assertEqual(self.app.settings.screenshot_hotkey, "Ctrl+Alt+S")
        self.assertTrue(self.app.settings.screenshot_hide_window)
        self.assertEqual(self.app.settings.screenshot_hide_delay_ms, 800)


# ==========================================================================
# 2. 选区下方工具条
# ==========================================================================


class TestOverlayToolbar(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.overlay = ScreenshotOverlay()
        self.overlay.set_region(QRect(40, 40, 160, 100))
        self.captured: list[QImage] = []
        self.cancelled: list[bool] = []
        self.edited: list[QImage] = []
        self.overlay.captured.connect(self.captured.append)
        self.overlay.cancelled.connect(lambda: self.cancelled.append(True))
        self.overlay.editRequested.connect(self.edited.append)

    def test_four_buttons_below_region(self) -> None:
        bar, rects = self.overlay._bar_layout()
        self.assertIsNotNone(bar)
        self.assertEqual(len(rects), 4)
        region = self.overlay.region()
        assert region is not None and bar is not None
        # 教程："点击截图区域**下方**的编辑图片按钮" —— 默认在选区下方
        self.assertGreaterEqual(bar.top(), region.bottom() + 1)
        # 文案与教程/原版一致
        self.assertEqual(
            ScreenshotOverlay.BAR_ACTIONS,
            ("编辑图片", "保存", "取消", "确定完成"),
        )

    def test_button_hit_testing(self) -> None:
        _, rects = self.overlay._bar_layout()
        for index, rect in enumerate(rects):
            self.assertEqual(self.overlay._bar_button_at(rect.center()), index)
        self.assertEqual(self.overlay._bar_button_at(QPoint(0, 0)), -1)

    def test_cancel_action(self) -> None:
        self.assertEqual(ScreenshotOverlay.BAR_ACTIONS[2], "取消")
        self.overlay._run_bar_action(2)
        self.assertEqual(self.cancelled, [True])

    def test_edit_action_emits_image(self) -> None:
        # 「编辑图片」是第 1 颗；它会 close()（WA_DeleteOnClose），放最后测
        self.assertEqual(ScreenshotOverlay.BAR_ACTIONS[0], "编辑图片")
        self.overlay._run_bar_action(0)
        self.assertEqual(len(self.edited), 1)
        self.assertFalse(self.edited[0].isNull())

    def test_confirm_action_emits_capture(self) -> None:
        self.assertEqual(ScreenshotOverlay.BAR_ACTIONS[3], "确定完成")
        self.overlay._run_bar_action(3)
        self.assertEqual(len(self.captured), 1)
        self.assertFalse(self.captured[0].isNull())


# ==========================================================================
# 3. 编辑图片对话框
# ==========================================================================


class TestScreenshotPreview(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        base = QImage(80, 60, QImage.Format_RGB32)
        base.fill(0xFFFFFFFF)
        self.dialog = ScreenshotPreview(base)

    def _at(self, x: int, y: int) -> QPointF:
        """图像坐标 → 画布坐标。

        ★ 1.9.53（§2.206）：画布是 ``QLabel`` + ``AlignCenter``，pixmap 在标签里
        **居中**画；以前测试直接把画布坐标当图像坐标使（正好也是那个 bug），
        现在必须换算，否则断言测的是"错位后的位置"。
        """
        c = self.dialog.canvas
        pm = c.pixmap()
        if pm is None or pm.width() == 0:
            return QPointF(x, y)
        ox = (c.width() - pm.width()) / 2.0
        oy = (c.height() - pm.height()) / 2.0
        sx = pm.width() / max(1, self.dialog._image.width())
        sy = pm.height() / max(1, self.dialog._image.height())
        return QPointF(ox + x * sx, oy + y * sy)

    def test_tools_match_original(self) -> None:
        keys = tuple(key for key, _, _ in self.dialog.TOOLS)
        self.assertEqual(
            keys, ("pen", "brush", "eraser", "rect", "roundrect", "ellipse", "arrow")
        )
        names = tuple(name for _, name, _ in self.dialog.TOOLS)
        # 名字照抄原版字符串表：7607 刷子 / 24528 橡皮擦 / 34219 矩形…
        for expected in ("画笔", "刷子", "橡皮擦", "矩形", "圆角矩形", "椭圆", "箭头"):
            self.assertIn(expected, names)

    def test_fill_modes(self) -> None:
        self.assertEqual(
            tuple(key for key, _ in self.dialog.FILLS),
            ("none", "solid", "gradient"),
        )

    def test_send_label_view_mode(self) -> None:
        self.assertEqual(self.dialog.send_btn.text(), "发送")
        img = QImage(10, 10, QImage.Format_RGB32)
        viewer = ScreenshotPreview(img, send_label="关闭")
        self.assertEqual(viewer.send_btn.text(), "关闭")

    def test_color_chips_left_right(self) -> None:
        # 教程："左键点击颜色设置成前景色，右键点击颜色设置成背景色"
        chips = list(self.dialog._chip_colors)
        self.assertTrue(chips)
        chip = chips[0]
        color = self.dialog._chip_colors[chip]
        _press(chip, QPointF(5, 5), Qt.LeftButton)
        self.assertEqual(self.dialog._fg, color)
        _press(chip, QPointF(5, 5), Qt.RightButton)
        self.assertEqual(self.dialog._bg, color)

    @staticmethod
    def _pixel(image: QImage, x: int, y: int) -> int:
        return image.pixelColor(x, y).rgba()

    def test_editor_shows_the_image_at_native_size(self) -> None:
        """★★ 1.9.58（§2.212）：编辑窗按**图片尺寸**开窗，不许把图缩得比聊天区还小。

        以前不设初始尺寸，窗口按 sizeHint 开，画布只有 320×200 的最小高度
        ⇒ 1280×868 的图被等比缩成 640×434，用户原话「图片缩得很小，还不如在
        聊天显示区里看到的图片大」。
        """
        img = QImage(300, 200, QImage.Format_RGB32)
        img.fill(0xFF224466)
        dlg = ScreenshotPreview(img)
        dlg.show()
        for _ in range(8):
            _qapp().processEvents()
        pix = dlg.canvas.pixmap()
        self.assertIsNotNone(pix, "画布上没有 pixmap")
        self.assertEqual(
            (pix.width(), pix.height()), (300, 200),
            f"小图被缩成了 {pix.width()}x{pix.height()}",
        )
        dlg.close()

    def test_mouse_maps_through_the_centering_offset(self) -> None:
        """★★ 1.9.53（§2.206）：画布是 QLabel+AlignCenter，pixmap **居中**画。

        以前 `_map_point` 直接把控件坐标当图像坐标（只按尺寸比缩放），于是
        「标注点」和「鼠标落点」整体错开一个居中偏移 —— 用户原话
        「编辑点和鼠标落点不是一个位置」。
        """
        self.dialog.resize(760, 560)
        self.dialog.show()
        for _ in range(6):
            _qapp().processEvents()
        canvas = self.dialog.canvas
        pix = canvas.pixmap()
        self.assertIsNotNone(pix, "画布上没有 pixmap")
        ox = (canvas.width() - pix.width()) // 2
        oy = (canvas.height() - pix.height()) // 2
        # 图的左上角 ↔ 图像 (0,0)
        self.assertEqual(self.dialog._map_point(QPoint(ox, oy)), QPoint(0, 0))
        # 画布中心 ↔ 图像中心（允许 ±2 像素的取整误差）
        mid = self.dialog._map_point(
            QPoint(canvas.width() // 2, canvas.height() // 2)
        )
        self.assertLessEqual(
            abs(mid.x() - self.dialog._image.width() // 2), 2,
            f"横向错位：{mid.x()} vs {self.dialog._image.width() // 2}",
        )
        self.assertLessEqual(
            abs(mid.y() - self.dialog._image.height() // 2), 2,
            f"纵向错位：{mid.y()} vs {self.dialog._image.height() // 2}",
        )
        self.dialog.close()

    def test_rect_shape_solid_fill(self) -> None:
        self.dialog._set_tool("rect")
        self.dialog._set_fill("solid")
        canvas = self.dialog.canvas
        _press(canvas, self._at(10, 10), Qt.LeftButton)
        _release(canvas, self._at(50, 40), Qt.LeftButton)
        drawn = self.dialog.result_image()
        # 描边 = 前景色，实心填充 = 背景色（渐变才是前景→背景）
        self.assertEqual(self._pixel(drawn, 30, 25), QColor(self.dialog._bg).rgba())
        self.assertEqual(self._pixel(drawn, 10, 25), QColor(self.dialog._fg).rgba())

    def test_pen_draws_on_move(self) -> None:
        self.dialog._set_tool("pen")
        self.dialog._set_width(5)
        canvas = self.dialog.canvas
        _press(canvas, self._at(20, 20), Qt.LeftButton)
        _move(canvas, self._at(60, 20))
        _release(canvas, self._at(60, 20), Qt.LeftButton)
        drawn = self.dialog.result_image()
        self.assertEqual(
            self._pixel(drawn, 40, 20), QColor(self.dialog._fg).rgba()
        )

    def test_eraser_uses_bg_color(self) -> None:
        self.dialog._set_tool("pen")
        self.dialog._set_width(5)
        canvas = self.dialog.canvas
        _press(canvas, self._at(20, 20), Qt.LeftButton)
        _move(canvas, self._at(60, 20))
        _release(canvas, self._at(60, 20), Qt.LeftButton)
        self.dialog._set_tool("eraser")
        _press(canvas, self._at(40, 20), Qt.LeftButton)
        _move(canvas, self._at(41, 20))
        _release(canvas, self._at(41, 20), Qt.LeftButton)
        drawn = self.dialog.result_image()
        self.assertEqual(
            self._pixel(drawn, 40, 20), QColor(self.dialog._bg).rgba()
        )

    def test_undo_restores(self) -> None:
        base = QImage(self.dialog.result_image())
        self.dialog._set_tool("pen")
        self.dialog._set_width(5)
        canvas = self.dialog.canvas
        _press(canvas, self._at(20, 20), Qt.LeftButton)
        _move(canvas, self._at(60, 20))
        _release(canvas, self._at(60, 20), Qt.LeftButton)
        self.dialog._undo()
        restored = self.dialog.result_image()
        for x in range(0, 80, 8):
            for y in range(0, 60, 8):
                self.assertEqual(
                    self._pixel(restored, x, y), self._pixel(base, x, y)
                )


# ==========================================================================
# 4. 「双击图片查看/编辑」已整套移除（原字符串表 26454）
# ==========================================================================


class TestMessageViewImageDoubleClickRemoved(unittest.TestCase):
    """反向断言：这个功能**被删掉**本身就是需求。

    用户原话：「温馨提醒：双击图片可查看和编辑图片内容！所有的这个都去掉
    不需要这个功能，相关代码也删掉」。谁把它加回来，这几条用例就会红。
    """

    def setUp(self) -> None:
        _qapp()
        from linx.ui.message_view import MessageView
        from linx.ui.theme import SKINS

        self.MessageView = MessageView
        self.palette = SKINS["linx"] if "linx" in SKINS else list(SKINS.values())[0]

        self.view = MessageView(self.palette)
        self.view.resize(320, 480)
        self.view.show()
        QApplication.processEvents()

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.image_path = os.path.join(self.tmp.name, "img.png")
        image = QImage(60, 40, QImage.Format_RGB32)
        image.fill(0xFF00FF00)
        self.assertTrue(image.save(self.image_path, "PNG"))

    def _append_image_message(self) -> Message:
        msg = Message(
            peer_ip="1.2.3.4",
            kind=MessageKind.IMAGE,
            direction=Direction.IN,
            attachments=[
                Attachment(
                    file_id=1,
                    name="img.png",
                    local_path=self.image_path,
                    size=100,
                )
            ],
        )
        self.view.append_message(msg, "tester")
        QApplication.processEvents()
        return msg

    def _image_cursor(self):
        from PySide6.QtGui import QTextCursor

        doc = self.view.document()
        for index in range(doc.characterCount()):
            cursor = QTextCursor(doc)
            cursor.setPosition(index)
            if cursor.charFormat().isImageFormat():
                return cursor
        self.fail("文档里没有图片字符")

    def test_no_hint_line_after_image(self) -> None:
        # 原版字符串表 26454：'温馨提醒：双击图片可查看和编辑图片内容！'
        self._append_image_message()
        text = self.view.plain_text()
        self.assertNotIn("温馨提醒", text)
        self.assertNotIn("双击图片", text)

    def test_image_activated_signal_is_gone(self) -> None:
        self.assertFalse(hasattr(self.view, "imageActivated"))

    def test_chat_window_has_no_double_click_viewer(self) -> None:
        """§2.42 的约束还在：**双击**那条入口不许回来。

        看图/标注改由右键菜单项「查看和编辑图片内容」按需打开（§2.72），
        用的是 ``_show_image_content`` —— 按需触发，不干扰选词。
        """
        from linx.ui import chat_window as _cw

        self.assertFalse(hasattr(_cw.ChatWindow, "_view_image"))
        self.assertTrue(callable(getattr(_cw.ChatWindow, "_show_image_content", None)))

    def test_double_click_opens_the_image_editor(self) -> None:
        """★ 1.9.75（§2.229）：双击图片**要**打开「查看和编辑图片内容」。

        这条原来是"不许弹模态框"（§2.42），但 **§2.170 / 1.9.29** 用户明确要求
        "单聊和群聊都加入双击接收区图片进入查看和编辑图片内容" —— 两个结论
        互相矛盾。旧断言在离屏/真机下都会**卡死在模态框里**（整份测试套件
        跑不完就是这么来的）。现在改成钉新行为：双击命中图片 ⇒ 真的起来一个
        模态查看器，并把它关掉。
        """
        self._append_image_message()
        pos = self.view.cursorRect(self._image_cursor()).center()
        event = QMouseEvent(
            QEvent.MouseButtonDblClick,
            QPointF(pos),
            QPointF(pos),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.view.mouseDoubleClickEvent(event)
        QApplication.processEvents()
        dlg = getattr(self.view, "_image_content_dialog", None)
        self.assertIsNotNone(dlg, "双击图片没打开查看/编辑窗（§2.170）")
        # ★ 1.9.75：**非模态**（§2.74）—— 模态会把调用方事件循环吞掉
        self.assertTrue(dlg.isVisible(), "查看/编辑窗没显示")
        dlg.close()
        QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
