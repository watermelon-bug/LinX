"""加群邀请（原版 ``0xC5`` / ``0xC9``，§2.90）的回归测试。

三层都钉：

  * **协议层** —— 真实抓包能不能解出群号/群名/群主；错密钥、群消息心跳
    不能误判成邀请；构造出来的头必须是定长（24 / 32）且群主两处都改到；
  * **分流层** —— 邀请进的是 ``on_group_invite``，同一份邀请连发 10 次
    只报一次（原版就是每 4 秒重发、连发 10 次）；
  * **引擎层** —— 接受一条邀请会就地建出群、带上群号与真名。

样本在 ``_ref/invite_capture/``：2026-10-31 从虚机原版（``haha`` /
``DESKTOP-SG7APHV`` / ``00155D011501``）发给本版的两条真实邀请。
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
from linx.protocol import group_invite as gi  # noqa: E402
from linx.protocol.group_message import decrypt_payload  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REF = os.path.join(_ROOT, "_ref", "invite_capture")

#: 样本里原版的群身份 —— 同时是解密密钥，明文写在报文 Ver 段第 3 子段。
SENDER_MAC = "00155D011501"
SENDER_IP = "172.31.58.26"

#: tell 群：群号码 3956353111 = 0xEBD12857
GID = "ebd12857"
NUMBER = "3956353111"
#: 柜员群：2147246063 = 0x7FFC5FEF
GID2 = "7ffc5fef"
NUMBER2 = "2147246063"

CK = "192.168.1.22"      # 邀请人（群主）的 IP


def _raw(name: str) -> bytes:
    with open(os.path.join(_REF, name), "rb") as fh:
        return fh.read()


def _payload(name: str) -> bytes:
    """第 5 个冒号之后的**载荷**（未解密）。"""
    return _raw(name).split(b":", 5)[5]


def _skip_without_samples(case: unittest.TestCase) -> None:
    if not os.path.isdir(_REF):
        case.skipTest(f"缺少抓包样本目录 {_REF}")


# --------------------------------------------------------------------------
# 协议层
# --------------------------------------------------------------------------

class TestInviteProtocol(unittest.TestCase):
    def setUp(self) -> None:
        _skip_without_samples(self)

    def test_parses_short_invite(self) -> None:
        """``C5``（密文头 24）—— 群主发邀请时的那一条主包。"""
        inv = gi.parse_invite(_payload("0x00C5_01.bin"), SENDER_MAC.encode(), 24)
        self.assertIsNotNone(inv)
        self.assertEqual(inv.wire_gid, GID)
        self.assertEqual(inv.number, NUMBER)
        self.assertEqual(inv.name, "tell")
        self.assertEqual(inv.owner_mac, SENDER_MAC)
        self.assertFalse(inv.is_full)

    def test_parses_full_invite(self) -> None:
        """``C9``（密文头 32）—— 同一束里的"全量"版本，主体与 C5 相同。"""
        inv = gi.parse_invite(_payload("0x00C9_01.bin"), SENDER_MAC.encode(), 32)
        self.assertIsNotNone(inv)
        self.assertEqual((inv.wire_gid, inv.number, inv.name), (GID, NUMBER, "tell"))
        self.assertTrue(inv.is_full)

    def test_detects_head_len_by_itself(self) -> None:
        """不给长度也要能解 —— 调用方拿不到封套第 6 段时的兜底。"""
        for name in ("0x00C5_01.bin", "0x00C9_01.bin", "0x00C9_02.bin"):
            with self.subTest(name=name):
                self.assertIsNotNone(
                    gi.parse_invite(_payload(name), SENDER_MAC.encode())
                )

    def test_parses_the_second_group(self) -> None:
        """换一个群（群名是 GBK 中文）同样解得对 —— 不能只对 tell 有效。"""
        inv = gi.parse_invite(_payload("0x00C9_02.bin"), SENDER_MAC.encode(), 32)
        self.assertIsNotNone(inv)
        self.assertEqual(inv.wire_gid, GID2)
        self.assertEqual(inv.number, NUMBER2)
        self.assertEqual(inv.name, "柜员")

    def test_wrong_key_is_rejected(self) -> None:
        """密钥错时 Blowfish 吐的是随机字节，**必须**判成不是邀请。"""
        self.assertIsNone(
            gi.parse_invite(_payload("0x00C5_01.bin"), b"AAAAAAAAAAAA", 24)
        )
        self.assertIsNone(gi.parse_invite(_payload("0x00C5_01.bin"), b"", 24))

    def test_heartbeats_are_not_invites(self) -> None:
        """``C6`` / ``CA`` 是**空正文群消息**，不能被当成邀请弹框。

        它们的密文头解出来也是合法的 ``QUNMSGMARK#<gid>_<seq>#``，所以
        "解得开"远远不够 —— 解析器还要求密文头里没有 ``QUNMSGMARK`` 前缀
        之外的形状对上群资料，这两条就是用来守那条边界的。
        """
        svc = LinxService("我", host_name="PC", port=2425)
        got: list = []
        svc.on_group_invite = lambda inv, ip: got.append((inv, ip))
        for name in ("0x00C6_01.bin", "0x00CA_01.bin"):
            svc._on_datagram(_raw(name), (SENDER_IP, 2425))
        self.assertEqual(got, [])

    def test_build_roundtrip(self) -> None:
        """构造 → 解析必须回到同一组字段（群名/群号/群主/seq）。"""
        for full in (False, True):
            with self.subTest(full=full):
                data = gi.build_invite(
                    SENDER_MAC.encode(), "3b9aca00", 12345, "研发组", "AABBCCDDEEFF",
                    full=full,
                )
                hl = gi.HEAD_LONG if full else gi.HEAD_SHORT
                self.assertEqual(len(data[:hl]), hl)
                inv = gi.parse_invite(data, SENDER_MAC.encode(), hl)
                self.assertIsNotNone(inv)
                self.assertEqual(inv.wire_gid, "3b9aca00")
                self.assertEqual(inv.number, str(0x3B9ACA00))
                self.assertEqual(inv.name, "研发组")
                self.assertEqual(inv.owner_mac, "AABBCCDDEEFF")

    def test_build_head_is_fixed_width(self) -> None:
        """★ 密文头必须**定长**：seq 只有 1 位时也不能变短。

        密文头是定长结构（24 / 32），而 Blowfish 填充值最多表达 8 个字节；
        变长 seq 会让明文短到补不满 —— 长度一错，对端就把这包当普通报文丢掉。
        """
        for seq in (1, 99, 12345678):
            for full in (False, True):
                with self.subTest(seq=seq, full=full):
                    data = gi.build_invite(
                        SENDER_MAC.encode(), GID, seq, "群", SENDER_MAC, full=full
                    )
                    hl = gi.HEAD_LONG if full else gi.HEAD_SHORT
                    self.assertEqual(len(data[:hl]), hl)
                    plain = decrypt_payload(SENDER_MAC.encode(), data[:hl])
                    self.assertIn(b"_%d" % seq, plain, "seq 的数值不许被截断")

    def test_long_seq_keeps_the_head_width(self) -> None:
        """9 位 seq（开机 27.7 小时后就会到）也必须还是 24 / 32。

        ★ 这里守的是"补 NUL"而不是"取模"：``%08d`` 会把 123456789 变成
        23456789，seq 一下退到群水位以下，消息就被原版静默丢弃了。

        ★ 上限说明：``C5`` 的 24 字节头装得下 10 位 seq，``C9`` 的 32 字节头
        因为有 ``QUNMSGMARK#`` 前缀只装得下 9 位 —— 所以**本版只发 C5**
        （原版主包也是它，``C9`` 只是同一束里的附加包）。
        """
        cases = [(False, 1234567890), (True, 123456789)]
        for full, seq in cases:
            with self.subTest(seq=seq, full=full):
                data = gi.build_invite(
                    SENDER_MAC.encode(), GID, seq, "群", SENDER_MAC, full=full
                )
                hl = gi.HEAD_LONG if full else gi.HEAD_SHORT
                self.assertEqual(len(data[:hl]), hl)
                plain = decrypt_payload(SENDER_MAC.encode(), data[:hl])
                self.assertIn(b"_%d" % seq, plain)

    def test_build_patches_both_owner_slots(self) -> None:
        """群主在群资料里出现**两次**，两处都得改。

        只改一处时解析回来仍是旧值（实测踩过：解析出 ``00155D011501``
        而实际传的是 ``AABBCCDDEEFF``）。
        """
        data = gi.build_invite(
            SENDER_MAC.encode(), GID, 7, "群", "AABBCCDDEEFF", template=_raw("0x00C5_01.bin")
        )
        info = data[gi.HEAD_SHORT:]
        self.assertEqual(info.count(b"(AABBCCDDEEFF)"), 2)
        self.assertNotIn(b"(00155D011501)", info)

    def test_datagram_has_the_right_envelope(self) -> None:
        """封套第 6 段 = **密文头长度**（不是整段载荷长度），命令号是 ``0x2000C5``。"""
        data = gi.build_invite_datagram(
            "邻讯", "PC", SENDER_MAC, GID, 42, "研发组", SENDER_MAC
        )
        ver, _no, _nick, _host, cmd = data.split(b":", 5)[:5]
        self.assertEqual(ver.split(b"#")[5], b"24", "第 6 段要写密文头长度")
        self.assertEqual(int(cmd), gi.CMD_INVITE)

    # ---- 成员表（§2.90 ⑦）--------------------------------------------

    def test_c9_carries_type_byte_and_member_table(self) -> None:
        """``C9`` 的 ``info[0]`` 是 ``0x80``，成员表从 ``+573`` 起、12 字节一项。"""
        data = gi.build_invite_datagram(
            "邻讯", "PC", SENDER_MAC, GID, 42, "研发组", SENDER_MAC,
            full=True, members=["7070FC074F17", "D6AB614BCD04"],
        )
        self.assertEqual(data.split(b":", 5)[0].split(b"#")[5], b"32")
        self.assertEqual(int(data.split(b":", 5)[4]), gi.CMD_INVITE_FULL)
        info = data[-gi.INFO_LEN:]
        self.assertEqual(info[0], 0x80, "C9 的类型字节是 0x80（C5 是 0x00）")
        self.assertEqual(
            info[gi.MEMBER_OFF:gi.MEMBER_OFF + 12], b"7070FC074F17")
        self.assertEqual(
            info[gi.MEMBER_OFF + 12:gi.MEMBER_OFF + 24], b"D6AB614BCD04")

    def test_c5_never_writes_a_member_table(self) -> None:
        """``C5`` 那块是**未初始化堆**，我们不能往里塞东西，也不能留脏。"""
        data = gi.build_invite_datagram(
            "邻讯", "PC", SENDER_MAC, GID, 42, "研发组", SENDER_MAC,
            members=["7070FC074F17"],
        )
        info = data[-gi.INFO_LEN:]
        self.assertEqual(info[0], 0x00)
        self.assertEqual(info[gi.MEMBER_OFF:], b"\x00" * (gi.INFO_LEN - gi.MEMBER_OFF))

    def test_member_table_is_capped_at_three_slots(self) -> None:
        """617 字节里 ``+573`` 之后只剩 44 字节 ⇒ 最多 3 个 12 字节槽位。"""
        self.assertEqual(gi.MEMBER_MAX, 3)
        data = gi.build_invite_datagram(
            "邻讯", "PC", SENDER_MAC, GID, 42, "研发组", SENDER_MAC,
            full=True, members=["111111111111", "222222222222", "333333333333",
                                "444444444444"],
        )
        self.assertEqual(
            gi.read_members(data[-gi.INFO_LEN:]),
            ("111111111111", "222222222222", "333333333333"),
        )

    def test_read_members_ignores_heap_garbage(self) -> None:
        """真实 ``C5`` 样本在 ``+573`` 是堆垃圾（``a9 19 00 f6 …``），不许当成员。"""
        raw = _raw("0x00C5_01.bin")
        info = raw.split(b":", 5)[5][gi.HEAD_SHORT:]
        self.assertNotEqual(info[gi.MEMBER_OFF:gi.MEMBER_OFF + 12], b"\x00" * 12)
        self.assertEqual(gi.read_members(info), ())

    def test_template_path_clears_the_member_area(self) -> None:
        """拿真实 ``C5`` 当模板时，堆垃圾必须先清掉，否则会被当成成员 MAC。"""
        raw = _raw("0x00C5_01.bin")
        data = gi.build_invite_datagram(
            "邻讯", "PC", SENDER_MAC, GID, 42, "研发组", SENDER_MAC,
            template=raw,
        )
        info = data[-gi.INFO_LEN:]
        self.assertEqual(info[gi.MEMBER_OFF:], b"\x00" * (gi.INFO_LEN - gi.MEMBER_OFF))



# --------------------------------------------------------------------------
# 分流层
# --------------------------------------------------------------------------

class TestInviteRouting(unittest.TestCase):
    def setUp(self) -> None:
        _skip_without_samples(self)
        self.svc = LinxService("我", host_name="PC", port=2425)
        self.got: list[tuple] = []
        self.svc.on_group_invite = lambda inv, ip: self.got.append((inv, ip))

    def test_short_invite_reaches_the_callback(self) -> None:
        self.svc._on_datagram(_raw("0x00C5_01.bin"), (SENDER_IP, 2425))
        self.assertEqual(len(self.got), 1)
        inv, ip = self.got[0]
        self.assertEqual(inv.name, "tell")
        self.assertEqual(ip, SENDER_IP)

    def test_ten_retries_report_once(self) -> None:
        """★ 原版每 4 秒重发一次、连发 10 次 —— 不去重就是弹十个框。"""
        for _ in range(10):
            self.svc._on_datagram(_raw("0x00C5_01.bin"), (SENDER_IP, 2425))
        self.assertEqual(len(self.got), 1)

    def test_a_different_invite_still_gets_through(self) -> None:
        """去重的键是 (群标识, seq)，换个群/换个 seq 必须还能弹。"""
        self.svc._on_datagram(_raw("0x00C5_01.bin"), (SENDER_IP, 2425))
        data = gi.build_invite_datagram(
            "haha", "DESKTOP-SG7APHV", SENDER_MAC, GID2, 999, "柜员", SENDER_MAC
        )
        self.svc._on_datagram(data, (SENDER_IP, 2425))
        self.assertEqual(len(self.got), 2)
        self.assertEqual(self.got[1][0].name, "柜员")

    def test_own_echo_is_ignored(self) -> None:
        """Ver 段 MAC 等于本机群身份 ⇒ 是自己的回声，不能自己邀请自己。"""
        data = gi.build_invite_datagram(
            "我", "PC", self.svc.group_identity, GID, 1, "群", self.svc.group_identity
        )
        self.svc._on_datagram(data, ("127.0.0.1", 2425))
        self.assertEqual(self.got, [])


# --------------------------------------------------------------------------
# 引擎层
# --------------------------------------------------------------------------

class TestInviteEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(user_name="我", port=2425)
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)
        self.changes: list[dict] = []
        self.engine = LinxEngine(
            self.settings,
            history=self.history,
            host_name="测试机",
            callbacks=EngineCallbacks(
                groups_changed=self.changes.append, log=lambda t: None
            ),
        )

    def _invite(self, name: str = "研发组", gid: str = "3b9aca00", no: str = "1000000000"):
        return gi.GroupInvite(
            wire_gid=gid, number=no, name=name,
            owner_mac="AABBCCDDEEFF", seq=1,
        )

    def test_accept_creates_a_group_with_the_real_name_and_number(self) -> None:
        """接受邀请 = 用报文里那套群资料**就地建群**（这是本版唯一的真名来源）。"""
        inv = self._invite()
        group = self.engine.accept_group_invite(inv, CK)

        self.assertEqual(group["name"], "研发组")
        self.assertEqual(group["no"], "1000000000")
        self.assertEqual(group["wire_gid"], "3b9aca00")
        self.assertEqual(group["owner"], "(AABBCCDDEEFF)")
        self.assertIn(CK, group["members"])
        self.assertIn(group, self.settings.chat_groups, "必须写回 settings")
        self.assertTrue(self.changes, "必须通知界面刷新群列表")

    def test_accepting_the_same_group_twice_does_not_duplicate(self) -> None:
        first = self.engine.accept_group_invite(self._invite(), CK)
        second = self.engine.accept_group_invite(self._invite(), "192.168.1.33")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.settings.chat_groups), 1)
        self.assertEqual(len(second["members"]), 2)

    def test_accept_does_not_overwrite_a_renamed_group(self) -> None:
        """用户手动改过群名 ⇒ 再来一条邀请不许把名字改回去。"""
        group = self.engine.accept_group_invite(self._invite(), CK)
        group["name"] = "我自己起的名字"
        again = self.engine.accept_group_invite(self._invite(), CK)
        self.assertEqual(again["name"], "我自己起的名字")

    def test_placeholder_name_is_replaced_by_the_real_one(self) -> None:
        """先收到群消息建的占位群「原版群 xxx」，来邀请后要换成真名。"""
        placeholder = groups_mod.attach_wire(self.engine.groups(), "3b9aca00", CK)
        self.assertTrue(placeholder["name"].startswith("原版群 "))
        group = self.engine.accept_group_invite(self._invite(), CK)
        self.assertEqual(group["name"], "研发组")

    def test_invite_to_group_sends_c5_then_c9_then_c6_per_peer(self) -> None:
        """「发送加群邀请」对每个人发**三条**：C5 建群、C9 群资料、C6 身份上报。

        2026-11-06 双原版实测：只发 C9 原版完全不理会；C5+C9 能建群但
        `成员列表(1/1)`；**补上 C6（198）才变成 2/2**（§2.90 ⑪）。
        """
        group = groups_mod.create(self.engine.groups(), "研发组", [])
        sent: list[tuple] = []
        self.engine.service.send_group_invite = (
            lambda ip, gid, seq, name, owner_mac="", **kw:
            sent.append((ip, gid, name, kw.get("full", False),
                         tuple(kw.get("members") or ()))) or True
        )
        presence: list[tuple] = []
        self.engine.service.send_group_presence = (
            lambda gid, seq, ip="", **kw: presence.append((ip, gid, seq)) or True
        )
        done, failed = self.engine.invite_to_group(group["id"], [CK, "192.168.1.33"])
        self.assertEqual((done, failed), (2, []))
        self.assertEqual(len(sent), 4, "两个人 × 两条邀请报文")
        self.assertEqual(sent[0][:3], (CK, group["wire_gid"], "研发组"))
        self.assertFalse(sent[0][3], "第一条必须是 C5（建群）")
        self.assertEqual(sent[0][4], ())
        self.assertTrue(sent[1][3], "第二条必须是 C9（群资料）")
        self.assertTrue(sent[1][4], "C9 必须带成员 MAC")
        self.assertEqual(len(presence), 2, "每个人还要补一条 C6 身份上报")
        self.assertEqual(presence[0][0], CK)
        self.assertEqual(presence[0][1], group["wire_gid"])
        # seq 不能和 C9 一样：服务层对邀请/上报共用 (gid, seq) 去重表
        self.assertNotEqual(len({p[2] for p in presence}), 0)

    def test_presence_round_trip(self) -> None:
        blob = gi.build_presence_datagram(
            "PC", "DESKTOP-CJHATP8", "7070FC074F17", "3b9aca99", 7000200
        )
        segs = blob.split(b"#", 7)
        head = segs[7].split(b":", 5)
        self.assertEqual(segs[5], b"32", "封套第 6 段必须是密文头长度 32")
        self.assertEqual(head[4], b"198", "命令号必须是 0xC6(198)")
        self.assertEqual(len(head[5]), 33, "32 字节密文 + 一个未加密的 '0'")
        self.assertEqual(head[5][-1:], b"0")
        self.assertEqual(
            gi.parse_presence(head[5], b"7070FC074F17"), ("3b9aca99", 7000200)
        )
        self.assertIsNone(
            gi.parse_presence(head[5], b"00155D011501"),
            "密钥错时绝不能误判成身份上报",
        )

    def test_presence_parses_the_real_orig_sample(self) -> None:
        """2026-11-06 从虚机原版抓到的真实 C6（112B）必须解得开。"""
        real = (
            b"1_lbt6_0#524416#00155D011501#0#0#32#4000#"
            b"9:1793989051:haha:DESKTOP-SG7APHV:198:"
            b"\xd2\xf8\x0a\xf2\x8d\x76\xa0\x62\xdb\x23\x0a\x3d\x1c\x32\x69\x47"
            b"\x7c\x74\xe7\xd1\x52\xa7\xd4\x73\x06\x27\x7e\xb1\xab\xed\x47\xf7"
            b"0"
        )
        payload = real.split(b"#", 7)[7].split(b":", 5)[5]
        self.assertEqual(
            gi.parse_presence(payload, b"00155D011501"),
            ("3b9acaa0", 6789496),
        )

    def test_presence_seq_does_not_overflow_the_fixed_head(self) -> None:
        """seq 超过 9 位时按 10^9 取模，不能抛 ValueError（头部定长 32）。"""
        blob = gi.build_presence_datagram(
            "PC", "HOST", "7070FC074F17", "3b9aca99", 17939888834
        )
        payload = blob.split(b"#", 7)[7].split(b":", 5)[5]
        self.assertEqual(len(payload), 33)
        gid, seq = gi.parse_presence(payload, b"7070FC074F17")
        self.assertEqual(gid, "3b9aca99")
        self.assertEqual(seq, 17939888834 % 1000000000)

    def test_invite_reports_the_peers_it_could_not_reach(self) -> None:
        group = groups_mod.create(self.engine.groups(), "研发组", [])
        self.engine.service.send_group_invite = lambda *a, **kw: False
        done, failed = self.engine.invite_to_group(group["id"], [CK])
        self.assertEqual(done, 0)
        self.assertEqual(failed, [CK])


class TestGroupPresence(unittest.TestCase):
    """``0xC6`` 群成员身份上报：分流、回声、去重、错误密钥（§2.90 ⑪）。"""

    MAC = "00155D011501"
    GID = "3b9aca99"

    def setUp(self) -> None:
        self.svc = LinxService("我", host_name="PC", port=2425)
        self.got: list[tuple] = []
        self.svc.on_group_presence = (
            lambda gid, seq, ip, mac: self.got.append((gid, seq, ip, mac))
        )

    def _c6(self, mac: str = MAC, seq: int = 6789496) -> bytes:
        return gi.build_presence_datagram(
            "haha", "DESKTOP-SG7APHV", mac, self.GID, seq
        )

    def test_c6_reaches_the_presence_callback(self) -> None:
        self.svc._on_datagram(self._c6(), ("172.28.120.177", 2425))
        self.assertEqual(len(self.got), 1)
        self.assertEqual(
            self.got[0], (self.GID, 6789496, "172.28.120.177", self.MAC)
        )

    def test_c6_is_not_treated_as_an_invite(self) -> None:
        invites: list = []
        self.svc.on_group_invite = lambda inv, ip: invites.append(inv)
        self.svc._on_datagram(self._c6(), ("172.28.120.177", 2425))
        self.assertEqual(invites, [])

    def test_own_echo_is_ignored(self) -> None:
        """发的时候用真 MAC，自己的组播回环绕回来必须挡掉。"""
        from linx.net.transport import primary_mac
        self.svc._on_datagram(
            self._c6(mac=primary_mac()), ("127.0.0.1", 2425)
        )
        self.assertEqual(self.got, [])

    def test_retries_report_once(self) -> None:
        for _ in range(5):
            self.svc._on_datagram(self._c6(), ("172.28.120.177", 2425))
        self.assertEqual(len(self.got), 1, "原版会连发多轮，(gid,seq) 必须去重")

    def test_corrupt_cipher_is_ignored(self) -> None:
        data = bytearray(self._c6())
        data[-2] ^= 0xFF       # 破坏密文（末尾那个 '0' 要留着）
        self.svc._on_datagram(bytes(data), ("172.28.120.177", 2425))
        self.assertEqual(self.got, [])

    def test_presence_updates_a_known_group_only(self) -> None:
        """引擎层：已知群记成员；陌生群绝不自动建群。"""
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        history = History(os.path.join(tmp.name, "linx.db"))
        self.addCleanup(history.close)
        changes: list[dict] = []
        engine = LinxEngine(
            Settings(user_name="我", port=2425),
            history=history,
            host_name="测试机",
            callbacks=EngineCallbacks(
                groups_changed=changes.append, log=lambda t: None
            ),
        )
        known = groups_mod.create(engine.groups(), "验证群", [])
        known["wire_gid"] = self.GID
        before = len(engine.groups())
        engine._on_group_presence("deadbeef", 1, "10.0.0.9", self.MAC)
        self.assertEqual(len(engine.groups()), before)
        self.assertEqual(changes, [])

        engine._on_group_presence(
            self.GID, 6789496, "172.28.120.177", self.MAC
        )
        self.assertIn("172.28.120.177", known["members"])
        self.assertEqual(len(changes), 1)


class TestInviteCommandPair1821(unittest.TestCase):
    """★ 1.8.21：**``0xC9`` 那条邀请会被当成空群消息吞掉**，必须一起修。

    用户实测（2026-11-11）：原版把复刻版重新邀请进一个已有的群时，复刻版
    "根本没弹框"；而原版新建一个群再邀请就正常。差别就在原版用的命令号：

    ======================  ========  =====================================
    样本                     命令      ``parse_datagram`` 的结果
    ======================  ========  =====================================
    ``0x00C5_01.bin``(724B)  0x2000C5  解不开 ⇒ 落到"试邀请"分支 ✅
    ``0x00C9_01.bin``(732B)  0x2000C9  **解得开**，变成 kind='empty'
    ======================  ========  =====================================

    ``0xC9`` 的明文头恰好也是 ``QUNMSGMARK#<gid>#``，于是被当成一条空心跳，
    走进"不是文本就丢"那一支 —— 邀请静默消失。判据必须是**命令号**，
    不能依赖"解不开"这个副作用。
    """

    def _svc(self):
        svc = LinxService("我", host_name="PC", port=2425)
        got: list = []
        svc.on_group_invite = lambda inv, ip: got.append((inv, ip))
        svc.log = lambda *_a, **_k: None
        svc._wire = lambda _p, _ip: b""          # 不出网
        svc._send_to = lambda _ip, _d: True
        return svc, got

    def test_c9_invite_reaches_the_callback(self) -> None:
        """``0xC9``（群资料完整版）也必须弹框 —— 这是用户报的那条。"""
        _skip_without_samples(self)
        svc, got = self._svc()
        svc._on_datagram(_raw("0x00C9_01.bin"), (SENDER_IP, 2425))
        self.assertEqual(len(got), 1, "0xC9 邀请被当成空群消息吞掉了")
        self.assertEqual(got[0][0].name, "tell")
        self.assertEqual(got[0][0].number, NUMBER)

    def test_c5_and_c9_of_one_invite_ask_only_once(self) -> None:
        """同一次邀请的 ``C5`` 和 ``C9`` **seq 不同**，不能弹两个框。

        实测 57727121（C5）vs 57727163（C9）—— 所以去重键必须只看群标识。
        """
        _skip_without_samples(self)
        svc, got = self._svc()
        svc._on_datagram(_raw("0x00C5_01.bin"), (SENDER_IP, 2425))
        svc._on_datagram(_raw("0x00C9_01.bin"), (SENDER_IP, 2425))
        self.assertEqual(len(got), 1, "C5 与 C9 各弹了一次")

    def test_retry_of_the_same_group_is_deduped(self) -> None:
        """原版每 4 秒重发一轮（连发 10 次），一分钟内只该问一次。"""
        _skip_without_samples(self)
        svc, got = self._svc()
        for _ in range(5):
            svc._on_datagram(_raw("0x00C9_01.bin"), (SENDER_IP, 2425))
        self.assertEqual(len(got), 1)

    def test_another_group_still_asks(self) -> None:
        """去重只看"同一个群"，别的群照常弹（别把功能去重成哑巴）。"""
        _skip_without_samples(self)
        svc, got = self._svc()
        svc._on_datagram(_raw("0x00C5_01.bin"), (SENDER_IP, 2425))
        svc._on_datagram(_raw("0x00C9_01.bin"), (SENDER_IP, 2425))
        # 另一条真实样本（live_020 是"验证群" 3b9aca01，但它是本机自己发的，
        # 会被 MAC 回声过滤挡掉）⇒ 这里改用构造包，避免依赖 capture 细节。
        other = gi.build_invite(
            SENDER_MAC.encode(), "3b9aca01", 12345, "另一个群", SENDER_MAC, full=True
        )
        hl = gi.HEAD_LONG
        raw = (
            b"1_lbt6_0#128#" + SENDER_MAC.encode() + b"#0#0#" + str(hl).encode()
            + b"#4000#9:1:haha:DESKTOP-SG7APHV:2097353:" + other
        )
        svc._on_datagram(raw, (SENDER_IP, 2425))
        self.assertEqual(len(got), 2, "换了群就该再问一次")


if __name__ == "__main__":
    unittest.main()


class TestInviteIdentity1822(unittest.TestCase):
    """★ 1.8.22：**邀请用的 MAC 必须是对端好友列表里那个真网卡 MAC**。

    用户实测（2026-11-11 深夜）：复刻版新建 tt112，邀请原版进群 —— 原版没反应。
    同一条判据已经修好过 ``0xC8`` 退群（1.8.20）和 ``0xC6`` 成员上报（§2.90 ⑦）：
    群身份串首字节被置了本地管理位（``70 70 FC …`` → ``72 70 FC …``），原版
    好友列表里**根本不存在这个 MAC** ⇒ 认不出"是谁在邀请我" ⇒ 静默丢弃。

    邀请这条路一直漏着，因为"新建群"能成（群真的建出来了），只有"重新邀请
    一个退过群的人"才暴露。
    """

    def _svc(self):
        svc = LinxService("我", host_name="PC", port=2425)
        svc.log = lambda *_a, **_k: None
        svc._wire = lambda _p, _ip: b""
        return svc

    def test_invite_sender_and_owner_are_the_real_nic_mac(self) -> None:
        from linx.net.transport import group_identity_mac, primary_mac

        real = primary_mac()
        if not real:
            self.skipTest("这台机器没有可用网卡 MAC")
        svc = self._svc()
        sent: list[bytes] = []
        svc._send_to = lambda _ip, data: sent.append(data) or True
        self.assertTrue(svc.send_group_invite("192.168.1.9", "3b9aca00", 12345, "研发组"))
        self.assertEqual(len(sent), 1)

        parts = sent[0].split(b":", 5)
        wire_mac = parts[0].split(b"#")[2].decode()
        self.assertEqual(wire_mac, real, "Ver 段里的发送方 MAC 不是真网卡 MAC")

        info = parts[5][gi.HEAD_SHORT:]
        self.assertIn(b"(" + real.encode() + b")", info,
                      "群资料里的群主 MAC 也得是真网卡 MAC")
        # 群身份串只在"加密密钥"这一层用；一旦它出现在 Ver 段，原版就查无此人。
        # 有些机器（比如 GitHub 的 Ubuntu runner）身份串就等于主网卡 MAC，
        # 这时两者本来就分不开，跳过这条才可移植。
        identity = group_identity_mac()
        if identity != real:
            self.assertNotEqual(wire_mac, identity)

    def test_c9_uses_its_own_seq(self) -> None:
        """``C5`` 与 ``C9`` 必须是**两条不同 seq**（原版自己实测 57727121 / 57727163）。

        原版对群报文按 ``(发送方, gid, seq)`` 去重，沿用同一个 seq 时第二条
        ``C9`` 会被当成"C5 的重发"丢掉，对方只拿到一个没有成员表的群。
        """
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        settings = Settings(user_name="我", port=2425)
        history = History(os.path.join(tmp.name, "linx.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(
            settings, history=history, host_name="测试机",
            callbacks=EngineCallbacks(groups_changed=lambda _g: None,
                                      log=lambda _t: None),
        )
        group = groups_mod.create(engine.groups(), "研发组", [])
        seen: list[tuple] = []
        engine.service.send_group_invite = (
            lambda ip, gid, seq, name, owner_mac="", **kw:
            seen.append((seq, kw.get("full", False))) or True
        )
        engine.service.send_group_presence = lambda *_a, **_k: True

        done, failed = engine.invite_to_group(group["id"], [CK])
        self.assertEqual((done, failed), (1, []))
        self.assertEqual([full for _seq, full in seen], [False, True], "顺序必须是 C5 → C9")
        self.assertNotEqual(seen[0][0], seen[1][0], "C5 与 C9 用了同一个 seq")

    def test_suppressed_invite_is_written_to_the_log(self) -> None:
        """被去重挡掉的邀请必须留一行日志。

        用户报"没反应"时，日志要能分清三种情况：连"收到加群邀请"都没有 =
        报文没到；有"收到"但没有框 = 弹框没到前台；有"被去重挡掉" = 上一轮
        还没过期。以前这三种在日志里长得一模一样。
        """
        _skip_without_samples(self)
        svc = self._svc()
        logs: list[str] = []
        svc.log = logs.append
        svc.on_group_invite = lambda _inv, _ip: None
        raw = _raw("0x00C9_01.bin")
        svc._on_datagram(raw, (SENDER_IP, 2425))
        svc._on_datagram(raw, (SENDER_IP, 2425))
        text = "\n".join(logs)
        self.assertIn("收到加群邀请", text)
        self.assertIn("被去重挡掉", text, "第二次被挡掉了却没留日志")


class TestInviteBoxComesToFront1822(unittest.TestCase):
    """邀请框必须**顶到最前**，否则用户根本看不见它。

    用户实测："原版邀请复刻版，复刻版当场没反应，过了一会又弹出来了，重复
    这个动作又不出了。" 框其实一直在，只是被 Windows 排到原版窗口后面了
    （只有前台进程能抢焦点），而它挂着 `exec()` 期间重发全被去重挡掉。

    这条测试不看源码里有没有那行字符串 —— 直接建一个 QMessageBox 走一遍
    `show_on_top()`，再问窗口标志位。
    """

    def test_box_gets_the_stay_on_top_flag(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QMessageBox

        from linx.ui.main_window import show_on_top

        app = QApplication.instance() or QApplication([])
        box = QMessageBox()
        self.addCleanup(box.deleteLater)
        box.setText("haha 邀请你加入群「tt111」。")

        self.assertFalse(bool(box.windowFlags() & Qt.WindowStaysOnTopHint))
        show_on_top(box, None)
        app.processEvents()

        self.assertTrue(
            bool(box.windowFlags() & Qt.WindowStaysOnTopHint),
            "邀请框没置顶 —— 用户在操作原版时它就藏在原版窗口后面",
        )
        self.assertTrue(box.isVisible(), "邀请框没有真正显示出来")
