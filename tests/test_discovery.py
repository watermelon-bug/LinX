"""在线状态跟踪测试。

重点验证"原版做不到、复写补上"的两件事：

  1. 超时清理 —— 对方崩溃/断网时没有任何报文，必须靠超时把它判离线，
     否则好友列表里会长期挂着一堆"幽灵好友"。
  2. 按主机名去重 —— 多网卡机器对每个网卡广播一次，不去重就会重复显示。
"""

from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core.discovery import PresenceTracker, _dedupe_by_host  # noqa: E402
from linx.model.peer import Peer  # noqa: E402


class FakeService:
    """扮演 LinxService 的最小替身：只需要一个 peers 字典。"""

    def __init__(self) -> None:
        self.peers: dict[str, Peer] = {}

    def online_peers(self) -> list[Peer]:
        return list(self.peers.values())


def make_tracker(service: FakeService, known: list[Peer] | None = None, **kw):
    offline_seen: list[Peer] = []
    tracker = PresenceTracker(
        get_online_peers=service.online_peers,
        get_known_contacts=lambda: list(known or []),
        on_offline=offline_seen.append,
        **kw,
    )
    return tracker, offline_seen


class TestSweep(unittest.TestCase):
    def test_stale_peer_is_evicted_and_reported(self) -> None:
        svc = FakeService()
        fresh = Peer(ip="10.0.0.1", name="新鲜的", host="h1")
        stale = Peer(ip="10.0.0.2", name="掉线的", host="h2")
        stale.last_seen = time.time() - 9999
        svc.peers = {"10.0.0.1": fresh, "10.0.0.2": stale}

        tracker, offline_seen = make_tracker(svc, stale_timeout=180)
        gone = tracker.sweep_now()

        self.assertEqual([p.ip for p in gone], ["10.0.0.2"])
        self.assertNotIn("10.0.0.2", svc.peers, "超时对端应从在线表移除")
        self.assertIn("10.0.0.1", svc.peers, "活跃对端不能被误伤")
        self.assertEqual([p.ip for p in offline_seen], ["10.0.0.2"])

    def test_offline_callback_fires_once(self) -> None:
        """重复扫描不应反复回调，否则界面会刷屏。"""
        svc = FakeService()
        stale = Peer(ip="10.0.0.2", name="掉线的")
        stale.last_seen = time.time() - 9999
        svc.peers = {"10.0.0.2": stale}

        tracker, offline_seen = make_tracker(svc, stale_timeout=180)
        tracker.sweep_now()
        tracker.sweep_now()
        tracker.sweep_now()
        self.assertEqual(len(offline_seen), 1)

    def test_activity_clears_offline_mark(self) -> None:
        """对方又冒泡了，就不该再被判离线。"""
        svc = FakeService()
        peer = Peer(ip="10.0.0.3", name="回来了")
        svc.peers = {"10.0.0.3": peer}

        tracker, _ = make_tracker(svc, stale_timeout=180)
        tracker.note_activity("10.0.0.3")

        peer.last_seen = time.time() - 9999
        # 先手动标一次离线
        tracker.sweep_now()
        self.assertNotIn("10.0.0.3", svc.peers)

        # 重新上线：重置 last_seen 并清标记
        peer.touch()
        svc.peers = {"10.0.0.3": peer}
        tracker.note_activity("10.0.0.3")
        self.assertEqual(tracker.sweep_now(), [])

    def test_counts(self) -> None:
        svc = FakeService()
        svc.peers = {
            "10.0.0.1": Peer(ip="10.0.0.1", name="A", absence=0),
            "10.0.0.2": Peer(ip="10.0.0.2", name="B", absence=1),
            "10.0.0.3": Peer(ip="10.0.0.3", name="C", absence=1),
        }
        tracker, _ = make_tracker(svc)
        self.assertEqual(tracker.online_count(), 3)
        summary = tracker.absence_summary()
        self.assertEqual(summary.get("在线"), 1)
        self.assertEqual(summary.get("暂离"), 2)


