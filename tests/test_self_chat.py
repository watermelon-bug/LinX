"""「和自己对话」—— 双击好友列表里的自己打开普通聊天窗（§2.187）。

用户 2026-11-23 原话：

    > 主界面双击自己应该打开普通对话框允许自己和自己对话发图片或者文件，
    > 抖动等，而不是弹出修改名字框。

三件事分别钉住：

1. **双击自己 = 开聊天窗**（`peer_tree` 发 `chatRequested`，不再发
   `selfProfileRequested`）；
2. **发送走本地回显**（`engine.is_self` / `_self_echo`）：文字、图片、文件、
   抖动都**不往网络上打**，但照常进会话、落库、回显。本机 IP 不在 ``peers``
   里，真发只会拿到"对方不在线"的失败消息，甚至被自己的 UDP 套接字收回来
   在好友列表里造一个"自己"；
3. **窗上的面子**：标题不出现「- 离线」、资料块写「我的资料」。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_self_chat -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# ★ 必须在 import linx 之前设：数据目录是进程级缓存。注意 LINX_HOME 只决定
#   "写到哪"，首次创建时仍会把**平台目录**的历史复制一份进来（§2.135 数据搬家）
#   —— 所以下面的自聊 IP 用一个真实数据里绝不会出现的地址，保证会话是空的。
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_selfchat_"))

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.core.application import LinxApp  # noqa: E402
from linx.model.message import Direction, MessageKind, MessageState  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.ui import chat_window as cw  # noqa: E402
from linx.ui import peer_tree as pt  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

#: 假的"本机 IP"——真的本机地址上可能已有历史记录（搬家搬过来的），空库才好断言
SELF_IP = "172.31.255.254"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class TestDoubleClickOpensTheChat(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.tree = pt.PeerTree(get_palette("fluent"), show_search=False)
        self.addCleanup(self.tree.deleteLater)
        self.self_peer = Peer(ip=SELF_IP, name="PC", host="host-a",
                              login_name="PC", group="PC")
        self.tree.populate(
            [("我的好友", [])], {SELF_IP}, self_peer=self.self_peer
        )
        self.chats: list[str] = []
        self.profiles: list[str] = []
        self.tree.chatRequested.connect(self.chats.append)
        self.tree.selfProfileRequested.connect(lambda: self.profiles.append("edit"))

    def _self_item(self):
        # 直接找带 _SELF_ROLE 的那一行（树结构变了也不会误判）
        stack = [self.tree.tree.topLevelItem(i) for i in range(self.tree.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            if item.data(0, pt._SELF_ROLE):                   # noqa: SLF001
                return item
            stack.extend(item.child(i) for i in range(item.childCount()))
        return None

    def test_double_click_self_opens_a_chat_not_the_rename_box(self) -> None:
        item = self._self_item()
        self.assertIsNotNone(item, "好友树里没有「自己」那一行")
        self.tree._on_double_click(item, 0)                  # noqa: SLF001
        self.assertEqual(self.chats, [SELF_IP], "双击自己没有开聊天窗")
        self.assertEqual(self.profiles, [], "双击自己又弹出了改名字框")


class TestSelfChatEngine(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.app = LinxApp()
        self.addCleanup(self.app.shutdown)
        self.engine = self.app.engine
        self.engine.service._local_ips = {SELF_IP}           # noqa: SLF001
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)

    def test_local_ip_is_recognised_as_self(self) -> None:
        self.assertTrue(self.app.is_self(SELF_IP))
        self.assertTrue(self.app.is_self("127.0.0.1"))
        self.assertFalse(self.app.is_self("172.28.88.11"))

    def test_text_goes_to_the_local_echo_not_the_network(self) -> None:
        with patch.object(self.engine.service, "send_text",
                          side_effect=AssertionError("自聊不该往网络上发报文")):
            msg = self.app.send_text(SELF_IP, "hello self")
        self.assertIsInstance(msg, object)
        self.assertEqual(msg.direction, Direction.OUT)
        self.assertEqual(msg.state, MessageState.SENT)
        self.assertEqual(msg.text, "hello self")
        # 落库了：会话里最后一条就是它（同一个模块里的前几条用例也往同一个
        # LINX_HOME 写过，所以只看"末尾是不是这一条"，别断言总数）
        conv = self.engine.conversation(SELF_IP)
        self.assertTrue(conv.messages)
        self.assertEqual(conv.messages[-1].uid, msg.uid)
        self.assertEqual(conv.messages[-1].text, "hello self")

    def test_image_is_stored_with_its_local_path(self) -> None:
        path = os.path.join(self.tmp.name, "pic.png")
        image = QImage(40, 30, QImage.Format_RGB32)
        image.fill(0xFF00FF00)
        self.assertTrue(image.save(path, "PNG"))
        with patch.object(self.engine.service, "send_text",
                          side_effect=AssertionError("自聊不该发报文")):
            msg, tasks = self.app.send_image(SELF_IP, path)
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertEqual(tasks, [])
        self.assertEqual(msg.attachments[0].local_path, path)

    def test_files_are_recorded_without_transfer_tasks(self) -> None:
        path = os.path.join(self.tmp.name, "a.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        msg, tasks = self.app.send_files(SELF_IP, [path], "看这个")
        self.assertEqual(msg.kind, MessageKind.FILE)
        self.assertEqual(msg.text, "看这个")
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(tasks, [], "自聊不该建传输任务")

    def test_knock_is_echoed_and_still_throttled(self) -> None:
        first = self.app.send_knock(SELF_IP)
        self.assertIsNotNone(first)
        self.assertEqual(first.kind, MessageKind.KNOCK)
        self.assertIsNone(self.app.send_knock(SELF_IP), "自聊抖动也要守 15 秒限制")


class TestSelfChatWindow(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.app = LinxApp()
        self.addCleanup(self.app.shutdown)
        self.app.engine.service._local_ips = {SELF_IP}       # noqa: SLF001
        self.win = cw.ChatWindow(self.app, SELF_IP, palette=get_palette("fluent"))
        self.addCleanup(self.win.deleteLater)
        self.app.messageUpdated.connect(self.win.update_message)

    def test_title_is_mine_and_not_offline(self) -> None:
        self.win.refresh_title()
        title = self.win.windowTitle()
        self.assertIn(self.app.settings.display_name, title)
        self.assertNotIn("离线", title, "自聊窗标题不该写「- 离线」")
        self.assertNotIn(SELF_IP, title)

    def test_peer_panel_says_my_profile(self) -> None:
        self.win.refresh_peer_info()
        self.assertEqual(self.win.peer_info_title.text(), "我的资料")

    def test_sent_text_shows_up_in_the_message_area(self) -> None:
        self.app.send_text(SELF_IP, "自言自语")
        self.assertIn("自言自语", self.win.message_view.toPlainText())


if __name__ == "__main__":
    unittest.main()
