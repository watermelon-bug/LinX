# -*- coding: utf-8 -*-
"""把成员移出群 = 广播 ``0xC8`` 退群通知（README §2.224）。

用户 2026-12-04：「发送向原版退群消息没反应。原版向复刻版发退群也没反应。」

查出来的是：**「向选择的用户发送退群消息」那颗按钮一条报文都没发** ——
只改本地名单，还弹「已向 N 人发送退群消息」（和 §2.90 之前那个假邀请同一个病）。

这里钉三件事：

1. `service.send_group_leave(..., leaver_*)` 的**身份是离开的那个人**
   （封套 MAC + 正文里的 MAC 必须一致，§2.106 的原版样本就是这样）；
2. `engine.kick_group_members()` 真的把报文发出去，并在成功后摘掉成员；
3. 群标识不合法时**不发**、老老实实报失败（不许假报成功）。

跑法::

    python -m unittest tests.test_kick_members -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.net.service import LinxService  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

GID = "9c7c6049"
PEER_IP = "172.29.7.53"
PEER_MAC = "00155D011101"
PEER_HOST = "DESKTOP-SG7APHV"


class _FakeTransport:
    def __init__(self) -> None:
        self.unicast: list[tuple[str, bytes]] = []
        self.multicast: list[bytes] = []

    def send_multicast(self, data, group_addr, port=None):   # noqa: ANN001
        self.multicast.append(bytes(data))
        return 1

    def send(self, data, ip, port=None):                     # noqa: ANN001
        self.unicast.append((ip, bytes(data)))
        return True


class TestLeaveNotice(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="linx_kick_")
        self.addCleanup(self.tmp.cleanup)

    def test_notice_carries_the_leaver_identity(self) -> None:
        """正文和封套 MAC 都必须是**被移出的人**，不是我们自己。"""
        svc = LinxService("Tester", host_name="MYHOST")
        fake = _FakeTransport()
        svc.transport = fake

        ok = svc.send_group_leave(
            GID, 12345, ip=PEER_IP,
            leaver_name="haha", leaver_host=PEER_HOST, leaver_mac=PEER_MAC,
        )
        self.assertTrue(ok)
        self.assertTrue(fake.multicast, "组播那份没发")
        data = fake.multicast[0]
        self.assertIn(PEER_MAC.encode("ascii"), data, "封套里没有对方的 MAC")
        self.assertIn(PEER_HOST.encode("ascii"), data, "封套/正文里没有对方的主机名")
        # 群报文的载荷是加密的（Blowfish-CBC），这里只验命令号与"真有载荷"
        from linx.protocol import group_message as gmsg

        self.assertEqual(gmsg.group_command_of(data), gmsg.CMD_GROUP_LEAVE)
        self.assertGreater(len(data.split(b"#", 7)[7]), 20, "载荷太短，像空包")

    def test_kick_removes_member_and_sends(self) -> None:
        settings = Settings()
        settings.user_name = "Tester"
        history = History(os.path.join(self.tmp.name, "k.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="MYHOST")
        fake = _FakeTransport()
        engine.service.transport = fake

        group = groups_mod.create(engine.groups(), "323", [PEER_IP])
        group["wire_gid"] = GID
        engine._group_macs[PEER_IP] = PEER_MAC          # noqa: SLF001
        engine.service.peers[PEER_IP] = type(
            "P", (), {"ip": PEER_IP, "host": PEER_HOST, "name": "haha"}
        )()

        sent, failed = engine.kick_group_members(group["id"], [PEER_IP])
        self.assertEqual((sent, failed), (1, []))
        self.assertTrue(fake.multicast, "一条报文都没发出去（1.9.69 及以前就是这样）")
        self.assertIn(PEER_MAC.encode("ascii"), fake.multicast[0])
        self.assertNotIn(PEER_IP, group.get("members") or [], "成员没摘掉")

    def test_unknown_mac_does_not_send_with_our_mac(self) -> None:
        """★★ 1.9.71（§2.225）：学不到对方的 MAC 就**不发**。

        实测事故：`_group_macs` 里没有对方时，`send_group_leave` 回退到
        `primary_mac()`（**我们自己的**）—— 原版收到后只打一行
        "DESKTOP-SG7APHV(7070FC074F17) 离开了此群."，**却把他留在群里还能收发**，
        因为那个 MAC 根本不是群成员表里的任何一个人。宁可不发，也不能发错的。
        """
        settings = Settings()
        history = History(os.path.join(self.tmp.name, "u.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="MYHOST")
        fake = _FakeTransport()
        engine.service.transport = fake
        group = groups_mod.create(engine.groups(), "323", [PEER_IP])
        group["wire_gid"] = GID
        # 不设置 _group_macs / peer_macs ⇒ MAC 未知
        engine.service.peer_macs.clear()
        sent, failed = engine.kick_group_members(group["id"], [PEER_IP])
        self.assertEqual(sent, 0)
        self.assertEqual(failed, [PEER_IP], "MAC 未知时必须报失败")
        self.assertFalse(fake.multicast, "不许拿我们自己的 MAC 顶替")

    def test_mac_is_learned_from_any_inbound_datagram(self) -> None:
        """封套第 3 段就是对方的 MAC —— 任何入站报文都能学到（不必先聊过天）。"""
        svc = LinxService("Tester", host_name="MYHOST")
        raw = (
            b"1_lbt6_0#262272#" + PEER_MAC.encode() + b"#0#0#0#4000#"
            b"9:1796397123:haha:DESKTOP-SG7APHV:472:0\x00"
        )
        svc._remember_peer_mac(PEER_IP, raw)          # noqa: SLF001
        self.assertEqual(svc.peer_macs.get(PEER_IP), PEER_MAC)
        # 不像 MAC 的字段不能被当成 MAC
        svc._remember_peer_mac("9.9.9.9", b"1_lbt6_0#1#notamac#0#0#0#4000#x")  # noqa: SLF001
        self.assertNotIn("9.9.9.9", svc.peer_macs)

    def test_bad_gid_reports_failure_instead_of_pretending(self) -> None:
        settings = Settings()
        history = History(os.path.join(self.tmp.name, "b.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="MYHOST")
        fake = _FakeTransport()
        engine.service.transport = fake
        group = groups_mod.create(engine.groups(), "nogid", [PEER_IP])
        # create() 会自动编一个群号 ⇒ 这里强行抹掉，只为验证"没群标识就不发"
        group["wire_gid"] = ""
        sent, failed = engine.kick_group_members(group["id"], [PEER_IP])
        self.assertEqual(sent, 0)
        self.assertEqual(failed, [PEER_IP], "没有群标识时不许假报成功")
        self.assertFalse(fake.multicast)


if __name__ == "__main__":
    unittest.main()
