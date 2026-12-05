"""图片消息右键菜单（README §2.72）。

原版在收到的图片上右键弹 7 项菜单，本项目**逐条对齐**（文案、顺序、分隔线
全部照原版 ``feiq.exe`` 的菜单字符串表）：::

    复制(C)
    ─────────────────
    复制成图片格式(B)
    ─────────────────
    查看和编辑图片内容(E)
    ─────────────────
    全选(A)
    ─────────────────
    消空内容(C)          ← 原版就是"消"，不是"清"
    ─────────────────
    另存为...(S)
    添加到表情库(T)      ← 与上一项之间**没有**分隔线

> 1.4.3~1.5.10 期间这里只有 4 项（用户当时要求去掉另外 3 项）；1.5.11 起按
> 用户新要求恢复成原版 7 项，``查看和编辑`` 走**菜单**触发，
> **双击**仍然不弹任何窗口（§2.42 那条约束没变）。

这里的测试有三类：
  * **命中判定** —— 只有真的点在图片上才认，点图片下方的空白不算（`QTextBrowser`
    的段落符也上报图片格式，只查 `isImageFormat()` 会误判）；
  * **菜单长相** —— 7 项、顺序、文案逐字、分隔线位置；动作真的连着处理函数
    （`QMenu.addAction(text, slot)` 的所有权归菜单，连错了不会报错只会静默没反应）；
  * **七个动作的行为** —— 剪贴板里是文件还是位图、另存为落盘、加到表情库时
    `.img`（LZW 压缩）要先转 PNG、全选/消空内容/看图窗口。

全部离屏跑；`QMenu.exec` / `QFileDialog` / `QMessageBox` / `ScreenshotPreview`
一律打桩，不真弹窗。

> ⚠️ offscreen 下**整模块**跑完，进程退出阶段可能 `Segmentation fault (139)`：
> `QApplication.clipboard().setImage()` 在这个平台析构时崩。断言本身全过
> （``Ran N tests ... OK``），按类/单条跑不触发，真机 ``QT_QPA_PLATFORM=windows``
> 也不复现。**判断这组是否通过看 "OK"，不要只看退出码。**
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu, QWidget  # noqa: E402

from linx.model.message import (  # noqa: E402
    Attachment,
    Direction,
    Message,
    MessageKind,
    MessageState,
)
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.message_view import MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

#: 真机样本：原版飞秋 3.0.0.1 发来的截图，落盘成了 `.img`（内容是 LZW! 压缩 DIB）。
#:
#: ★ 2026-11-08：原来写死 ``~/Desktop/images/linx-deaffc42-cab8d3b2.img``，
#: 系统重装后那个文件没了，四条用例静默跳过。现在**优先用工程内的 fixture**
#: （``tests/fixtures/linx-*.img``，随代码走，不会因为重装丢失），再退回
#: 桌面目录里的任意一张 —— 文件名带传输号，每次抓图都不同，不能写死一个。
def _find_lzw_sample() -> str:
    fixture_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
    desktop_dir = os.path.join(os.path.expanduser("~"), "Desktop", "images")
    for folder in (fixture_dir, desktop_dir):
        try:
            names = sorted(
                n
                for n in os.listdir(folder)
                if n.startswith("linx-") and n.endswith(".img")
            )
        except OSError:
            continue
        if names:
            return os.path.join(folder, names[0])
    return ""


LZW_SAMPLE = _find_lzw_sample()

#: 菜单的**逐字**文案（含助记字母），顺序即原版截图顺序。
#: 第 5 项是 ``消空内容``——原版字符串表里就是"消"，别"顺手改成"清"。
_MENU_TEXTS = [
    "复制(&C)",
    "复制成图片格式(&B)",
    "查看和编辑图片内容(&E)",
    "全选(&A)",
    "消空内容(&C)",
    "另存为...(&S)",       # 三个点在前、(&S) 在后 ⇒ 显示成 "另存为...(S)"
    "添加到表情库(&T)",
]

#: 分隔线出现在哪几项**之后**（1 基）。原版只有前 6 项之间有线，
#: ``另存为`` 与 ``添加到表情库`` 之间没有。
_SEPARATOR_AFTER = (1, 2, 3, 4, 5)


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _RecordingMenu(QMenu):
    """记下每次 ``exec()`` 的菜单实例，不真的弹（离屏里弹模态菜单会挂住）。"""

    captured: list["_RecordingMenu"] = []

    def exec(self, *args, **kwargs):  # noqa: A003 - 覆盖 Qt 同名方法
        _RecordingMenu.captured.append(self)
        return None


class _FakeHistory:
    """只提供「消空内容」游标那两条方法（§2.73），记下调用好断言。"""

    def __init__(self) -> None:
        self.cleared: Optional[tuple] = None

    def mark_view_cleared(self, peer_ip: str, ts=None) -> float:
        self.cleared = (peer_ip, ts)
        return 0.0

    def view_cleared_at(self, peer_ip: str) -> float:
        return 0.0


class _Host(QWidget):
    """给未绑定的 ``ChatWindow`` 方法当 ``self``。

    这些处理函数只用到 ``self.message_view`` 和 ``self`` 当对话框父窗口，
    拿真 ``ChatWindow`` 会连带拉起引擎/网络，没必要。转发方法一律在**调用时**
    才去 ``ChatWindow`` 上取（这样 ``patch.object(ChatWindow, ...)`` 才生效）。
    """

    def __init__(self, view: MessageView):
        super().__init__()
        from types import SimpleNamespace

        self.message_view = view
        self.systems: list[str] = []
        self.peer_ip = "1.2.3.4"
        self.history = _FakeHistory()
        #: 只喂 ``app.engine.history``，别的路径不该被这些用例碰到
        self.app = SimpleNamespace(engine=SimpleNamespace(history=self.history))
        # 文本流菜单用到的两条（只为不让 QMenu 构造期炸掉）
        self.load_more = lambda: None
        self._copy_all = lambda: None

    #: ``_image_menu`` / ``_message_menu`` 要读这两张表（生产里是 ChatWindow 的类属性）
    IMAGE_MENU_ENTRIES = ChatWindow.IMAGE_MENU_ENTRIES
    MESSAGE_MENU_ENTRIES = ChatWindow.MESSAGE_MENU_ENTRIES

    def append_system(self, text: str) -> None:
        self.systems.append(text)

    def clear_view(self):
        """照 ``ChatWindow.clear_view`` 的真实出口走，别用空 lambda 糊过去。"""
        return ChatWindow.clear_view(self)

    def _image_menu(self, uid: str, pos):
        return ChatWindow._image_menu(self, uid, pos)

    def _copy_image_file(self, uid: str):
        return ChatWindow._copy_image_file(self, uid)

    def _copy_image_bitmap(self, uid: str):
        return ChatWindow._copy_image_bitmap(self, uid)

    def _save_image_as(self, uid: str):
        return ChatWindow._save_image_as(self, uid)

    def _add_image_to_faces(self, uid: str):
        return ChatWindow._add_image_to_faces(self, uid)

    def _show_image_content(self, uid: str):
        return ChatWindow._show_image_content(self, uid)


class _ImageFixture(unittest.TestCase):
    """公共夹具：一个装了图片消息的 MessageView + 一个假 ChatWindow。"""

    @classmethod
    def setUpClass(cls) -> None:
        # 任何路径都不许碰到真实配置/数据库
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            os.makedirs(os.environ[key], exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        _qapp()
        self.view = MessageView(get_palette("fluent"), self_name="PC")
        self.view.resize(360, 420)
        self.view.show()
        QApplication.processEvents()

        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.image_path = os.path.join(self.tmpdir.name, "shot.png")
        image = QImage(80, 60, QImage.Format_RGB32)
        image.fill(0xFF3366FF)
        self.assertTrue(image.save(self.image_path, "PNG"))

        self.host = _Host(self.view)
        self.addCleanup(self.host.deleteLater)
        _RecordingMenu.captured.clear()

    def tearDown(self) -> None:
        """★ 1.9.23：**趁 host 还活着**放掉录下来的菜单。

        菜单的 parent 是 ``self.host``；``addCleanup`` 里 ``deleteLater`` 会
        先杀掉 C++ 对象，而 ``_RecordingMenu.captured`` 还攥着 Python 包装 ——
        下一轮 ``setUp`` 里 ``clear()`` 去析构一个 parent 已死的 QMenu，整类
        跑完就是 **Segmentation fault (139)**（断言全过、退出码却是 139）。
        单条跑看不出来，是因为进程正好在这里结束。
        """
        _RecordingMenu.captured.clear()
        QApplication.processEvents()

    # ---- 造数据 / 定位 ----

    def _append_image(self, uid: str = "img-1", path: str = "") -> Message:
        msg = Message(
            uid=uid,
            peer_ip="1.2.3.4",
            kind=MessageKind.IMAGE,
            direction=Direction.IN,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[
                Attachment(
                    file_id=1,
                    name=os.path.basename(path or self.image_path),
                    local_path=path or self.image_path,
                    size=os.path.getsize(path or self.image_path),
                )
            ],
        )
        self.view.append_message(msg, "tester")
        QApplication.processEvents()
        return msg

    def _append_text(self, text: str = "你好世界") -> Message:
        msg = Message(peer_ip="1.2.3.4", text=text, direction=Direction.IN)
        self.view.append_message(msg, "tester")
        QApplication.processEvents()
        return msg

    def _image_center(self) -> QPoint:
        from PySide6.QtGui import QTextCursor

        doc = self.view.document()
        for index in range(doc.characterCount()):
            cursor = QTextCursor(doc)
            cursor.setPosition(index)
            if cursor.charFormat().isImageFormat():
                return self.view.cursorRect(cursor).center()
        self.fail("文档里没有图片字符")

    def _trigger(self, text: str) -> None:
        """在最近一次记录下来的菜单里按文案点一下（找不到就直接失败）。"""
        menu = _RecordingMenu.captured[-1]
        for action in menu.actions():
            if action.text() == text:
                action.trigger()
                QApplication.processEvents()
                return
        self.fail(f"菜单里没有 {text!r}")

    def _block_before_image(self):
        """图片上面那一块（发送者行 "tester 22:00:00"）。"""
        from PySide6.QtGui import QTextCursor

        block = self.view.cursorForPosition(self._image_center()).block().previous()
        self.assertTrue(block.isValid())
        return QTextCursor(block)


class TestImageContextMenu(_ImageFixture):
    # ------------------------------------------------------------------
    # 1. 命中判定
    # ------------------------------------------------------------------

    def test_hits_image(self) -> None:
        self._append_image()
        self.assertEqual(self.view.image_uid_at(self._image_center()), "img-1")

    def test_misses_text_line_above_image(self) -> None:
        self._append_image()
        # 发送者那一行（"tester 22:00:00"）
        rect = self.view.cursorRect(self._block_before_image())
        self.assertEqual(self.view.image_uid_at(rect.center()), "")

    def test_misses_blank_area_below_image(self) -> None:
        """图片下方空白处**不许**算命中。

        实测坑：图片下面的段落符 `charFormat()` 也上报图片格式，
        只用 `isImageFormat()` 判断时，右键空白处也会弹图片菜单。
        """
        self._append_image()
        center = self._image_center()
        below = QPoint(center.x(), center.y() + 60)
        self.assertEqual(self.view.image_uid_at(below), "")

    def test_misses_plain_text_message(self) -> None:
        self._append_text()
        from PySide6.QtGui import QTextCursor

        cursor = QTextCursor(self.view.document())
        cursor.movePosition(QTextCursor.End)
        self.assertEqual(self.view.image_uid_at(self.view.cursorRect(cursor).center()), "")

    # ------------------------------------------------------------------
    # 2. 菜单长相 + 动作接线
    # ------------------------------------------------------------------

    def test_image_menu_matches_original_seven_items(self) -> None:
        """7 项、逐字、按原版顺序（含 ``消空内容`` 这个"错别字"）。"""
        self._append_image()
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
        self.assertEqual(len(_RecordingMenu.captured), 1)
        menu = _RecordingMenu.captured[0]
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(texts, _MENU_TEXTS)

    def test_separators_sit_where_the_original_puts_them(self) -> None:
        """分隔线只在第 1~5 项之后；``另存为`` 与 ``添加到表情库`` 之间没有。"""
        self._append_image()
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
        menu = _RecordingMenu.captured[0]
        # 跳过末尾那条自动追加的收尾分隔线（Qt 不会加，这里防御性处理）
        actions = list(menu.actions())
        got: list[int] = []
        item_no = 0
        for action in actions:
            if action.isSeparator():
                got.append(item_no)
            else:
                item_no += 1
        self.assertEqual(got, list(_SEPARATOR_AFTER))

    def test_save_as_puts_the_ellipsis_before_the_mnemonic(self) -> None:
        """``另存为...(&S)`` 显示成 ``另存为...(S)``；反过来就成了 ``另存为(S)...``。"""
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            self._append_image()
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
        texts = [a.text() for a in _RecordingMenu.captured[0].actions()]
        self.assertIn("另存为...(&S)", texts)
        self.assertNotIn("另存为(&S)...", texts)

    def test_message_menu_routes_image_to_image_menu(self) -> None:
        self._append_image()
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._message_menu(self.host, self._image_center())
        texts = [
            a.text() for a in _RecordingMenu.captured[0].actions() if not a.isSeparator()
        ]
        self.assertEqual(texts, _MENU_TEXTS)

    def test_message_menu_on_text_is_the_three_item_original_menu(self) -> None:
        """非图片位置 = 原版那 3 项：复制 / 全选 / 消空内容（§2.73）。"""
        self._append_image()
        pos = self.view.cursorRect(self._block_before_image()).center()
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._message_menu(self.host, pos)
        texts = [a.text() for a in _RecordingMenu.captured[0].actions() if a.text()]
        self.assertEqual(texts, ["复制(&C)", "全选(&A)", "消空内容(&C)"])
        self.assertNotIn("添加到表情库(&T)", texts)

    def test_menu_actions_are_wired(self) -> None:
        """点菜单项要真的走到处理函数（Qt 的老坑：动作没接上会静默没反应）。

        ★ 1.9.23（§2.164）：实现搬进 ``ui/message_menu.py`` 与群聊窗共用，
        所以这里打桩的是**共用模块里那五个函数**，不再是 ``ChatWindow`` 的
        同名薄委托（patch 委托等于没测到菜单绑定）。
        """
        self._append_image()
        called: list[str] = []
        with patch(
            "linx.ui.message_menu.copy_image_file",
            lambda uid, view: called.append("copy"),
        ), patch(
            "linx.ui.message_menu.copy_image_bitmap",
            lambda uid, view, parent=None: called.append("bitmap"),
        ), patch(
            "linx.ui.message_menu.show_image_content",
            lambda uid, view, parent=None: called.append("view"),
        ), patch(
            "linx.ui.message_menu.save_image_as",
            lambda uid, view, parent=None: called.append("save"),
        ), patch(
            "linx.ui.message_menu.add_image_to_faces",
            lambda uid, view, parent=None: called.append("faces"),
        ), patch.object(
            self.view, "selectAll", lambda: called.append("select_all")
        ), patch.object(
            self.host, "clear_view", lambda: called.append("clear")
        ), patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
            for action in _RecordingMenu.captured[0].actions():
                if not action.isSeparator():
                    action.trigger()
        self.assertEqual(
            called,
            ["copy", "bitmap", "view", "select_all", "clear", "save", "faces"],
            "7 项都要接上，且顺序与原版一致",
        )

    # ------------------------------------------------------------------
    # 3. 七个动作
    # ------------------------------------------------------------------

    def test_copy_puts_the_file_on_the_clipboard(self) -> None:
        """§2.173（1.9.31）**需求变更**：这条判据原来是"只许放文件、不许带位图"。

        ★ 旧口径（"图是下一项「复制成图片格式」的事"）已经被用户实测推翻：
        `右键点击消息接收区的图片选择复制，应该复制图片，而不是复制图片的完整
        路径` —— 旧实现放的是**文件 URL + 纯文本路径**，没有位图，所以粘到
        输入框 / 记事本里出来的是一行路径。现在「复制」= 位图 + 文件 URL，
        **不写纯文本**；「复制成图片格式」仍然只放位图。两件事都保留：
        粘到资源管理器是文件，粘到 Word / 画图 / 聊天框是那张图。
        """
        self._append_image()
        ChatWindow._copy_image_file(self.host, "img-1")
        mime = QApplication.clipboard().mimeData()
        self.assertTrue(mime.hasUrls(), "粘到资源管理器要还是一个文件")
        self.assertEqual(
            os.path.normcase(mime.urls()[0].toLocalFile()),
            os.path.normcase(self.image_path),
        )
        self.assertTrue(mime.hasImage(), "★ 「复制」必须带位图（§2.173）")

    def test_copy_as_bitmap_puts_an_image_on_the_clipboard(self) -> None:
        self._append_image()
        ChatWindow._copy_image_bitmap(self.host, "img-1")
        pasted = QApplication.clipboard().image()
        self.assertFalse(pasted.isNull())
        self.assertEqual((pasted.width(), pasted.height()), (80, 60))

    def test_save_as_writes_the_chosen_file(self) -> None:
        self._append_image()
        target = os.path.join(self.tmpdir.name, "另存为结果.png")
        with patch(
            "linx.ui.message_menu.QFileDialog.getSaveFileName",
            return_value=(target, "图片 (*.png)"),
        ):
            ChatWindow._save_image_as(self.host, "img-1")
        self.assertTrue(os.path.isfile(target))
        saved = QImage(target)
        self.assertFalse(saved.isNull())
        self.assertEqual((saved.width(), saved.height()), (80, 60))

    def test_save_as_cancel_writes_nothing(self) -> None:
        self._append_image()
        before = set(os.listdir(self.tmpdir.name))
        with patch(
            "linx.ui.message_menu.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            ChatWindow._save_image_as(self.host, "img-1")
        self.assertEqual(set(os.listdir(self.tmpdir.name)), before)

    def test_add_to_faces_passes_the_original_file(self) -> None:
        self._append_image()
        calls: list[list[str]] = []

        class _FakeStore:
            def add_faces(self, paths, group_index=0):
                calls.append(list(paths))
                return (len(paths), 0)

        with patch("linx.ui.message_menu.emo.store", lambda: _FakeStore()), patch(
            "linx.ui.message_menu.QMessageBox.information"
        ) as info:
            ChatWindow._add_image_to_faces(self.host, "img-1")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].endswith(".png"))
        info.assert_called_once()

    @unittest.skipUnless(
        os.path.isfile(LZW_SAMPLE), "缺少真机 .img 样本（$HOME/Desktop/images）"
    )
    def test_add_to_faces_reencodes_lzw_img_to_png(self) -> None:
        """飞秋发来的 `.img` 不在表情白名单里，且表情面板画不出 LZW 图。

        所以入库前必须重编码成 PNG —— 否则"加进去了但是一张空白"。
        """
        self._append_image(uid="img-lzw", path=LZW_SAMPLE)
        self.assertTrue(
            QImage(LZW_SAMPLE).isNull(),
            "前提：QImage 按后缀认不出 .img（否则这条用例测不到重编码分支）",
        )

        seen: list[str] = []

        class _FakeStore:
            def add_faces(self, paths, group_index=0):
                seen.extend(paths)
                return (len(paths), 0)

        with patch("linx.ui.message_menu.emo.store", lambda: _FakeStore()), patch(
            "linx.ui.message_menu.QMessageBox.information"
        ):
            ChatWindow._add_image_to_faces(self.host, "img-lzw")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].endswith(".png"), seen)
        self.assertTrue(os.path.isfile(seen[0]))
        converted = QImage(seen[0])
        self.assertFalse(converted.isNull(), "转出来的 PNG 必须能读")
        self.assertGreater(converted.width(), 0)

    @unittest.skipUnless(
        os.path.isfile(LZW_SAMPLE), "缺少真机 .img 样本（$HOME/Desktop/images）"
    )
    def test_bitmap_and_save_also_work_for_lzw_img(self) -> None:
        self._append_image(uid="img-lzw", path=LZW_SAMPLE)
        ChatWindow._copy_image_bitmap(self.host, "img-lzw")
        self.assertFalse(QApplication.clipboard().image().isNull())

        target = os.path.join(self.tmpdir.name, "来自img.png")
        with patch(
            "linx.ui.message_menu.QFileDialog.getSaveFileName",
            return_value=(target, "图片 (*.png)"),
        ):
            ChatWindow._save_image_as(self.host, "img-lzw")
        self.assertTrue(os.path.isfile(target))
        self.assertFalse(QImage(target).isNull())

    # ---- 1.5.11 恢复的三项：查看和编辑 / 全选 / 消空内容 ----

    def test_view_opens_the_editor_with_the_image_and_a_close_button(self) -> None:
        """「查看和编辑图片内容」= 打开原版那个「编辑图片」窗口，主按钮写「关闭」。

        打桩掉 `ScreenshotPreview`：离屏里真弹模态框会一直挂着。
        """
        self._append_image()
        seen: list[tuple] = []

        class _FakePreview:
            """★ 1.9.75（§2.229）：查看/编辑窗改成**非模态**（§2.74）——
            不再 `exec()`，而是 `show()`。模态会把调用方事件循环吞掉：
            双击图片后聊天窗"冻住"，离屏测试直接卡死。"""

            def __init__(self, image, parent=None, *, send_label="发送"):
                seen.append((image.width(), image.height(), send_label))

            def setWindowTitle(self, title):       # noqa: N802 - Qt 命名
                seen.append(("title", title))

            def show(self):
                seen.append("show")

            def raise_(self):
                pass

            def activateWindow(self):              # noqa: N802 - Qt 命名
                pass

        with patch("linx.ui.screenshot.ScreenshotPreview", _FakePreview):
            ChatWindow._show_image_content(self.host, "img-1")
        self.assertIn((80, 60, "关闭"), seen)
        self.assertIn("show", seen, "非模态：必须 show() 而不是 exec()")
        self.assertNotIn("exec", seen)

    def test_view_does_not_overwrite_the_chat_image(self) -> None:
        """编辑只在对话框里发生 —— 关掉之后原图文件一个字节都没变。"""
        self._append_image()
        before = os.path.getsize(self.image_path)

        class _FakePreview:
            def __init__(self, *a, **kw):
                pass

            def setWindowTitle(self, title):       # noqa: N802 - Qt 命名
                pass

            def show(self):
                pass

            def raise_(self):
                pass

            def activateWindow(self):              # noqa: N802 - Qt 命名
                pass

        with patch("linx.ui.screenshot.ScreenshotPreview", _FakePreview):
            ChatWindow._show_image_content(self.host, "img-1")
        self.assertEqual(os.path.getsize(self.image_path), before)

    def test_view_warns_instead_of_crashing_on_a_broken_file(self) -> None:
        """读不出位图时给提示，不静默 return（"点了没反应"是明确要避免的）。"""
        broken = os.path.join(self.tmpdir.name, "坏图.png")
        with open(broken, "wb") as fh:
            fh.write(b"not an image")
        self._append_image(uid="img-broken", path=broken)
        with patch("linx.ui.message_menu.QMessageBox.warning") as warn, patch(
            "linx.ui.screenshot.ScreenshotPreview"
        ) as preview:
            ChatWindow._show_image_content(self.host, "img-broken")
        self.assertTrue(warn.called)
        self.assertFalse(preview.called)

    def test_select_all_action_selects_the_whole_stream(self) -> None:
        """「全选」= 选中整段消息流（文本 + 图片块一起）。"""
        self._append_text("第一行")
        self._append_image()
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
            self._trigger("全选(&A)")
        self.assertTrue(self.view.textCursor().hasSelection())
        self.assertIn("第一行", self.view.textCursor().selectedText())

    def test_clear_action_leaves_a_completely_blank_view(self) -> None:
        """「消空内容」= 一片空白，**不许**再补"已清空显示…"那种提示行。"""
        self._append_image()
        self.assertGreater(self.view.uid_count(), 0)
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._image_menu(self.host, "img-1", self._image_center())
            self._trigger("消空内容(&C)")
        self.assertEqual(self.view.uid_count(), 0)
        self.assertEqual(self.view.plain_text().strip(), "")
        self.assertEqual(self.host.systems, [], "清空后不许再写系统提示行")
        self.assertEqual(self.host.history.cleared[0], "1.2.3.4", "要记下游标，重开才不会再捞回来")


class TestBlankAreaMenu(_ImageFixture):
    """消息区空白处右键 = 原版那 3 项（§2.73）。"""

    def _open_blank_menu(self):
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._message_menu(self.host, QPoint(12, 12))
        return _RecordingMenu.captured[-1]

    def test_blank_area_menu_is_copy_selectall_clear(self) -> None:
        menu = self._open_blank_menu()
        labels = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(labels, ["复制(&C)", "全选(&A)", "消空内容(&C)"])

    def test_blank_area_menu_puts_a_separator_between_every_item(self) -> None:
        """原版截图里 3 项之间各有 1 条线 —— 一共 2 条。"""
        menu = self._open_blank_menu()
        seps = [i for i, a in enumerate(menu.actions()) if a.isSeparator()]
        self.assertEqual(len(seps), 2)

    def test_empty_area_greys_out_copy_and_select_all(self) -> None:
        """消息区空着时，原版只有"消空内容"是黑的，另两项灰。"""
        menu = self._open_blank_menu()
        state = {a.text(): a.isEnabled() for a in menu.actions() if a.text()}
        self.assertFalse(state["复制(&C)"], "没有选中内容时「复制」要置灰")
        self.assertFalse(state["全选(&A)"], "消息区空着时「全选」要置灰")
        self.assertTrue(state["消空内容(&C)"])

    def test_content_enables_select_all_but_not_copy(self) -> None:
        self._append_text("有内容了")
        menu = self._open_blank_menu()
        state = {a.text(): a.isEnabled() for a in menu.actions() if a.text()}
        self.assertTrue(state["全选(&A)"], "有内容就该能全选")
        self.assertFalse(state["复制(&C)"], "还没选中，复制仍然灰")

    def test_selection_enables_copy(self) -> None:
        self._append_text("选中我")
        self.view.selectAll()
        menu = self._open_blank_menu()
        state = {a.text(): a.isEnabled() for a in menu.actions() if a.text()}
        self.assertTrue(state["复制(&C)"])

    def test_clear_from_the_blank_menu_leaves_nothing_behind(self) -> None:
        self._append_text("要被消掉")
        with patch("linx.ui.message_menu.QMenu", _RecordingMenu):
            ChatWindow._message_menu(self.host, QPoint(12, 12))
            self._trigger("消空内容(&C)")
        self.assertEqual(self.view.plain_text().strip(), "")
        self.assertEqual(self.host.systems, [])
        self.assertIsNotNone(self.host.history.cleared, "消空内容要记游标")


class TestClipboardSemanticsDoc(unittest.TestCase):
    """把"两项复制的区别"钉死成文档，防止以后被合并成一项。

    ★ 1.9.23（§2.164）：实现搬进 ``ui/message_menu.py`` 与群聊窗共用，
    源码断言跟着搬家 —— 查 ``ChatWindow`` 的薄委托只会看到一行 ``return``。
    """

    def test_two_copy_items_mean_different_things(self) -> None:
        import inspect

        from linx.ui import message_menu

        src = inspect.getsource(message_menu.copy_image_file)
        self.assertIn("setUrls", src)
        src2 = inspect.getsource(message_menu.copy_image_bitmap)
        self.assertIn("setImage", src2)


class _FakeDrag:
    """替掉 ``QDrag``：不发起真实拖放（离屏/自动化里会挂在系统拖放循环上）。"""

    made: list["_FakeDrag"] = []

    def __init__(self, source=None):
        self.source = source
        self.mime = None
        self.pixmap = None
        self.hotspot = None
        self.executed = False

    def setMimeData(self, mime):
        self.mime = mime

    def setPixmap(self, pixmap):
        self.pixmap = pixmap

    def setHotSpot(self, point):
        self.hotspot = point

    def exec(self, action):
        self.executed = True
        _FakeDrag.made.append(self)
        return action


class TestImageDragOut(_ImageFixture):
    """图片拖出保存（§2.44）：拖动带本地文件 URL，落到资源管理器就是一份文件。"""

    def setUp(self) -> None:
        super().setUp()
        _FakeDrag.made.clear()

    # ---- 事件模拟 ----

    def _press(self, pos: QPoint, button=Qt.LeftButton) -> None:
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        self.view.mousePressEvent(
            QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(pos),
                QPointF(pos),
                button,
                button,
                Qt.NoModifier,
            )
        )

    def _move(self, pos: QPoint) -> None:
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        self.view.mouseMoveEvent(
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(pos),
                QPointF(pos),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )

    def _release(self, pos: QPoint) -> None:
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        self.view.mouseReleaseEvent(
            QMouseEvent(
                QEvent.MouseButtonRelease,
                QPointF(pos),
                QPointF(pos),
                Qt.LeftButton,
                Qt.NoButton,
                Qt.NoModifier,
            )
        )

    # ---- 用例 ----

    @unittest.skipUnless(os.path.isfile(LZW_SAMPLE), "缺少真机 .img 样本")
    def test_gif_and_png_are_dragged_as_they_are(self) -> None:
        from linx.ui.message_view import _DRAG_KEEP_EXTS

        self.assertIn(".gif", _DRAG_KEEP_EXTS)
        self.assertNotIn(".img", _DRAG_KEEP_EXTS)
        self._append_image()
        self.assertEqual(self.view.drag_file_path("img-1"), self.image_path)

    @unittest.skipUnless(os.path.isfile(LZW_SAMPLE), "缺少真机 .img 样本")
    def test_lzw_img_is_converted_to_png_for_the_drag(self) -> None:
        self._append_image(uid="img-lzw", path=LZW_SAMPLE)
        path = self.view.drag_file_path("img-lzw")
        self.assertTrue(path.endswith(".png"), path)
        self.assertNotEqual(os.path.normcase(path), os.path.normcase(LZW_SAMPLE))
        self.assertTrue(os.path.isfile(path))
        self.assertFalse(QImage(path).isNull())
        # 第二次要复用缓存，不再重复解压
        self.assertEqual(self.view.drag_file_path("img-lzw"), path)

    def test_mime_has_local_file_url(self) -> None:
        self._append_image()
        mime = self.view.image_drag_mime("img-1")
        self.assertIsNotNone(mime)
        self.assertTrue(mime.hasUrls())
        self.assertEqual(
            os.path.normcase(mime.urls()[0].toLocalFile()),
            os.path.normcase(self.image_path),
        )

    def test_mime_is_none_without_file(self) -> None:
        self._append_image()
        self.assertIsNone(self.view.image_drag_mime("不存在的-uid"))

    def test_drag_starts_from_image(self) -> None:
        self._append_image()
        center = self._image_center()
        with patch("linx.ui.message_view.QDrag", _FakeDrag):
            self._press(center)
            self._move(QPoint(center.x() + 40, center.y() + 10))
        self.assertEqual(len(_FakeDrag.made), 1)
        drag = _FakeDrag.made[0]
        self.assertTrue(drag.executed)
        self.assertIsNotNone(drag.pixmap, "拖动要有跟手的缩略图")
        self.assertEqual(
            os.path.normcase(drag.mime.urls()[0].toLocalFile()),
            os.path.normcase(self.image_path),
        )

    def test_no_drag_when_press_starts_on_text(self) -> None:
        self._append_image()
        pos = self.view.cursorRect(self._block_before_image()).center()
        with patch("linx.ui.message_view.QDrag", _FakeDrag):
            self._press(pos)
            self._move(QPoint(pos.x() + 40, pos.y() + 10))
        self.assertEqual(_FakeDrag.made, [])

    def test_no_drag_under_the_threshold(self) -> None:
        """手抖一像素不该触发拖放（那一小段位移是正常的点选/选词）。"""
        self._append_image()
        center = self._image_center()
        with patch("linx.ui.message_view.QDrag", _FakeDrag):
            self._press(center)
            self._move(QPoint(center.x() + 1, center.y() + 1))
        self.assertEqual(_FakeDrag.made, [])

    def test_only_one_drag_per_press(self) -> None:
        self._append_image()
        center = self._image_center()
        with patch("linx.ui.message_view.QDrag", _FakeDrag):
            self._press(center)
            self._move(QPoint(center.x() + 40, center.y()))
            self._move(QPoint(center.x() + 80, center.y() + 20))
        self.assertEqual(len(_FakeDrag.made), 1)

    def test_release_clears_the_pending_drag(self) -> None:
        self._append_image()
        center = self._image_center()
        with patch("linx.ui.message_view.QDrag", _FakeDrag):
            self._press(center)
            self._release(center)
            self._move(QPoint(center.x() + 60, center.y() + 30))
        self.assertEqual(_FakeDrag.made, [])


if __name__ == "__main__":
    unittest.main()
