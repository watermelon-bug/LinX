"""窗口抖动的 15 秒限流（§2.184）。

用户 2026-11-22 给的原版截图，连抖三下：

    您给对方发送了一个闪屏振动。
    您不能频繁地发送闪屏振动。
    您不能频繁地发送闪屏振动。

⇒ 同一个对端 **15 秒内只发一次**，后面那几次**一条报文都不发**，只在消息区
留一行提示。两件事分开验：

* :class:`TestEngineKnockWindow` —— 引擎的计时（``KNOCK_MIN_INTERVAL``）：
  窗口内第二次返回 ``None`` 且**没有调用**底层发送口；
* ``tests/test_ui_smoke.py::test_knock_is_throttled_...`` —— 主窗把 ``None``
  翻译成消息区那行蓝字。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_knock_throttle -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core import engine as engine_mod  # noqa: E402
from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model.message import Direction, Message, MessageKind  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

PEER_IP = "172.28.88.11"


class TestEngineKnockWindow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        # 引擎**不 start**（不绑端口），只验计时逻辑
        settings = Settings(user_name="Alice", port=2425)
        settings.download_dir = self.tmp.name
        self.engine = LinxEngine(
            settings,
            history=History(os.path.join(self.tmp.name, "linx.db")),
            host_name="host-a",
            callbacks=EngineCallbacks(),
        )
        self.engine.service.peers[PEER_IP] = Peer(
            ip=PEER_IP, name="PC", host="host-a", login_name="PC", group="PC"
        )
        self.calls: list[str] = []

        def fake_send(peer):
            self.calls.append(peer.ip)
            return Message(
                peer_ip=peer.ip, direction=Direction.OUT, packet_no=len(self.calls)
            )

        patcher = patch.object(self.engine.service, "send_knock", side_effect=fake_send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_interval_is_fifteen_seconds(self) -> None:
        """数字必须是 15 —— 这是原版实测的间隔，不是我们拍脑袋定的。"""
        self.assertEqual(engine_mod.KNOCK_MIN_INTERVAL, 15.0)

    def test_first_knock_goes_out(self) -> None:
        msg = self.engine.send_knock(PEER_IP)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.kind, MessageKind.KNOCK)
        self.assertEqual(self.calls, [PEER_IP])

    def test_second_knock_within_the_window_is_dropped(self) -> None:
        """窗口内再抖：返回 None，而且**底层一条都没发**。"""
        self.engine.send_knock(PEER_IP)
        self.assertIsNone(self.engine.send_knock(PEER_IP))
        self.assertEqual(self.calls, [PEER_IP], "15 秒内第二次抖动居然真的发出去了")

    def test_after_the_window_it_sends_again(self) -> None:
        """把上次时刻往前推 15.1 秒（不 sleep）⇒ 又能发了。"""
        self.engine.send_knock(PEER_IP)
        self.engine._knock_at[PEER_IP] -= engine_mod.KNOCK_MIN_INTERVAL + 0.1  # noqa: SLF001
        self.assertIsNotNone(self.engine.send_knock(PEER_IP))
        self.assertEqual(self.calls, [PEER_IP, PEER_IP])

    def test_window_is_per_peer(self) -> None:
        """限流按人算：抖了 A 不影响立刻抖 B。"""
        other = "172.28.88.22"
        self.engine.service.peers[other] = Peer(
            ip=other, name="b", host="host-b", login_name="b", group="b"
        )
        self.assertIsNotNone(self.engine.send_knock(PEER_IP))
        self.assertIsNotNone(self.engine.send_knock(other))
        self.assertEqual(self.calls, [PEER_IP, other])


if __name__ == "__main__":
    unittest.main()
