"""待接收的文件邀约**不许随聊天窗一起消失**（§2.141，用户 2026-11-20 报的）。

**用户原话**：`复刻版收到原版发来的文件关闭聊天窗再次打开后，待接收的文件就不显示了。`

根因：这条状态只活在聊天窗右侧那块面板（``TransferPanel.offers``）里，而聊天窗
默认 ``release_resource_after_close=True`` —— 关窗就 ``deleteLater()``，面板连同
里面的邀约对象一起销毁；重开是**新窗口**，接收区空的，可对端还在那边等。

现在邀约的权威副本在引擎（``LinxEngine._pending_offers``），窗口只是视图：
``ChatWindow.__init__`` 末尾按 ip 从引擎取回来重新挂上；用户点了接收/拒收之后
再由窗口把引擎里那条注销（``forget_pending_offer``）。

全部离屏跑，不需要真网络。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER = "172.28.88.232"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeApp(QObject):
    """聊天窗要的那几个钩子；真正的引擎状态还是走 `LinxEngine`。"""

    peersChanged = Signal()
    messageReceived = Signal(object)
    messageUpdated = Signal(object)

    def __init__(self, engine: LinxEngine, settings: Settings) -> None:
        super().__init__()
        self.engine = engine
        self.settings = settings
        self.accepted: list[tuple] = []
        self.rejected: list[tuple] = []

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

    def accept_files(self, peer_ip, attachments, packet_no=0, save_dir=None):
        self.accepted.append((peer_ip, [a.name for a in attachments], packet_no))

    def reject_files(self, peer_ip, attachments, packet_no=0):
        self.rejected.append((peer_ip, [a.name for a in attachments], packet_no))

    def send_image(self, peer_ip, path):
        return None

    def set_send_speed_limit(self, limit):
        return None


class TestPendingOffersSurviveTheWindow(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.settings = Settings(user_name="Alice", port=2425)
        self.settings.download_dir = self.tmp.name
        self.engine = LinxEngine(
            self.settings,
            history=History(os.path.join(self.tmp.name, "linx.db")),
            host_name="host-a",
            callbacks=EngineCallbacks(),
        )
        self.engine.service.peers[PEER] = Peer(
            ip=PEER, name="haha", host="DESKTOP-SG7APHV", login_name="haha",
        )
        self.app = _FakeApp(self.engine, self.settings)

    def tearDown(self) -> None:
        try:
            self.engine.stop()
        except Exception:                       # noqa: BLE001 - 没 start 过也算正常
            pass
        self.tmp.cleanup()

    # ---- 夹具 ----

    def _deliver(self, name: str = "报告.docx", packet_no: int = 7,
                 file_id: int = 3) -> Attachment:
        """冒充原版发来一条文件邀约（走引擎的真实入口）。"""
        att = Attachment(file_id=file_id, name=name, size=128)
        self.engine._on_file_offer(PEER, [att], packet_no)   # noqa: SLF001
        return att

    def _window(self) -> ChatWindow:
        win = ChatWindow(self.app, PEER, palette=get_palette("fluent"))
        self.addCleanup(self._safe_delete, win)
        return win

    @staticmethod
    def _safe_delete(win) -> None:
        """用例里已经 ``deleteLater`` 过的窗口，收尾时别再碰它。

        直接 ``win.deleteLater()`` 会抛 ``Internal C++ object already deleted``
        —— 那说明对象没了，本来就没什么可删的。
        """
        try:
            win.deleteLater()
        except RuntimeError:
            pass

    def _rows(self, win: ChatWindow) -> list[str]:
        panel = win.recv_panel
        return [att.name for _offer, att in panel.offer_items()]

    # ---- 用例 ----

    def test_offer_is_kept_by_the_engine(self) -> None:
        """引擎先登记，再通知界面 —— 界面拿到的必须是**登记表里那一个**。"""
        self._deliver()
        offers = self.engine.pending_offers(PEER)
        self.assertEqual(len(offers), 1)
        self.assertEqual([a.name for a in offers[0].attachments], ["报告.docx"])
        # 主窗那条路径（§2.141）取到的就是同一个对象，不是又造一个
        self.assertIs(self.engine.pending_offer(PEER, 7), offers[0])

    def test_duplicate_offer_reuses_the_same_object(self) -> None:
        """原版重发同一条邀约（同报文号）不许变成两条。"""
        self._deliver()
        first = self.engine.pending_offer(PEER, 7)
        self._deliver("另一个名字.docx")
        self.assertEqual(len(self.engine.pending_offers(PEER)), 1)
        self.assertIs(self.engine.pending_offer(PEER, 7), first)
        self.assertEqual(
            [a.name for a in first.attachments], ["报告.docx"],
            "重发不许把新附件塞进已经登记的那条里",
        )

    def test_reopened_window_shows_the_pending_offer(self) -> None:
        """★ 回归主判据：关掉聊天窗再打开，待接收那几行**还在**。"""
        self._deliver()
        win = self._window()
        self.assertEqual(self._rows(win), ["报告.docx"], "新窗口要能看到待接收")

        win.close()                      # 主窗默认会 deleteLater，这里照做
        win.deleteLater()
        QTest.qWait(50)

        again = self._window()
        self.assertEqual(self._rows(again), ["报告.docx"], "重开窗口不许把它弄丢")
        self.assertFalse(
            again.recv_panel.isHidden(), "有邀约时接收区必须是显示状态"
        )

    def test_rejected_offer_is_not_restored(self) -> None:
        """拒收之后引擎里那条必须一起注销，否则重开窗口它又冒出来。"""
        self._deliver()
        win = self._window()
        win._reject_offers(win.recv_panel.offer_items())      # noqa: SLF001
        self.assertEqual(self.app.rejected[0][1], ["报告.docx"])
        self.assertEqual(self.engine.pending_offers(PEER), [])

        win.close()
        win.deleteLater()
        QTest.qWait(50)
        again = self._window()
        self.assertEqual(self._rows(again), [], "拒掉的邀约不许复活")
        self.assertTrue(again.recv_panel.isHidden())

    def test_accepted_offer_is_not_restored(self) -> None:
        """接收同理：摘空即注销。"""
        att = self._deliver()
        win = self._window()
        win._accept_offers(win.recv_panel.offer_items())      # noqa: SLF001
        self.assertEqual(self.app.accepted[0][1], [att.name])
        self.assertEqual(self.engine.pending_offers(PEER), [])

    def test_auto_accept_does_not_register_anything(self) -> None:
        """勾了「自动接收」时根本不该留待决策记录（否则重开窗口冒出幽灵行）。"""
        self.settings.auto_accept_files = True
        self._deliver()
        self.assertEqual(self.engine.pending_offers(PEER), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
