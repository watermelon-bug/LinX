"""打开聊天窗 / 群聊窗**留白**，不回显最近消息（§2.145，1.9.6）。

**用户原话**（2026-11-20 23:13）：

    > 打开对话框或者群窗口，不要显示最后的消息，要显示空白

以前 ``ChatWindow.__init__`` / ``GroupChatWindow._select_group`` 都会把最近
``PAGE_SIZE`` 条铺出来（200 / 150 条）。改为 ``load_history(limit=HISTORY_ON_OPEN)``，
``HISTORY_ON_OPEN = 0``。

**留白 ≠ 丢历史**：``load_history(limit=N)`` 照旧能回显，
「查看完整聊天记录」/「查看完整群聊天记录」走 ``HistoryViewer``（另一条路）。

⚠️ 容易写错的一处：不能直接把 ``limit=0`` 交给 ``history_messages(limit=0)``
—— 那是"不限条数"，会把**全部**历史读出来，和要求正好相反。两个窗口都在
``load_history`` 开头 ``if limit <= 0`` 短路。

全部离屏跑。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import Direction, Message, MessageKind, MessageState  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402
from linx.ui import chat_window as cw  # noqa: E402
from linx.ui import group_chat as gc  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER = "172.28.88.11"
GROUP = {"id": "g1", "name": "研发组"}


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeApp(QObject):
    """两个窗口都要的那几个钩子（真状态仍走 `LinxEngine`）。"""

    peersChanged = Signal()
    messageReceived = Signal(object)
    messageUpdated = Signal(object)
    groupsChanged = Signal()

    def __init__(self, engine: LinxEngine, settings: Settings) -> None:
        super().__init__()
        self.engine = engine
        self.settings = settings

    def peer(self, ip):
        return self.engine.service.peers.get(ip)

    def is_online(self, ip: str) -> bool:
        return ip in self.engine.service.peers

    def update_settings(self, **kwargs) -> None:
        for key, value in kwargs.items():
            setattr(self.settings, key, value)

    def conversation(self, ip):
        return self.engine.conversation(ip)

    def all_transfers(self):
        return self.engine.all_transfers()

    def accept_files(self, *a, **k):
        return None

    def reject_files(self, *a, **k):
        return None

    def send_image(self, *a, **k):
        return None

    def set_send_speed_limit(self, limit):
        return None


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.settings = Settings(user_name="Alice", port=2425)
        self.settings.download_dir = self.tmp.name
        self.settings.chat_groups = [dict(GROUP)]
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.engine = LinxEngine(
            self.settings,
            history=self.history,
            host_name="host-a",
            callbacks=EngineCallbacks(),
        )
        self.engine.service.peers[PEER] = Peer(
            ip=PEER, name="haha", host="DESKTOP-SG7", login_name="haha"
        )
        self.app = _FakeApp(self.engine, self.settings)

    def tearDown(self) -> None:
        try:
            self.engine.stop()
        except Exception:                       # noqa: BLE001 - 没 start 过也算正常
            pass
        self.tmp.cleanup()

    @staticmethod
    def _safe(win) -> None:
        try:
            win.close()
            win.deleteLater()
        except RuntimeError:
            pass

    def _seed(self, peer_ip: str, count: int = 5) -> None:
        for i in range(count):
            self.history.add_message(
                Message(
                    peer_ip=peer_ip,
                    text=f"历史 {i}",
                    direction=Direction.IN,
                    kind=MessageKind.TEXT,
                    state=MessageState.ACKED,
                )
            )


class TestChatWindowOpensBlank(_Base):
    def test_opens_blank_even_with_history_in_the_database(self) -> None:
        self._seed(PEER, 5)
        self.assertEqual(len(self.history.recent_messages(PEER, limit=10)), 5)

        win = cw.ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)

        self.assertEqual(win.message_view.uid_count(), 0, "开窗必须留白")
        # 文档里只剩那个空白块 —— 一个字都没有
        self.assertEqual(win.message_view.document().blockCount(), 1)
        self.assertEqual(win.message_view.toPlainText().strip(), "")

    def test_constant_is_zero(self) -> None:
        """``HISTORY_ON_OPEN`` 就是那个开关；改成非 0 就等于回退旧行为。"""
        self.assertEqual(cw.HISTORY_ON_OPEN, 0)

    def test_history_is_still_reachable_on_demand(self) -> None:
        """留白不等于丢历史：显式要多少条就给多少条。"""
        self._seed(PEER, 5)
        win = cw.ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)

        win.load_history(limit=5)
        self.assertEqual(win.message_view.uid_count(), 5)
        self.assertTrue(win._loaded_all)          # noqa: SLF001

        # 传 0 又清回空白（`messages[-0:]` 会铺全部，别踩）
        win.load_history(limit=0)
        self.assertEqual(win.message_view.uid_count(), 0)

    def test_new_message_still_shows_up(self) -> None:
        """开窗后收到的新消息照常追加 —— 用户要看的是"刚来的"。"""
        win = cw.ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)

        win.append_message(
            Message(
                peer_ip=PEER, text="刚来的", direction=Direction.IN,
                kind=MessageKind.TEXT, state=MessageState.ACKED,
            )
        )
        self.assertEqual(win.message_view.uid_count(), 1)
        self.assertIn("刚来的", win.message_view.toPlainText())

    def test_switching_skin_keeps_a_blank_window_blank(self) -> None:
        """★ 换肤会重读一遍消息，**条数必须按当前可见条数来**。

        原来是 ``load_history(max(PAGE_SIZE, uid_count()))`` —— 空白窗换个皮肤
        就突然铺出 200 条历史，把留白（§2.145）破坏掉。现在传 ``uid_count()``，
        0 就还是 0。
        """
        self._seed(PEER, 5)
        win = cw.ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)
        self.assertEqual(win.message_view.uid_count(), 0)

        win.apply_palette(get_palette("linx"))
        self.assertEqual(win.message_view.uid_count(), 0, "换肤后仍应留白")

        # 反过来：手动加载过 3 条，换肤后还是 3 条（不多不少）
        win.load_history(limit=3)
        win.apply_palette(get_palette("fluent"))
        self.assertEqual(win.message_view.uid_count(), 3)


class TestGroupChatWindowOpensBlank(_Base):
    def _seed_group(self, count: int = 4) -> str:
        session = groups_mod.group_session_id(GROUP["id"])
        self._seed(session, count)
        return session

    def test_opens_blank_even_with_group_history(self) -> None:
        session = self._seed_group(4)
        self.assertEqual(len(self.history.recent_messages(session, limit=10)), 4)

        win = gc.GroupChatWindow(self.app, GROUP["id"], palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)

        self.assertEqual(win.message_view.uid_count(), 0, "开群窗必须留白")
        self.assertEqual(win.message_view.toPlainText().strip(), "")

    def test_constant_is_zero(self) -> None:
        self.assertEqual(gc.HISTORY_ON_OPEN, 0)

    def test_switching_group_also_stays_blank(self) -> None:
        """切到另一个群也算"重新打开一个会话"，一律留白。"""
        other = {"id": "g2", "name": "运维组"}
        self.settings.chat_groups = [dict(GROUP), other]
        self._seed_group(3)
        self._seed(groups_mod.group_session_id("g2"), 3)

        win = gc.GroupChatWindow(self.app, GROUP["id"], palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)
        self.assertEqual(win.message_view.uid_count(), 0)

        win.select_group("g2")
        self.assertEqual(win.message_view.uid_count(), 0)

    def test_history_is_still_reachable_on_demand(self) -> None:
        self._seed_group(4)
        win = gc.GroupChatWindow(self.app, GROUP["id"], palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)

        win.load_history(limit=4)
        self.assertEqual(win.message_view.uid_count(), 4)

        win.load_history(limit=0)
        self.assertEqual(win.message_view.uid_count(), 0)


class TestScreenshotDropdown(_Base):
    """§2.151 单聊窗截图：下拉两项 + 藏的是聊天窗 + 截完图回输入区。

    用户 2026-11-21：`普通聊天窗口的截图也要加入隐藏或者显示当前窗口的选项，
    当选择隐藏当前窗口时，要隐藏聊天窗，截图完成后，要自动显示聊天窗并且截
    下来的图要显示在聊天输入区待发送。`

    以前这颗按钮只是 ``screenshotRequested``（主窗去藏**自己**再截图），聊天窗
    盖在屏幕上照样被截进去 —— 所以这里钉住 ``hide_window is win``。
    """

    def _win(self):
        win = cw.ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe, win)
        return win

    def test_menu_has_the_two_original_items(self) -> None:
        # ★ 1.9.75（§2.229）：原版那颗下拉是**单独的小箭头**（shot_arrow），
        #   菜单挂在 `_shot_menu` 上，不再是 shot_btn.menu()。
        win = self._win()
        menu = win._shot_menu
        self.assertIsNotNone(menu, "截图那颗必须带下拉菜单")
        self.assertTrue(hasattr(win, "shot_arrow"), "下拉箭头控件丢了")
        self.assertEqual(
            [a.text() for a in menu.actions()],
            ["截图时隐藏当前窗口", "截图时显示当前窗口"],
        )
        self.assertTrue(all(a.isCheckable() for a in menu.actions()))

    def test_choice_is_written_to_the_shared_setting(self) -> None:
        """与主窗「个性设置」、群聊窗共用同一个开关，勾选态也跟着走。"""
        win = self._win()
        win._shot_menu.hide_action.trigger()
        self.assertTrue(self.settings.screenshot_hide_window)
        self.assertTrue(win._shot_menu.hide_action.isChecked())
        win._shot_menu.show_action.trigger()
        self.assertFalse(self.settings.screenshot_hide_window)
        self.assertTrue(win._shot_menu.show_action.isChecked())

    def test_click_starts_capture_on_this_window_and_image_goes_to_input(self) -> None:
        from PySide6.QtGui import QImage

        calls: list = []

        def fake_start(callback, parent=None, hide_window=None):
            calls.append((callback, parent, hide_window))
            return True

        self.app.start_screenshot = fake_start          # type: ignore[attr-defined]
        win = self._win()
        win._pick_screenshot()                          # noqa: SLF001
        self.assertEqual(len(calls), 1, "没调到截图入口（假按钮）")
        callback, parent, hide = calls[0]
        self.assertIs(parent, win, "遮罩父窗口要是聊天窗")
        self.assertIs(hide, win, "「隐藏当前窗口」必须藏聊天窗，不能藏主窗")

        # 截图落盘后的回调：图进输入区待发送（不直接发出去）
        image = QImage(6, 6, QImage.Format_RGB32)
        image.fill(0xFFFFFFFF)
        path = os.path.join(self.tmp.name, "shot.png")
        self.assertTrue(image.save(path))
        callback(path)
        self.assertEqual(win.pending_image_count(), 1, "截图没放进输入区")
        self.assertEqual(win.input.toPlainText().replace("\ufffc", "").strip(), "",
                         "只带图，不该冒出一串占位符")

    def test_falls_back_to_the_old_signal_without_a_capture_provider(self) -> None:
        """老环境（没有 app.start_screenshot）不能变哑巴：仍走主窗那条路。"""
        seen: list = []
        win = self._win()
        win.screenshotRequested.connect(seen.append)
        self.assertFalse(hasattr(self.app, "start_screenshot"))
        win._pick_screenshot()                          # noqa: SLF001
        self.assertEqual(seen, [PEER])


if __name__ == "__main__":                        # pragma: no cover
    unittest.main()
