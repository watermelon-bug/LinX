# -*- coding: utf-8 -*-
"""1.9.23（§2.164）群聊两件事的判据：

1. **群成员同一台机器多网卡 → 只显示一行**（用户截图：两行都是
   ``DESKTOP-SG7APHV``，只有 IP 不同）。合并只在显示层做，``members``
   里的 IP 一个都不删 —— 群图分块要逐人单播，删了可能让某个网段失联。
2. **群聊窗的消息区右键菜单与单聊窗共用**：群图右键必须有「另存为...」。
   拖出保存（§2.44）本来就是共用 ``MessageView``，这里一并钉死。

跑法（tests/ 没有 __init__.py，必须显式列模块名）::

    python -m unittest tests.test_group_menu_and_members -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_grpmenu_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage, QTextCursor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import (  # noqa: E402
    Direction, Message, MessageKind, MessageState,
)
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.group_dialogs import group_member_entries  # noqa: E402
from linx.ui.message_menu import (  # noqa: E402
    IMAGE_MENU_ENTRIES, TEXT_MENU_ENTRIES,
)
from linx.ui.theme import get_palette  # noqa: E402

GROUP_ID = "g1"
PEER_IP = "172.19.118.198"


def _peer(name: str, host: str, seen: float) -> SimpleNamespace:
    return SimpleNamespace(
        display_name=name, name=name, host=host, last_seen=seen
    )


class TestGroupMemberDedup(unittest.TestCase):
    def _app(self, peers, macs):
        return SimpleNamespace(
            engine=SimpleNamespace(
                get_peer=lambda ip: peers.get(ip),
                group_mac=lambda ip: macs.get(ip, ""),
                host_name="MYSELF",
                service=SimpleNamespace(
                    transport=SimpleNamespace(interfaces=[])
                ),
            ),
            settings=SimpleNamespace(display_name="我", user_name="me"),
            is_online=lambda ip: True,
        )

    def test_same_mac_two_ips_collapses_to_one_row(self) -> None:
        peers = {
            "172.24.28.89": _peer("PC", "DESKTOP-SG7APHV", 100.0),
            "172.19.118.198": _peer("PC", "DESKTOP-SG7APHV", 200.0),
        }
        macs = {"172.24.28.89": "00155D011101",
                "172.19.118.198": "00155D011101"}
        rows = group_member_entries(
            self._app(peers, macs),
            {"members": ["172.24.28.89", "172.19.118.198"]},
        )
        self.assertEqual(len(rows), 2, "自己 + 合并后的 1 个成员")
        member = rows[1]
        self.assertEqual(member["ips"],
                         ["172.24.28.89", "172.19.118.198"],
                         "两个网卡地址都要留在 ips 里（发送要用）")
        self.assertEqual(member["ip"], "172.19.118.198",
                         "主 IP 取最近活跃的那个")
        self.assertEqual(member["text"].count("DESKTOP-SG7APHV"), 1)
        self.assertNotIn("172.24.28.89", member["text"],
                         "界面上只显示主 IP，别名进悬停提示")

    def test_different_mac_same_host_is_not_merged(self) -> None:
        """两台机器同名（都用 DESKTOP-XXX）时必须各占一行。"""
        peers = {
            "10.0.0.1": _peer("A", "DESKTOP-X", 1.0),
            "10.0.0.2": _peer("A", "DESKTOP-X", 2.0),
        }
        macs = {"10.0.0.1": "AAAA", "10.0.0.2": "BBBB"}
        rows = group_member_entries(
            self._app(peers, macs), {"members": ["10.0.0.1", "10.0.0.2"]}
        )
        self.assertEqual(len(rows), 3, "自己 + 两个不同 MAC 的成员")

    def test_same_host_different_nick_is_not_merged(self) -> None:
        peers = {
            "10.0.0.1": _peer("张三", "DESKTOP-X", 1.0),
            "10.0.0.2": _peer("李四", "DESKTOP-X", 2.0),
        }
        rows = group_member_entries(
            self._app(peers, {}), {"members": ["10.0.0.1", "10.0.0.2"]}
        )
        self.assertEqual(len(rows), 3, "同机不同登录用户不能并成一个")

    def test_no_mac_no_host_keeps_rows_separate(self) -> None:
        peers = {
            "10.0.0.1": SimpleNamespace(display_name="", name="", host="",
                                        last_seen=1.0),
            "10.0.0.2": SimpleNamespace(display_name="", name="", host="",
                                        last_seen=2.0),
        }
        rows = group_member_entries(
            self._app(peers, {}), {"members": ["10.0.0.1", "10.0.0.2"]}
        )
        self.assertEqual(len(rows), 3, "认不出是谁时宁可多一行")


class TestGroupChatMessageMenu(unittest.TestCase):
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
        self.win.resize(587, 479)
        self.win.show()
        _qapp.processEvents()
        self.win.message_view.clear_all()

    def _add_image(self) -> Message:
        path = os.path.join(tempfile.mkdtemp(prefix="linx_t_img_"), "shot.png")
        image = QImage(80, 60, QImage.Format_RGB32)
        image.fill(0xFF3366CC)
        assert image.save(path, "PNG")
        msg = Message(
            peer_ip=groups_mod.group_session_id(GROUP_ID),
            peer_name="ttt", direction=Direction.IN,
            kind=MessageKind.IMAGE, state=MessageState.ACKED,
            attachments=[
                Attachment(file_id=0, name=os.path.basename(path),
                           size=os.path.getsize(path), local_path=path)
            ],
        )
        self.win._on_message(msg)
        _qapp.processEvents()
        return msg

    def _image_pos(self):
        view = self.win.message_view
        doc = view.document()
        for i in range(1, doc.characterCount()):
            if doc.characterAt(i) == "\ufffc":
                cursor = QTextCursor(doc)
                cursor.setPosition(i)
                return view.cursorRect(cursor).center()
        return None

    def test_menu_is_shared_with_the_private_chat_window(self) -> None:
        self.assertEqual(
            self.win.message_view.contextMenuPolicy(), Qt.CustomContextMenu,
            "群聊消息区必须自己接管右键菜单",
        )
        self.assertTrue(hasattr(self.win, "_message_menu"))
        labels = [e[0] for e in IMAGE_MENU_ENTRIES if e]
        self.assertIn("另存为...(&S)", labels, "★ 群图必须能「另存为...」")
        self.assertIn("添加到表情库(&T)", labels)
        self.assertIn("消空内容(&C)", [e[0] for e in TEXT_MENU_ENTRIES if e])

    def test_right_click_on_group_image_opens_image_menu(self) -> None:
        msg = self._add_image()
        pos = self._image_pos()
        self.assertIsNotNone(pos, "文档里没有图片占位符")
        with patch("linx.ui.group_chat.show_image_menu") as m:
            self.win._message_menu(pos)
        m.assert_called_once()
        self.assertEqual(m.call_args.args[2], msg.uid)

    def test_image_can_be_dragged_out_for_saving(self) -> None:
        msg = self._add_image()
        view = self.win.message_view
        got = view.drag_file_path(msg.uid)
        self.assertTrue(got and os.path.isfile(got), "拖出必须给出一个真实文件")
        mime = view.image_drag_mime(msg.uid)
        self.assertTrue(mime and mime.urls(), "拖出的 MIME 里必须有 file URL")
        self.assertEqual(view.image_uid_at(self._image_pos()), msg.uid)


class TestGroupChatFileDrop(unittest.TestCase):
    """§2.188：文件拖进群聊窗 = 走「给群组成员发送文件」，不是把路径插进输入框。

    群聊窗**没有**发送队列（原版也没有），所以拖进来就逐人发 —— 判据只看
    可观测的两件事：``send_files`` 逐成员被调用、输入框里没有 ``file://``。
    """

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
        self.win.show()
        _qapp.processEvents()

    def _drop(self, widget, path: str) -> None:
        from PySide6.QtCore import QMimeData, QPointF, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path)])
        enter = QDragEnterEvent(
            QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
        )
        _qapp.sendEvent(widget, enter)
        self.assertTrue(enter.isAccepted(), "拖进来没有被接受")
        drop = QDropEvent(
            QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
        )
        drop.setDropAction(Qt.CopyAction)
        _qapp.sendEvent(widget, drop)

    def test_drop_on_the_input_sends_the_file_to_members(self) -> None:
        path = os.path.join(tempfile.mkdtemp(prefix="linx_grp_drop_"), "群文件.txt")
        with open(path, "wb") as fp:
            fp.write(b"x" * 16)

        sent: list[tuple[str, list[str]]] = []

        def fake_send_files(ip, paths, *a, **kw):
            sent.append((ip, list(paths)))
            return None, []

        with patch.object(self.win.app.engine, "send_files", fake_send_files), \
                patch.object(self.win.app, "is_online", lambda ip: True):
            self._drop(self.win.input_edit.viewport(), path)

        self.assertEqual([ip for ip, _ in sent], [PEER_IP])
        self.assertEqual([p for _, p in sent], [[path]])
        self.assertNotIn("file://", self.win.input_edit.toPlainText())
        self.assertIn("发送", self.win.status_label.text())


if __name__ == "__main__":
    unittest.main()