# -*- coding: utf-8 -*-
"""双击接收区图片 = 「查看和编辑图片内容」（§2.170，1.9.29）。

用户原话：「**单聊和群聊都加入双击接收区图片进入 查看和编辑图片内容**」。

这是**需求变更**，不是"漏做"：§2.42 当年按用户要求把这条路径删掉了
（理由是双击会干扰选词），现在按新要求加回来。加回来的边界写在用例里：

* 双击**必须真的点在图上**才弹窗 —— 命中判定与拖出共用 ``image_uid_at``，
  点在图下方的空白、点在文字上都不许弹（QTextBrowser 的段落符也上报
  图片格式，只查 ``isImageFormat()`` 会把"图下方空白"当成图）；
* 单聊窗与群聊窗用的是**同一个** ``MessageView``，实现写在视图里，
  两边必然同时生效（§2.164 的教训是"只修一边"）；
* 位图读不出来的坏图不许把双击事件吞掉（否则用户双击"毫无反应"）。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_image_double_click -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_dblclick_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtCore import QUrl  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QImage, QMouseEvent, QTextCursor, QTextDocument,
)
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import (  # noqa: E402
    Attachment, Direction, Message, MessageKind, MessageState,
)
from linx.protocol.inline_image import make_marker  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.message_view import IMAGE_SCHEME, MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

GROUP_ID = "g1"
PEER_IP = "172.19.118.198"
PEER_MAC = "00155D011101"


def _make_png(width: int = 40, height: int = 30) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="linx_dblclick_"), "shot.png")
    img = QImage(width, height, QImage.Format_RGB32)
    img.fill(0xFF3366CC)
    assert img.save(path, "PNG")
    return path


class _Recorder:
    """替身：记下「查看和编辑图片内容」被谁、用什么 uid 调过。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def __call__(self, uid, view, parent=None):  # noqa: ANN001
        self.calls.append((uid, parent))


def _dblclick(pos: QPoint) -> QMouseEvent:
    return QMouseEvent(
        QEvent.MouseButtonDblClick,
        QPointF(pos),
        QPointF(pos),
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )


def _image_center(view: MessageView) -> QPoint:
    """文档里第一个图片字符的视口坐标。"""
    doc = view.document()
    for index in range(doc.characterCount()):
        cursor = QTextCursor(doc)
        cursor.setPosition(index)
        if cursor.charFormat().isImageFormat():
            return view.cursorRect(cursor).center()
    raise AssertionError("文档里没有图片字符")


