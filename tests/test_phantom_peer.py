# -*- coding: utf-8 -*-
"""两条"凭空出现的用户/下线"的回归（README §2.230 / §2.231）。

用户 2026-12-05 反馈：

1. 「A 用户在给我发消息，A 哪来的？」——`A` / `ha` 是
   ``tests/test_loopback.py`` 的夹具身份。测试里的服务**向真实局域网广播上线**，
   正在用的客户端就把这个夹具当成一个真人加进了好友表；测试进程退出再广播下线，
   于是又收到"A 下线"。
2. 「莫名收到虚机原版下线的消息，虚机一直在线」——同一台机器换网络会留下
   多个 IP 条目（虚机实测有 172.29.7.53 / 172.17.215.217 / 192.168.69.136）。
   旧 IP 超时就被判下线，但人还在（新 IP 一直在发报文）。

跑法::

    python -m unittest tests.test_phantom_peer -q
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core.discovery import PresenceTracker  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.net.service import LinxService  # noqa: E402


class TestNoBroadcastUnderTests(unittest.TestCase):
    """§2.230：测试进程里起的服务不许广播上线/下线。"""

    def test_quiet_by_default_under_unittest(self) -> None:
        svc = LinxService("A", host_name="ha")
        self.assertTrue(
            svc._quiet_discovery,
            "unittest 进程里必须默认静默，否则会把测试夹具广播到真实局域网",
        )

    def test_can_be_forced_off(self) -> None:
        svc = LinxService("A", host_name="ha", quiet_discovery=False)
        self.assertFalse(svc._quiet_discovery, "显式要求广播时必须广播（自己的冒烟要用）")

    def test_entry_and_exit_respect_the_switch(self) -> None:
        svc = LinxService("A", host_name="ha", quiet_discovery=True)
        calls: list[str] = []
        with patch.object(svc, "entry", lambda *a, **k: calls.append("entry")), \
             patch.object(svc, "exit_broadcast", lambda *a, **k: calls.append("exit")), \
             patch.object(svc.transport, "start"), \
             patch.object(svc.transport, "stop"):
            svc.start()
            svc.stop()
        self.assertEqual(calls, [], "静默模式下一条广播都不该发")

    def test_quiet_blocks_refresh_absence_and_heartbeat(self) -> None:
        """★ 2026-12-19：静默必须覆盖**所有**上线广播入口。

        只拦 start()/stop() 不够：刷新、切状态、定时心跳都会再次广播；
        测试夹具 A@ha 就是这样在真实局域网里"复活"的。
        """
        svc = LinxService("A", host_name="ha", quiet_discovery=True)
        sent: list[bytes] = []
        with patch.object(svc.transport, "broadcast", lambda data: sent.append(data) or 0), \
             patch.object(svc.transport, "add_target"):
            svc.entry()
            svc.refresh()
            svc.set_absence(3, "在开会")
            svc.exit_broadcast()
            svc.add_subnet("192.168.1.0/24")
        self.assertEqual(sent, [], "静默模式下刷新/状态/心跳都不能发上线广播")
        self.assertEqual(svc.absence, 3, "状态本身仍应更新")
        self.assertEqual(svc.signature, "在开会")

    def test_capture_helpers_do_not_emit_real_packets(self) -> None:
        """★ 2026-12-19：测试里抓包用的 spy 只能记录，不能真的 sendto。

        之前 spy 里调 ``real_send``，把 ``A@ha`` 的「你好」直接单播到
        127.0.0.1:2425 —— 本机正在运行的客户端会把它当成真人消息收下，
        好友列表里就冒出一个会说话的「A」。
        """
        from pathlib import Path

        src = Path(__file__).with_name("test_loopback.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "return real_send(data, target, port_)",
            src,
            "抓包 spy 不能转发真实报文到网络",
        )


class TestLoopbackPeerNotPersisted(unittest.TestCase):
    """§2.230：回环对端不落库，历史库里的也要在加载时清掉。"""

    def setUp(self) -> None:
        import tempfile
        from linx.store.history import History

        self.tmp = tempfile.TemporaryDirectory(prefix="linx_peer_")
        self.addCleanup(self.tmp.cleanup)
        self.history = History(os.path.join(self.tmp.name, "h.db"))
        self.addCleanup(self.history.close)

    def test_save_peer_skips_loopback(self) -> None:
        self.history.save_peer(Peer(ip="127.0.0.1", name="A", host="ha"))
        self.assertEqual(self.history.load_peers(), [], "回环对端不许进好友库")

    def test_load_peers_purges_old_loopback_rows(self) -> None:
        with self.history._lock:                       # noqa: SLF001 - 直接塞脏数据
            self.history._conn.execute(                 # noqa: SLF001
                "INSERT INTO peers(ip,name,host,grp) VALUES('127.0.0.1','A','ha','我的好友')"
            )
        self.assertEqual(
            [p.ip for p in self.history.load_peers()], [], "老库里的回环条目要被清掉"
        )

class TestMultiIpSamePerson(unittest.TestCase):
    """§2.231：同一个人多个 IP，旧 IP 超时不能报"下线"。"""

    def _tracker(self, peers: list[Peer]) -> tuple[PresenceTracker, list[Peer]]:
        """按**生产环境**的接线搭：getter 是 engine.online_peers（绑定方法），
        peers 表挂在 engine.service.peers 上 —— `_evict()` 就是顺着这条链摘条目。"""
        table = {p.ip: p for p in peers}
        gone: list[Peer] = []

        class _Svc:
            peers = table

        class _Engine:
            service = _Svc()

            def online_peers(self) -> list[Peer]:
                return list(self.service.peers.values())

        tr = PresenceTracker(
            get_online_peers=_Engine().online_peers,
            get_known_contacts=lambda: [],
            stale_timeout=180.0,
            on_offline=gone.append,
        )
        return tr, gone, table

    def test_stale_ip_is_silent_when_another_ip_is_alive(self) -> None:
        old = Peer(ip="172.29.7.53", name="虚拟w10", host="PC-PEER")
        new = Peer(ip="192.168.69.136", name="虚拟w10", host="PC-PEER")
        old.last_seen = time.time() - 600          # 老 IP 早超时
        new.last_seen = time.time()                # 新 IP 刚说过话
        tr, gone, table = self._tracker([old, new])
        tr.sweep_now()
        self.assertEqual(gone, [], "同一台机器还有活着的 IP，不该报下线")
        self.assertNotIn(old.ip, table, "过期的 IP 条目应被静默摘掉")
        self.assertIn(new.ip, table, "活着的 IP 不能被摘")

    def test_real_offline_still_reported(self) -> None:
        only = Peer(ip="192.168.1.50", name="隔壁老王", host="PC-OTHER")
        only.last_seen = time.time() - 600
        tr, gone, _table = self._tracker([only])
        tr.sweep_now()
        self.assertEqual([p.ip for p in gone], [only.ip], "真的走了还是要报下线")


if __name__ == "__main__":
    unittest.main()
