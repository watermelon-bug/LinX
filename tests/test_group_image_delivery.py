# -*- coding: utf-8 -*-
"""1.9.22（§2.163）群图「挂上图片之后」的 UI 投递链路回归。

v167 真机剩两个现象，**同一个根**：

* 原版发群图，复刻版群窗只剩一个接收时间，看不见图；
* 另外多收到一条 ``[文件] linx-75475ce2-e1766d0d.bmp`` 通知。

``dist_v167/LinX/linx.log`` 里明明写着「内嵌图片已挂到消息」，所以问题
不在协议、不在槽位、不在分块头，而在**挂完之后**：
``LinxEngine._on_inline_image_data`` 把同一条 IN 消息再 ``emit("message")``
一次，``LinxApp._emit_message`` 以前只看 direction ⇒ 又走 ``messageReceived``：

* ``MainWindow._on_message`` 群分支当新消息再弹一次 toast（``preview()``
  这时有附件了，于是正文是 ``[文件] xxx.bmp``）；
* ``GroupChatWindow._on_message`` 无条件 ``append_message``，而
  ``MessageView.append_message`` 见同 uid 直接 return ⇒ 图片块补不进去。

单聊窗 ``ChatWindow.append_message`` 早有 ``has_uid → update_message`` 保护，
所以「单聊收图正常、群聊收图只剩时间戳」。这里把两处一起钉死。

跑法（tests/ 没有 __init__.py，必须显式列模块名）::

    python -m unittest tests.test_group_image_delivery -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_grpdelivery_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp, _NOTIFY_UID_CACHE  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import (  # noqa: E402
    Direction, Message, MessageKind, MessageState,
)
from linx.protocol import group_message as gmsg  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.protocol.inline_image import make_marker  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.main_window import MainWindow  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_MAC = "00155D011101"
PEER_IP = "172.19.118.198"
TID = "75475ce2"
GROUP_ID = "g1"


def _make_png() -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="linx_delivery_"), "shot.png")
    img = QImage(24, 18, QImage.Format_RGB32)
    img.fill(0xFF3366CC)
    assert img.save(path, "PNG")
    return path


class TestMessageSignalRouting(unittest.TestCase):
    """同一条 IN 消息重放，必须改投 messageUpdated。"""

    def setUp(self) -> None:
        self.app = LinxApp()
        self.received: list[Message] = []
        self.updated: list[Message] = []
        self.app.messageReceived.connect(self.received.append)
        self.app.messageUpdated.connect(self.updated.append)

    def _in_msg(self) -> Message:
        return Message(
            peer_ip=groups_mod.group_session_id(GROUP_ID),
            peer_name="ttt", direction=Direction.IN,
            kind=MessageKind.IMAGE, state=MessageState.ACKED,
        )

    def test_first_in_message_is_received_replay_is_update(self) -> None:
        msg = self._in_msg()
        self.app._emit_message(msg)      # 占位刚到
        self.app._emit_message(msg)      # 0xC0 收齐、附件挂上后重放
        self.assertEqual(self.received, [msg], "新消息必须走 messageReceived")
        self.assertEqual(self.updated, [msg], "同 uid 重放必须走 messageUpdated")
        self.assertIs(self.updated[0], msg, "必须是同一个对象，别复制一条")

    def test_out_message_still_goes_to_update(self) -> None:
        msg = Message(peer_ip="1.2.3.4", direction=Direction.OUT, text="hi")
        self.app._emit_message(msg)
        self.app._emit_message(msg)
        self.assertEqual(self.received, [], "OUT 不该当新收到的消息")
        self.assertEqual(self.updated, [msg, msg])

    def test_distinct_uids_each_notify_once(self) -> None:
        a, b = self._in_msg(), self._in_msg()
        self.app._emit_message(a)
        self.app._emit_message(b)
        self.app._emit_message(a)
        self.assertEqual(self.received, [a, b])
        self.assertEqual(self.updated, [a])

    def test_uid_cache_is_bounded(self) -> None:
        """集合不许随聊天条数无限增长。"""
        for _ in range(_NOTIFY_UID_CACHE + 8):
            self.app._emit_message(self._in_msg())
        self.assertEqual(
            len(self.app._notified_message_uids), _NOTIFY_UID_CACHE
        )
        self.assertEqual(
            len(self.app._notified_message_order), _NOTIFY_UID_CACHE
        )


class TestGroupChatImageDelivery(unittest.TestCase):
    """群窗要能把后到的图片块补到那条占位消息上。"""

    def setUp(self) -> None:
        self.app = LinxApp()
        self.app.settings.chat_groups = [
            {"id": GROUP_ID, "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        self.app.engine._groups = None
        self.wire_gid = self.app.engine.groups()[0]["wire_gid"]
        self.session = groups_mod.group_session_id(GROUP_ID)
        self.win = GroupChatWindow(
            self.app, GROUP_ID, palette=get_palette("fluent")
        )
        self.addCleanup(self.win.deleteLater)
        self.win.message_view.clear_all()
        self.png = _make_png()

    def _placeholder(self) -> Message:
        return Message(
            peer_ip=self.session,
            peer_name="ttt",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            note=groups_mod.group_wire_sender(
                "DESKTOP-SG7APHV", "haha", PEER_MAC, PEER_IP
            ),
        )

    def test_replay_adds_the_image_block_instead_of_a_time_stamp_only(self) -> None:
        msg = self._placeholder()
        self.win._on_message(msg)
        self.assertTrue(self.win.message_view.has_uid(msg.uid))
        self.assertEqual(
            self.win.message_view._kinds_of(msg.uid), {"head"},
            "占位刚到时只有消息头（用户说的『一个接收时间』）",
        )

        msg.attachments = [
            Attachment(file_id=0, name=os.path.basename(self.png),
                       size=os.path.getsize(self.png), local_path=self.png)
        ]
        self.win._on_message(msg)        # 重放：这次带图
        kinds = self.win.message_view._kinds_of(msg.uid)
        self.assertIn("image", kinds, "★ 图片块必须补到原来那条消息上")
        self.assertEqual(self.win.message_view.uid_count(), 1, "不许变成两条消息")
        self.assertIn(msg.uid, self.win.message_view._image_paths)

    def test_update_message_falls_back_to_append_when_uid_missing(self) -> None:
        """MessageView.update_message 返回 False ⇒ 必须改成追加，不能静默丢。"""
        msg = self._placeholder()
        self.win.update_message(msg)
        self.assertTrue(self.win.message_view.has_uid(msg.uid))
        self.assertEqual(self.win.message_view.uid_count(), 1)

    def test_other_group_is_still_ignored(self) -> None:
        msg = self._placeholder()
        msg.peer_ip = groups_mod.group_session_id("some-other-group")
        self.win._on_message(msg)
        self.win.update_message(msg)
        self.assertEqual(self.win.message_view.uid_count(), 0)

    def test_end_to_end_placeholder_then_chunks_paints_the_image(self) -> None:
        """真链路：0x400023 组播占位 → 0xC0 分块收齐 → 群窗出现图。"""
        service = self.app.engine.service
        service._send_to = lambda ip, data: True
        datagram = gmsg.build_datagram(
            "haha", "DESKTOP-SG7APHV", PEER_MAC, self.wire_gid,
            30_000_000, " " + make_marker(TID),
        )
        service._on_group_datagram(datagram, (PEER_IP, 2425))
        self.assertEqual(self.win.message_view.uid_count(), 1)
        uid = next(iter(self.win.message_view._uids))
        self.assertEqual(self.win.message_view._kinds_of(uid), {"head"})

        with open(self.png, "rb") as fp:
            self.app.engine._on_inline_image_data(PEER_IP, fp.read(), TID, None)

        self.assertIn(
            "image", self.win.message_view._kinds_of(uid),
            "★ 0xC0 收齐后群窗必须把图画出来，不能只剩时间戳",
        )
        self.assertEqual(self.win.message_view.uid_count(), 1)


class TestNoDuplicateGroupToast(unittest.TestCase):
    """挂图重放不许再弹一条 [文件] xxx.bmp 通知。"""

    def test_only_the_first_broadcast_notifies(self) -> None:
        app = LinxApp()
        toasts: list[tuple[str, str]] = []
        fake = SimpleNamespace(
            app=SimpleNamespace(
                settings=SimpleNamespace(do_not_disturb=False,
                                         sound_enabled=False),
                peer=lambda ip: None,
            ),
            _toast=lambda title, text, **kw: toasts.append((title, text)),
            chat_windows={},
        )
        app.messageReceived.connect(lambda m: MainWindow._on_message(fake, m))
        app.messageUpdated.connect(
            lambda m: MainWindow._on_message_update(fake, m)
        )
        msg = Message(
            peer_ip=groups_mod.group_session_id(GROUP_ID),
            peer_name="ttt", direction=Direction.IN,
            kind=MessageKind.IMAGE, state=MessageState.ACKED,
        )
        app._emit_message(msg)           # 占位
        msg.attachments = [
            Attachment(file_id=0, name="linx-75475ce2-e1766d0d.bmp",
                       size=3124, local_path=_make_png())
        ]
        app._emit_message(msg)           # 挂图重放
        self.assertEqual(len(toasts), 1, "★ 群图只许通知一次")
        self.assertNotIn("[文件]", toasts[0][1],
                         "挂图重放不该再弹 [文件] xxx.bmp")


if __name__ == "__main__":
    unittest.main()