class _SingleChatFixture(unittest.TestCase):
    """单聊窗的消息区（``MessageView``）。"""

    def setUp(self) -> None:
        self.view = MessageView(get_palette("fluent"), self_name="PC")
        self.view.resize(420, 460)
        self.view.show()
        QApplication.processEvents()
        self.addCleanup(self.view.deleteLater)
        self.png = _make_png()

    def _append_image(self, uid: str = "img-1", path: str = "") -> Message:
        real = path or self.png
        msg = Message(
            uid=uid,
            peer_ip="1.2.3.4",
            kind=MessageKind.IMAGE,
            direction=Direction.IN,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[
                Attachment(file_id=1, name=os.path.basename(real),
                           local_path=real, size=os.path.getsize(real))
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


class TestSingleChatDoubleClick(_SingleChatFixture):
    def test_double_click_image_opens_the_viewer(self) -> None:
        self._append_image("img-1")
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            self.view.mouseDoubleClickEvent(_dblclick(_image_center(self.view)))
        self.assertEqual([uid for uid, _p in rec.calls], ["img-1"],
                         "双击图片没打开「查看和编辑图片内容」")

    def test_parent_is_the_window_not_the_view(self) -> None:
        """弹窗的 parent 必须是窗口：给 view 会让对话框跟着滚动区跑偏。"""
        self._append_image("img-1")
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            self.view.mouseDoubleClickEvent(_dblclick(_image_center(self.view)))
        self.assertIsNotNone(rec.calls)
        _uid, parent = rec.calls[0]
        self.assertIs(parent, self.view.window())

    def _image_rect(self, view: MessageView, uid: str) -> tuple[int, int, int, int]:
        """图片在视口里的矩形（左上角 + 宽高）。"""
        doc = view.document()
        index = doc.toPlainText().find("\ufffc")
        self.assertGreaterEqual(index, 0, "文档里没有图片字符")
        cursor = QTextCursor(doc)
        cursor.setPosition(index)
        caret = view.cursorRect(cursor)
        res = doc.resource(
            QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + uid)
        )
        return caret.left(), caret.top(), res.width(), res.height()

    def test_any_point_inside_the_image_is_a_hit(self) -> None:
        """★★ 1.9.51（§2.204）：**整张图**都要点得中，不只是左边缘那条缝。

        用户报「无论单聊还是群聊，都很难选中消息区的图片」，群里双击更是常常
        没反应。根因：``cursorForPosition`` 在大图中间返回的是图片**后面**那个
        字符位置，旧判据 ``characterAt(index) == U+FFFC`` 自然不成立。
        """
        msg = self._append_image("img-1", _make_png(800, 600))
        left, top, width, height = self._image_rect(self.view, msg.uid)
        self.assertGreater(width, 100, "测试前提：图要比一条缝宽")
        mid_y = top + height // 2
        for frac in (0.02, 0.35, 0.5, 0.75, 0.98):
            point = QPoint(int(left + width * frac), mid_y)
            self.assertEqual(
                self.view.image_uid_at(point), msg.uid,
                f"图上 x={frac:.0%} 处没命中（只认左边缘就是老 bug）",
            )

    def test_double_click_at_the_right_edge_opens_the_viewer(self) -> None:
        """★★ 1.9.51（§2.204）：双击图片右侧也要弹「查看和编辑图片内容」。

        群聊窗与单聊窗共用 ``MessageView``，所以这条同时覆盖两边。
        """
        msg = self._append_image("img-1", _make_png(800, 600))
        left, top, width, height = self._image_rect(self.view, msg.uid)
        point = QPoint(int(left + width * 0.9), top + height // 2)
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            self.view.mouseDoubleClickEvent(_dblclick(point))
        self.assertEqual([uid for uid, _p in rec.calls], [msg.uid],
                         "双击图片右侧没打开看图窗口")

    def test_received_image_is_clickable_after_update(self) -> None:
        """★★ 1.9.59（§2.213）：收到的图（先到消息、后到图）必须点得中。

        根因：`QTextCursor.charFormat()` 返回的是**光标前一个字符**的格式。
        `_image_char_at` 以前把光标落在 `index` 上 ⇒ 拿到的是前一个字符
        （消息头里的文字）⇒ 判定"不是图片" ⇒ 收到的图完全点不中、双击没反应。
        发出的图看起来正常，只是因为点击点恰好映射到 index+1。
        """
        msg = Message(
            uid="img-in", peer_ip="1.2.3.4", kind=MessageKind.IMAGE,
            direction=Direction.IN, state=MessageState.ACKED, timestamp=time.time(),
        )
        self.view.append_message(msg, "tester")        # 图还没下载好
        msg.attachments = [Attachment(
            file_id=1, name="x.png", local_path=self.png,
            size=os.path.getsize(self.png),
        )]
        self.assertTrue(self.view.update_message(msg, "tester"), "图片没挂上去")
        QApplication.processEvents()

        doc = self.view.document()
        index = next(
            i for i in range(doc.characterCount())
            if doc.characterAt(i) == "\ufffc"
        )
        self.assertEqual(
            self.view._image_char_at(index), msg.uid,
            "图片字符的格式认不出来（charFormat 落在了错误的位置）",
        )
        hits = [
            (x, y)
            for y in range(0, 460, 20)
            for x in range(0, 400, 20)
            if self.view.image_uid_at(QPoint(x, y))
        ]
        self.assertTrue(hits, "收到的图一个点都点不中")

    def test_double_click_below_the_image_does_nothing(self) -> None:
        """图下方的空白不算图（段落符也上报图片格式，这是老坑）。"""
        self._append_image("img-1")
        cursor = QTextCursor(self.view.document())
        cursor.setPosition(self.view.document().characterCount() - 1)
        pos = self.view.cursorRect(cursor).center()
        self.assertEqual(self.view.image_uid_at(pos), "", "判据前提不成立")
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            self.view.mouseDoubleClickEvent(_dblclick(pos))
        self.assertEqual(rec.calls, [], "点在图下方空白也弹了看图窗口")

    def test_double_click_text_does_nothing(self) -> None:
        self._append_text("双击这段文字只是选词")
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            self.view.mouseDoubleClickEvent(
                _dblclick(QPoint(40, 20))
            )
        self.assertEqual(rec.calls, [], "双击文字不该弹看图窗口")

    def test_broken_image_does_not_swallow_the_event(self) -> None:
        """位图读不出来时返回 False，让双击继续走基类（否则就是"毫无反应"）。"""
        missing = os.path.join(tempfile.mkdtemp(), "not-there.png")
        msg = Message(
            uid="img-bad", peer_ip="1.2.3.4", kind=MessageKind.IMAGE,
            direction=Direction.IN, state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[Attachment(file_id=1, name="not-there.png",
                                    local_path=missing, size=0)],
        )
        self.view.append_message(msg, "tester")
        QApplication.processEvents()
        self.assertFalse(self.view.open_image_viewer("img-bad"))
        self.assertFalse(self.view.open_image_viewer(""), "空 uid 不能打开")
        self.assertFalse(self.view.open_image_viewer("不存在"), "没有路径不能打开")


class TestGroupChatDoubleClick(unittest.TestCase):
    """群聊窗：用的是同一个 ``MessageView``，双击必须同样生效。"""

    def setUp(self) -> None:
        self.app = LinxApp()
        self.app.settings.chat_groups = [
            {"id": GROUP_ID, "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        self.app.engine._groups = None
        self.win = GroupChatWindow(
            self.app, GROUP_ID, palette=get_palette("fluent")
        )
        self.addCleanup(self.win.deleteLater)
        # ★ 必须真 show + 走一次事件循环：``image_uid_at`` 走
        #   ``cursorForPosition``，文档没排版过就永远返回空串（第一次跑就栽在
        #   这里：两条群窗用例都是 ``0 != 1``）。
        self.win.resize(640, 520)
        self.win.show()
        QApplication.processEvents()
        self.win.message_view.clear_all()
        self.png = _make_png(56, 42)

    def _group_image_message(self) -> Message:
        """原版群图落库之后的形状：占位消息 + LZW 图（本地路径指向 png 也行，
        看图窗口要的是位图，跟后缀无关）。"""
        sender = groups_mod.group_wire_sender(
            "DESKTOP-SG7APHV", "haha", PEER_MAC, PEER_IP
        )
        return Message(
            peer_ip=groups_mod.group_session_id(GROUP_ID),
            peer_name="ttt",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            timestamp=time.time(),
            note=sender,
            attachments=[
                Attachment(file_id=0, name=os.path.basename(self.png),
                           size=os.path.getsize(self.png),
                           local_path=self.png)
            ],
        )

    def test_group_window_shares_the_same_double_click_handler(self) -> None:
        """群窗**没有**自己的双击实现 —— 走的就是 MessageView 那一份。"""
        self.assertNotIn(
            "mouseDoubleClickEvent", GroupChatWindow.__dict__,
            "群窗自己写了双击处理，两边行为会分叉（§2.164 的坑）",
        )
        msg = self._group_image_message()
        self.win._on_message(msg)
        QApplication.processEvents()
        view = self.win.message_view
        self.assertIn(msg.uid, view._image_paths, "群图的本地路径没记进视图")

        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            view.mouseDoubleClickEvent(_dblclick(_image_center(view)))
        self.assertEqual([uid for uid, _p in rec.calls], [msg.uid],
                         "★ 群聊窗双击图片没打开看图窗口")

    def test_group_placeholder_marker_still_hits_the_image(self) -> None:
        """占位标记（``/~#>tid<B~``）在正文里时，双击命中的仍是那张图。"""
        msg = self._group_image_message()
        msg.text = make_marker("75475ce2")
        self.win._on_message(msg)
        QApplication.processEvents()
        view = self.win.message_view
        rec = _Recorder()
        with patch("linx.ui.message_menu.show_image_content", rec):
            view.mouseDoubleClickEvent(_dblclick(_image_center(view)))
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.calls[0][0], msg.uid)


if __name__ == "__main__":
    unittest.main()