class TestHeartbeat(unittest.TestCase):
    """§2.28：IPMSG 生态没有心跳，安静的原版会被 180s 超时误判离线。

    主修是定期重广播 ``BR_ENTRY``（``refresh_callback``）——
    原版回 ``ANSENTRY``，``last_seen`` 就续上了。
    """

    def test_heartbeat_fires_periodically(self) -> None:
        beats: list[float] = []
        tracker, _ = make_tracker(
            FakeService(),
            sweep_interval=0.05,
            heartbeat_interval=0.1,
            refresh_callback=lambda: beats.append(time.time()),
        )
        tracker.start()
        try:
            time.sleep(0.5)
        finally:
            tracker.stop()
        self.assertGreaterEqual(len(beats), 2, "0.5s / 0.1s 心跳至少该跳 2 次")

    def test_no_callback_no_crash(self) -> None:
        tracker, _ = make_tracker(
            FakeService(), sweep_interval=0.05, heartbeat_interval=0.05
        )
        tracker.start()  # refresh_callback=None：不心跳、不抛异常
        try:
            time.sleep(0.15)
        finally:
            tracker.stop()

    def test_zero_interval_disables_heartbeat(self) -> None:
        beats: list[float] = []
        tracker, _ = make_tracker(
            FakeService(),
            sweep_interval=0.05,
            heartbeat_interval=0,
            refresh_callback=lambda: beats.append(time.time()),
        )
        tracker.start()
        try:
            time.sleep(0.2)
        finally:
            tracker.stop()
        self.assertEqual(beats, [], "heartbeat_interval=0 应禁用心跳")

    def test_beat_failure_does_not_kill_loop(self) -> None:
        calls = {"n": 0}

        def boom() -> None:
            calls["n"] += 1
            raise RuntimeError("心跳炸了")

        tracker, _ = make_tracker(
            FakeService(),
            sweep_interval=0.05,
            heartbeat_interval=0.08,
            refresh_callback=boom,
        )
        tracker.start()
        try:
            time.sleep(0.3)
        finally:
            tracker.stop()
        self.assertGreaterEqual(calls["n"], 2, "单次心跳异常后循环必须继续")


class TestGrouping(unittest.TestCase):
    def _build(self):
        svc = FakeService()
        online = [
            Peer(ip="10.0.0.1", name="张三", host="pc-zhang", group="研发部",
                 login_name="zhangsan", signature="努力搬砖"),
            Peer(ip="10.0.0.2", name="李四", host="pc-li", group="研发部",
                 login_name="lisi"),
            Peer(ip="10.0.0.3", name="王五", host="pc-wang", group="销售部"),
        ]
        svc.peers = {p.ip: p for p in online}
        known = [
            Peer(ip="10.0.0.9", name="赵六", host="pc-zhao", group="销售部"),
        ]
        tracker, _ = make_tracker(svc, known)
        return tracker, svc, online, known

    def test_groups_sorted_with_default_first(self) -> None:
        tracker, _svc, _online, _known = self._build()
        groups = tracker.grouped()
        names = [g for g, _ in groups]
        self.assertEqual(names, sorted(names), "分组应按名称排序")
        self.assertIn("研发部", names)
        self.assertIn("销售部", names)

    def test_default_group_pinned_to_top(self) -> None:
        svc = FakeService()
        svc.peers = {
            "10.0.0.1": Peer(ip="10.0.0.1", name="甲", host="h1", group="AAA"),
            "10.0.0.2": Peer(ip="10.0.0.2", name="乙", host="h2", group="我的好友"),
        }
        tracker, _ = make_tracker(svc)
        names = [g for g, _ in tracker.grouped()]
        self.assertEqual(names[0], "我的好友", "「我的好友」应置顶，即使字母序不在最前")

    def test_offline_hidden_when_requested(self) -> None:
        tracker, _svc, _online, _known = self._build()
        with_offline = tracker.grouped(show_offline=True)
        without = tracker.grouped(show_offline=False)

        def total(groups):
            return sum(len(peers) for _, peers in groups)

        self.assertEqual(total(with_offline), 4)
        self.assertEqual(total(without), 3)

    def test_online_sorts_before_offline(self) -> None:
        """离线好友排在同组在线好友之后。"""
        tracker, _svc, _online, _known = self._build()
        groups = dict(tracker.grouped(sort_by="name"))
        sales = groups["销售部"]
        self.assertEqual(sales[0].name, "王五", "在线的王五应排在离线的赵六前面")

    def test_keyword_filter(self) -> None:
        tracker, _svc, _online, _known = self._build()
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(keyword="李")), 1)
        # 签名也参与匹配
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(keyword="搬砖")), 1)
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(keyword="10.0.0.9")), 1)
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(keyword="不存在")), 0)

    def test_sort_by_ip_is_numeric(self) -> None:
        """按 IP 排序要数值比较，10.0.0.9 应该在 10.0.0.10 前面。"""
        svc = FakeService()
        svc.peers = {
            "10.0.0.10": Peer(ip="10.0.0.10", name="十", host="h10", group="G"),
            "10.0.0.9": Peer(ip="10.0.0.9", name="九", host="h9", group="G"),
            "10.0.0.2": Peer(ip="10.0.0.2", name="二", host="h2", group="G"),
        }
        tracker, _ = make_tracker(svc)
        peers = dict(tracker.grouped(sort_by="ip"))["G"]
        self.assertEqual([p.ip for p in peers], ["10.0.0.2", "10.0.0.9", "10.0.0.10"])


class TestDedupe(unittest.TestCase):
    def test_multinic_peer_collapsed(self) -> None:
        """同一台机器两个网卡 -> 只留一条，且优先保留在线的那条。"""
        peers = [
            Peer(ip="192.168.1.5", name="张三", host="pc-zhang", signature="签名"),
            Peer(ip="10.0.0.5", name="张三", host="pc-zhang"),
        ]
        out = _dedupe_by_host(peers, online_ips={"10.0.0.5"})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].ip, "10.0.0.5", "应保留在线的那条")

    def test_different_users_kept(self) -> None:
        peers = [
            Peer(ip="10.0.0.5", name="张三", host="pc-1"),
            Peer(ip="10.0.0.6", name="李四", host="pc-1"),
        ]
        out = _dedupe_by_host(peers, online_ips={"10.0.0.5", "10.0.0.6"})
        self.assertEqual(len(out), 2, "同一台机器上的不同用户是不同的人")

    def test_richer_entry_wins_when_both_offline(self) -> None:
        poor = Peer(ip="10.0.0.5", name="", host="pc-x")
        rich = Peer(ip="10.0.0.6", name="张三", host="pc-x", signature="hi")
        out = _dedupe_by_host([poor, rich], online_ips=set())
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].name, "张三")

    def test_tracker_dedupe_toggle(self) -> None:
        svc = FakeService()
        svc.peers = {
            "10.0.0.5": Peer(ip="10.0.0.5", name="张三", host="pc-1", group="G"),
            "192.168.1.5": Peer(ip="192.168.1.5", name="张三", host="pc-1", group="G"),
        }
        tracker, _ = make_tracker(svc)
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(dedupe_by_host=True)), 1)
        self.assertEqual(sum(len(p) for _, p in tracker.grouped(dedupe_by_host=False)), 2)

    def _grouped_fixture(self):
        """三个好友、两个对端声明的分组（研发部 / 销售部）。"""
        svc = FakeService()
        svc.peers = {
            "10.0.0.1": Peer(ip="10.0.0.1", name="张三", host="pc-zhang", group="研发部"),
            "10.0.0.2": Peer(ip="10.0.0.2", name="李四", host="pc-li", group="研发部"),
            "10.0.0.3": Peer(ip="10.0.0.3", name="王五", host="pc-wang", group="销售部"),
        }
        tracker, _ = make_tracker(svc)
        return tracker

    def test_local_group_override_wins(self) -> None:
        """本地视图分组优先于对端自己声明的组名（§2.17 「把好友移动到组」）。"""
        tracker = self._grouped_fixture()
        by_declared = {g: sorted(p.ip for p in ps) for g, ps in tracker.grouped()}
        self.assertEqual(by_declared.get("研发部"), ["10.0.0.1", "10.0.0.2"])

        # 覆盖成"同事"之后，10.0.0.1 归到"同事"，对端声明的组名一点没动
        groups = tracker.grouped(local_groups={"10.0.0.1": "同事"})
        by_local = {g: sorted(p.ip for p in ps) for g, ps in groups}
        self.assertEqual(by_local["同事"], ["10.0.0.1"])
        self.assertEqual(by_local["研发部"], ["10.0.0.2"])

    def test_auto_group_off_flattens_everything(self) -> None:
        """「我的好友组下成员自动分组」关掉后，所有人平铺在"我的好友"下。"""
        tracker = self._grouped_fixture()
        groups = tracker.grouped(auto_group=False)
        self.assertEqual(len(groups), 1, "关掉自动分组后只应剩一个桶")
        name, peers = groups[0]
        self.assertEqual(name, "我的好友")
        self.assertEqual(len(peers), 3)

        # 本地视图分组在关掉自动分组时仍然生效（那是显式指定，不是"自动"）
        groups = tracker.grouped(auto_group=False, local_groups={"10.0.0.1": "同事"})
        self.assertEqual(sorted(g for g, _ in groups), ["同事", "我的好友"])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestDisplayName(unittest.TestCase):
    """好友列表显示名 —— 与原版一致：用户名优先，没设就显示**登录名**。

    用户 2026-11-11 实测原版行为：对方**设了用户名（昵称）**就显示用户名，
    **没设**就显示登录名。1.8.17 之前 ``display_name`` 是
    ``note or name or ip``，昵称为空时直接退到 IP，与原版不符。
    """

    def test_uses_login_name_when_nickname_missing(self) -> None:
        peer = Peer(ip="192.168.1.9", name="", login_name="deepos-haha")
        self.assertEqual(peer.display_name, "deepos-haha")

    def test_prefers_nickname_over_login_name(self) -> None:
        peer = Peer(ip="192.168.1.9", name="张三", login_name="deepos-haha")
        self.assertEqual(peer.display_name, "张三")

    def test_note_wins_over_both(self) -> None:
        peer = Peer(ip="192.168.1.9", name="张三", login_name="deepos-haha",
                    note="隔壁老王")
        self.assertEqual(peer.display_name, "隔壁老王")

    def test_falls_back_to_ip_when_nothing(self) -> None:
        peer = Peer(ip="192.168.1.9")
        self.assertEqual(peer.display_name, "192.168.1.9")


class TestPeerNameFromEntryExtra(unittest.TestCase):
    """飞秋 BR_ENTRY 附加段第 1 段才是**用户名（昵称）**，报文头那个可能是登录名。

    1.8.17 之前 ``_upsert_peer`` 直接取 ``packet.sender_name``，把附加段里
    解析出来的昵称丢掉了 —— 别人的昵称永远进不来，好友列表只能显示登录名。
    这里直接对着 ``_parse_entry_extra`` + 赋值规则做等价断言。
    """

    def test_entry_extra_layout_is_nick_login_group_state(self) -> None:
        from linx.protocol import packet as pkt

        p = pkt.Packet(
            packet_no=1,
            sender_name="deepos-haha",      # 报文头：登录名
            sender_host="PC-9",
            command=1,
            extra="张三\x00deepos-haha\x00我的好友\x001",
        )
        segs = p.extra_segments()
        self.assertEqual(segs[0], "张三", "第 1 段是用户名（昵称）")
        self.assertEqual(segs[1], "deepos-haha", "第 2 段才是登录名")


class TestPayloadNeverBecomesNickname(unittest.TestCase):
    """★ 1.8.20：**业务载荷绝不能当昵称**（用户报的"标题栏乱码"真因）。

    用户现象：好友是中文昵称时，点开聊天窗，标题栏显示
    ``000000c6|15235767#(DESKTOP-SG7APHV)``，右侧「对方资料-用户名」也是这串；
    **过一会儿（下一轮 ``BR_ENTRY``）又自己变回正常**，所以最初被当成
    "渲染/刷新问题"查了一圈。

    真因：``_upsert_peer`` 无条件把附加段第 1 段当用户名，而这些命令的附加段
    是业务载荷：

    ====================================  ==================================
    命令                                   附加段实际内容
    ====================================  ==================================
    ``0xCC`` 群水位                        ``000000c6|15235767#``（1 段）
    ``SENDMSG`` 聊天                       **消息正文**（1 段）
    ``0x92`` 共享密码                      加扰后的密码串
    ``0x90``/``0x91`` 共享清单             JSON / 条目串
    ====================================  ==================================

    这些用例必须走**真实分派**（``_on_datagram``），只在 ``_parse_entry_extra``
    上断言的话，调用点忘了传 ``entry_extra=True`` 照样能"通过"。
    """

    #: 报头里的名字（飞秋发的是登录名），也是昵称修好之前该显示的东西
    HEADER_NAME = "deepos-haha"

    def _service(self):
        from linx.net.service import LinxService

        svc = LinxService("我", host_name="本机", port=2425)
        svc.log = lambda *_a, **_k: None            # 别往真实日志里灌
        svc._wire = lambda _p, _ip: b""             # 不出网
        svc._send_to = lambda _ip, _data: True
        return svc

    def _feed(self, svc, command: int, extra: str, *, ip: str = "192.168.1.9"):
        from linx.protocol import packet as pkt

        data = pkt.Packet(
            packet_no=7, command=command,
            sender_name=self.HEADER_NAME, sender_host="PC-9", extra=extra,
        ).to_bytes("gbk")
        svc._on_datagram(data, (ip, 2425))  # noqa: SLF001
        return svc.peers.get(ip)

    def _online_with_nickname(self, svc, nickname: str = "虚拟w10"):
        """先让这个人正常上线（带完整身份扩展段），昵称落地。"""
        from linx.protocol.constants import Command

        peer = self._feed(
            svc, int(Command.BR_ENTRY),
            f"{nickname}\x00{self.HEADER_NAME}\x00我的好友\x000",
        )
        self.assertIsNotNone(peer)
        self.assertEqual(peer.name, nickname, "前提：上线报文的昵称要先能进来")
        return peer

    def test_group_watermark_payload_never_becomes_a_nickname(self) -> None:
        """``0xCC`` 群水位载荷 ``000000c6|15235767#`` 不许污染昵称。"""
        from linx.net.service import GROUP_SEQ_NOTICE_CMD

        svc = self._service()
        floors: list[int] = []
        svc.on_group_floor = floors.append          # 水位本身还要能学到
        peer = self._online_with_nickname(svc)
        got = self._feed(svc, GROUP_SEQ_NOTICE_CMD, "000000c6|15235767#\x00")
        self.assertIs(got, peer, "同一个 IP 应该还是同一个 Peer")
        self.assertEqual(peer.name, "虚拟w10", "群水位串被当成了用户名")
        self.assertEqual(peer.display_name, "虚拟w10")
        self.assertEqual(floors, [15235767], "水位没学到，功能被改坏了")

    def test_chat_body_never_becomes_a_nickname(self) -> None:
        """聊天正文不许变成昵称（同一根因，SENDMSG 这条更常见）。"""
        from linx.protocol.constants import Command

        svc = self._service()
        peer = self._online_with_nickname(svc)
        self._feed(svc, int(Command.SENDMSG), "你好，在吗？")
        self.assertEqual(peer.name, "虚拟w10", "消息正文被当成了用户名")

    def test_share_payload_never_becomes_a_nickname(self) -> None:
        """共享密码/清单这类载荷同样不许动昵称。"""
        svc = self._service()
        peer = self._online_with_nickname(svc)
        self._feed(svc, 0x92, "p\x00a\x00s\x00s")      # 有多段但**不是**身份扩展段
        self.assertEqual(peer.name, "虚拟w10")

    def test_single_segment_entry_extra_keeps_header_name(self) -> None:
        """上线报文只带 1 段附加段时，退回报文头那个名字，不猜。

        真正的身份扩展段至少是 ``用户名\\0登录名`` 两段；只有 1 段说明对方
        把附加段当别的东西用了，此时宁可显示登录名，也不要拿正文当昵称。
        """
        from linx.protocol.constants import Command

        svc = self._service()
        peer = self._feed(svc, int(Command.BR_ENTRY), "随便一句话")
        self.assertIsNotNone(peer)
        self.assertEqual(peer.name, self.HEADER_NAME)

