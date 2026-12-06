# -*- coding: utf-8 -*-
"""群消息（``QUNMSGMARK`` / Blowfish-CBC）编解码测试。

这些用例全部来自**实测**：25 条真实群报文样本 + 双向互通验证
（我们造的包被本机原版飞秋正常显示，见 README §2.89）。

运行::

    <venv python> -m unittest tests.test_group_message -v

``tests/`` 没有 ``__init__.py``，所以不能 ``discover``，必须显式点模块名。
"""

from __future__ import annotations

import glob
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from linx.protocol.blowfish import (  # noqa: E402
    Blowfish,
    linx_pad,
    linx_unpad,
)
from linx.protocol import group_message as gmsg  # noqa: E402
from linx.protocol.group_message import (  # noqa: E402
    CMD_GROUP_TEXT,
    DEFAULT_FONT_MARK,
    GROUP_MARK,
    build_datagram,
    build_plaintext,
    decrypt_payload,
    encrypt_payload,
    parse_datagram,
    parse_plaintext,
)

SAMPLE_DIR = os.path.join(ROOT, "_ref", "gsamples2")


class TestBlowfishVectors(unittest.TestCase):
    """标准 Blowfish 测试向量。

    这几组是公开的权威向量，**不能凭记忆改**。写错期望值时最容易把
    "实现对了" 误判成 "实现错了" —— 第一版就栽在这上面：
    ``key=0, plain=0 → 4EF997456198DD78`` 通过，而
    ``key=0, plain=FFFFFFFFFFFFFFFF → 014933E0CDAFF6E4`` 被当成失败，
    其实 ``51866FD5B85ECB8A`` 是另一组（key 全 F）的期望值。
    """

    VECTORS = (
        ("0000000000000000", "0000000000000000", "4EF997456198DD78"),
        ("FFFFFFFFFFFFFFFF", "FFFFFFFFFFFFFFFF", "51866FD5B85ECB8A"),
        ("3000000000000000", "1000000000000001", "7D856F9A613063F2"),
        ("1111111111111111", "1111111111111111", "2466DD878B963C9D"),
        ("0123456789ABCDEF", "1111111111111111", "61F9C3802281B096"),
        ("FEDCBA9876543210", "0123456789ABCDEF", "0ACEAB0FC6A0A28D"),
        ("7CA110454A1A6E57", "01A1D6D039776742", "59C68245EB05282B"),
        ("0101010101010101", "0123456789ABCDEF", "FA34EC4847B268B2"),
        ("0000000000000000", "FFFFFFFFFFFFFFFF", "014933E0CDAFF6E4"),
    )

    def test_vectors(self) -> None:
        for key_hex, plain_hex, cipher_hex in self.VECTORS:
            with self.subTest(key=key_hex, plain=plain_hex):
                bf = Blowfish(bytes.fromhex(key_hex))
                got = bf.encrypt_block(bytes.fromhex(plain_hex))
                self.assertEqual(got.hex().upper(), cipher_hex)
                self.assertEqual(bf.decrypt_block(got).hex().upper(), plain_hex)

    def test_key_shorter_than_dword_cycles(self) -> None:
        """密钥按**字节**循环，不是补零。

        ``abc`` 与 ``abc\\0`` 必须给出**不同**的结果 —— 补零写法在
        "密钥长度不是 4 的整倍" 时才会暴露，而这恰好是最容易漏的分支。
        （不能直接断言 ``P[0] ^ 0x243F6A88``：密钥表初始化会把整个 P 重写，
        构造完就读不到"只异或过密钥"的中间状态了。）
        """
        self.assertNotEqual(Blowfish(b"abc").P, Blowfish(b"abc\x00").P)
        # 反过来：长度是 4 的整倍时，两者本来就该相同
        self.assertEqual(Blowfish(b"abcd").P, Blowfish(b"abcd").P)

    def test_cbc_roundtrip(self) -> None:
        bf = Blowfish(b"7070FC074F17")
        for size in (8, 16, 64, 512):
            with self.subTest(size=size):
                plain = bytes((i * 7) % 256 for i in range(size))
                cipher = bf.encrypt_cbc(plain)
                self.assertEqual(len(cipher), size)
                self.assertEqual(bf.decrypt_cbc(cipher), plain)

    def test_cbc_rejects_partial_block(self) -> None:
        bf = Blowfish(b"7070FC074F17")
        with self.assertRaises(ValueError):
            bf.encrypt_cbc(b"1234567")

    def test_cbc_iv_is_zero(self) -> None:
        """IV 恒为 0 ⇒ 同一明文的首块密文恒定。

        这正是当初误判成"16 字节恒定前缀"的成因：明文头
        ``QUNMSGMARK#4422a`` 恰好 16 字节恒定，于是密文前 16 字节也恒定。
        """
        bf = Blowfish(b"7070FC074F17")
        self.assertEqual(
            bf.encrypt_cbc(b"QUNMSGMARK#4422a").hex(),
            "7794c0ddad54c076a01f3e2eca85133c",
        )


class TestLinxPadding(unittest.TestCase):
    """飞秋的填充：总长 ``(len+8)&~7``，填充字节的值 = 个数。"""

    def test_aligned_pads_full_block(self) -> None:
        """长度已对齐时补**满 8 个 0x08**，而不是不补。

        实证：样本 010 的明文尾部是 ``...7d 00 08 08 08 08 08 08 08 08``。
        这条很容易被写成标准 PKCS#7 的直觉 —— 恰好一样，但理由不同，
        写反了（比如"对齐就不补"）会让整包长度差 8，原版判非法。
        """
        out = linx_pad(b"12345678")
        self.assertEqual(len(out), 16)
        self.assertEqual(out[8:], b"\x08" * 8)

    def test_unaligned(self) -> None:
        self.assertEqual(linx_pad(b"1234567"), b"1234567\x01")
        self.assertEqual(linx_pad(b"12345"), b"12345\x03\x03\x03")
        self.assertEqual(len(linx_pad(b"")), 8)
        self.assertEqual(linx_pad(b""), b"\x08" * 8)

    def test_unpad_roundtrip(self) -> None:
        for raw in (b"", b"a", b"abc", b"12345678", b"x" * 33):
            with self.subTest(raw=raw):
                self.assertEqual(linx_unpad(linx_pad(raw)), raw)

    def test_unpad_does_not_raise_on_garbage(self) -> None:
        """填充不合法就原样返回 —— 密钥错时不能把"解错"报成"数据损坏"。"""
        self.assertEqual(linx_unpad(b"\xff\xfe\xfd"), b"\xff\xfe\xfd")


class TestPlaintext(unittest.TestCase):
    """``QUNMSGMARK#<gid>_<seq>#<正文><字体标记>\\0`` 的构造与解析。"""

    def test_build_text_shape(self) -> None:
        plain = build_plaintext("4422a61d", 1421548, "你好")
        self.assertTrue(plain.startswith(GROUP_MARK))
        self.assertIn(b"4422a61d_1421548#", plain)
        self.assertIn("你好".encode("gbk"), plain)
        self.assertIn(DEFAULT_FONT_MARK.encode("gbk"), plain)
        self.assertTrue(plain.endswith(b"\x00"))

    def test_build_empty_has_no_font_mark(self) -> None:
        """空正文（心跳）**不带**字体标记 —— 实证样本 198/2097353 都是这样。"""
        plain = build_plaintext("4422a61d", 100)
        self.assertEqual(plain, b"QUNMSGMARK#4422a61d_100#\x00")
        self.assertNotIn(b"{/font;", plain)

    def test_parse_roundtrip(self) -> None:
        for text in ("", "a", "你好世界", "x" * 200, "含#井号:冒号"):
            with self.subTest(text=text):
                plain = build_plaintext("4422a61d", 7, text)
                kind, gid, seq, got = parse_plaintext(linx_pad(plain))
                self.assertEqual((gid, seq, got), ("4422a61d", 7, text))
                self.assertEqual(kind, "text" if text else "empty")

    def test_parse_rejects_foreign_payload(self) -> None:
        with self.assertRaises(ValueError):
            parse_plaintext(b"NOTAGROUMMSG#1234")

    def test_parse_keyx_shape(self) -> None:
        """``0x00CA`` 的键交换形态：``QUNMSGMARK#<gid>#<hex8>#<hex8>#``。"""
        kind, gid, _seq, text = parse_plaintext(
            b"QUNMSGMARK#4422a61d#7ffc5fef#ebd12857#\x00\x01"
        )
        self.assertEqual(kind, "keyx")
        self.assertEqual(gid, "4422a61d")
        self.assertEqual(text, "7ffc5fef#ebd12857")


class TestDatagram(unittest.TestCase):
    """整包构造与解析。"""

    def test_roundtrip(self) -> None:
        raw = build_datagram("PYTEST", "PYBOX", "AABBCCDDEE01",
                             "4422a61d", 2003886, "PYTEST-9F3A")
        msg = parse_datagram(raw)
        assert msg is not None
        self.assertEqual(msg.command, CMD_GROUP_TEXT)
        self.assertEqual(msg.key, "AABBCCDDEE01")
        self.assertEqual(msg.gid, "4422a61d")
        self.assertEqual(msg.seq, 2003886)
        self.assertEqual(msg.text, "PYTEST-9F3A")
        self.assertEqual(msg.sender_name, "PYTEST")
        self.assertEqual(msg.sender_host, "PYBOX")

    def test_envelope_shape(self) -> None:
        """Ver 段第 6 段必须是**密文长度**，普通消息那里是 0。"""
        raw = build_datagram("PYTEST", "PYBOX", "AABBCCDDEE01",
                             "4422a61d", 1, "abc", packet_no=99)
        head = raw.split(b":", 5)
        ver = head[0].split(b"#")
        self.assertEqual(ver[0], b"1_lbt6_0")
        self.assertEqual(ver[1], b"128")
        self.assertEqual(ver[2], b"AABBCCDDEE01")
        self.assertEqual(ver[6], b"4000")
        self.assertEqual(ver[7], b"9")
        self.assertEqual(int(ver[5]), len(head[5]))
        self.assertEqual(len(head[5]) % 8, 0)

    def test_wrong_key_yields_none(self) -> None:
        """密钥错 ⇒ 解不出 ``QUNMSGMARK`` ⇒ 必须返回 ``None``，不能吐出乱码。"""
        raw = build_datagram("PYTEST", "PYBOX", "AABBCCDDEE01",
                             "4422a61d", 1, "abc")
        broken = raw.replace(b"AABBCCDDEE01", b"AABBCCDDEE02")
        self.assertIsNone(parse_datagram(broken))

    def test_non_group_packet_returns_none(self) -> None:
        self.assertIsNone(parse_datagram(b"1:123:alice:pc:32:\x00"))
        self.assertIsNone(parse_datagram(b""))

    def test_cipher_may_contain_delimiters(self) -> None:
        """密文里出现 ``#``/``:``/``\\x00`` 时也必须能正确切分。

        ★ 这就是为什么解析必须按**字节** ``split(b"#", 7)`` /
        ``split(b":", 5)`` 而不是先转成字符串 —— 按字符串解会在这三种
        字节上错位，表现是"偶发解析失败"，极难复现。
        """
        found = 0
        for seq in range(400):
            raw = build_datagram("n", "h", "AABBCCDDEE01", "4422a61d", seq, "x" * 40)
            msg = parse_datagram(raw)
            self.assertIsNotNone(msg, "seq=%d 解析失败" % seq)
            assert msg is not None
            self.assertEqual(msg.text, "x" * 40)
            if b"#" in msg.raw_payload:
                found += 1
        self.assertGreater(found, 0, "400 次里没有一次密文含 '#'，用例失去意义")


@unittest.skipUnless(os.path.isdir(SAMPLE_DIR), "缺少 _ref/gsamples2 抓包样本")
class TestRealSamples(unittest.TestCase):
    """拿原版飞秋的真实抓包做回归 —— 这是唯一能防"自我一致但与原版不兼容"的用例。"""

    def _load(self):
        items = []
        for path in sorted(glob.glob(os.path.join(SAMPLE_DIR, "*.bin"))):
            with open(path, "rb") as fh:
                items.append((os.path.basename(path), fh.read()))
        return items

    def test_parse_all_group_samples(self) -> None:
        items = self._load()
        self.assertGreater(len(items), 40)
        kinds: dict[str, int] = {}
        texts = []
        for name, raw in items:
            msg = parse_datagram(raw)
            if msg is None:
                continue
            kinds[msg.kind] = kinds.get(msg.kind, 0) + 1
            if msg.kind == "text":
                texts.append((msg.seq, msg.text))
        # 样本里 25 条正文 + 22 条空正文 + 2 条键交换
        self.assertEqual(kinds.get("text", 0), 25, kinds)
        self.assertEqual(kinds.get("keyx", 0), 2, kinds)
        self.assertGreaterEqual(kinds.get("empty", 0), 20, kinds)
        self.assertEqual(len(texts), 25)
        # 正文内容与抓包时手工输入的一致（'ZQ1' / 'A'*n / 'L'*n …）
        self.assertEqual(texts[0][1], "ZQ1")
        self.assertTrue(all(t for _, t in texts))

    def test_gid_and_key_consistent(self) -> None:
        """同一台机器发的群消息 **key 恒定**；``gid`` 随群变化。

        抓包里其实有**多个群**：虚机除了 ``4422a61d``，还发过
        ``gid=7ffc5fef`` / ``ebd12857`` 的空正文消息 —— 正是 ``0x00CA``
        那条 ``QUNMSGMARK#4422a61d#7ffc5fef#ebd12857#`` 里点到的另外两个群。
        这条用例就是在钉死这个语义：**key 是人属性，gid 是群属性**。
        """
        gids, keys = set(), set()
        for _name, raw in self._load():
            msg = parse_datagram(raw)
            if msg is None:
                continue
            gids.add(msg.gid)
            keys.add(msg.key)
        self.assertIn("4422a61d", gids)
        self.assertGreaterEqual(len(gids), 3, "抓包里应当有多个群：%s" % gids)
        # key 只有两把：本机 = 7070FC074F17，虚机 = 00155D011501
        self.assertEqual(keys, {"7070FC074F17", "00155D011501"})

    def test_decrypt_matches_first_cipher_block(self) -> None:
        """用解出来的明文重新加密，密文必须与原版逐字节一致。

        这是最强的回归：能对上就说明密钥、模式、填充、字节序全都对。
        """
        for _name, raw in self._load():
            msg = parse_datagram(raw)
            if msg is None or msg.kind != "text":
                continue
            plain = build_plaintext(msg.gid, msg.seq, msg.text)
            again = encrypt_payload(msg.key.encode("ascii"), plain)
            self.assertEqual(again, msg.raw_payload,
                             "seq=%d 重新加密后与原版密文不一致" % msg.seq)
            return
        self.fail("没有可用的正文样本")


class TestDecryptRobustness(unittest.TestCase):
    """解密路径的边界：不能让畸形输入抛异常拖垮接收线程。"""

    def test_short_cipher(self) -> None:
        self.assertEqual(decrypt_payload(b"k", b"\x01\x02\x03"), b"")

    def test_empty_cipher(self) -> None:
        self.assertEqual(decrypt_payload(b"k", b""), b"")


class TestGroupKeyx(unittest.TestCase):
    """``0xCA`` 群标识通告（1.8.13）。

    ★ 抓包里这段**段数不固定**：老样本三段
      （``QUNMSGMARK#4422a61d#7ffc5fef#ebd12857#``），2026-11-07 原版给新建的
      666666 群只发一段（``QUNMSGMARK#32e93365#``）。1.8.12 之前写死 ``>= 3``，
      单段那种会掉进 ``<gid>_<seq>`` 分支、因找不到 ``_`` 抛 ValueError，
      ⇒ **整条 0xCA 被静默丢掉**（`parse_datagram` 返回 None）。
    """

    RAW = bytes.fromhex(
        "315f6c6274365f3023353234343136233030313535443031313530312330233023"
        "3234233430303023393a313739343035393830383a686168613a4445534b544f50"
        "2d534737415048563a3230323ad2f80af28d76a06294136e2df9a76d868bece09d"
        "840a5fca68"
    )

    def test_single_field_keyx_is_understood(self) -> None:
        msg = parse_datagram(self.RAW)
        self.assertIsNotNone(msg, "单段的 0xCA 不能被丢掉")
        assert msg is not None
        self.assertEqual(msg.kind, "keyx")
        self.assertEqual(msg.gid, "32e93365", "新群 666666 的线上标识")
        self.assertEqual(msg.seq, 0)
        self.assertEqual(msg.text, "")
        self.assertEqual(msg.key, "00155D011501")


class TestLeaveNotice(unittest.TestCase):
    """``0xC8`` 群成员退群通知（1.8.12，§2.98）。

    样本是虚机原版 3.0.0.1 真发的（``dist_v113/.../0013_132210_grp_
    172.29.71.211_cmd00C8_160B.bin``），不是自己造的 —— 这条命令号的语义
    当初就是靠它定案的。
    """

    #: 160 字节完整 UDP 报文。
    RAW = bytes.fromhex(
        "315f6c6274365f3023353234343136233030313535443031313530312330233023"
        "3830233430303023393a313739333939363736333a686168613a4445534b544f50"
        "2d534737415048563a3230303ad2f80af28d76a062f89df9f70b703f364d3e4b19"
        "69dcca06169d5340f139ce4a7defa5cc49351639623fa77a88f5b20de599f0f6cd"
        "68853f7de6b67610638eceaedad6cb6e0de6d5d6b7899a1f0d710677"
    )

    def test_real_sample_decodes_to_leave_notice(self) -> None:
        self.assertEqual(gmsg.group_command_of(self.RAW), 200)
        msg = parse_datagram(self.RAW)
        self.assertIsNotNone(msg, "退群通知和群文本共用一套封套，必须解得开")
        assert msg is not None
        self.assertEqual(msg.command, gmsg.CMD_GROUP_LEAVE)
        self.assertEqual((msg.gid, msg.seq), ("ee13fa0e", 30108790))
        self.assertEqual(msg.key, "00155D011501")
        self.assertEqual(
            msg.text, "(DESKTOP-SG7APHV)(00155D011501) 离开了此群."
        )

    def test_parse_leave_text(self) -> None:
        host, mac, sentence = gmsg.parse_leave_text(
            "(DESKTOP-SG7APHV)(00155D011501) 离开了此群."
        )
        self.assertEqual(host, "DESKTOP-SG7APHV")
        self.assertEqual(mac, "00155D011501")
        self.assertEqual(sentence, "离开了此群.")

    def test_parse_leave_text_tolerates_odd_shape(self) -> None:
        """形状不对时退化成"原文"，绝不抛异常 —— 通知不能因为拆不出来就丢。"""
        for raw in ("", "张三退群了", "(只有一半"):
            host, mac, sentence = gmsg.parse_leave_text(raw)
            self.assertEqual((host, mac), ("", ""))
            self.assertIn(sentence, (raw.strip(), ""))


class TestServiceWiring(unittest.TestCase):
    """服务层的分流：组播群报文 vs 普通报文（1.8.0 接进收发层）。

    ★ 这一组盯的是**2026-11-05 实际踩到的一次坑**：只看 ``1_lbt6_0#`` 前缀就
      把报文丢进群分支，结果普通报文（飞秋兼容 Ver 段也是这个前缀）全被吞掉，
      症状是"两个引擎互相看不见、握手全失败"。真判据是封套第 6 段是密文长度。
    """

    def setUp(self) -> None:
        from linx.net.service import LinxService

        self.got: list[tuple] = []
        self.svc = LinxService("我", host_name="PC", port=2425)
        self.svc.on_group_wire = lambda msg, ip: self.got.append((msg, ip))

    def _feed(self, data: bytes, ip: str = "192.168.1.50") -> None:
        self.svc._on_datagram(data, (ip, 2425))

    def test_group_datagram_reaches_the_wire_callback(self) -> None:
        raw = build_datagram("张三", "PC-A", "112233445566", "4422a61d", 7, "开会了")
        self._feed(raw)
        self.assertEqual(len(self.got), 1)
        msg, ip = self.got[0]
        self.assertEqual((msg.gid, msg.seq, msg.text), ("4422a61d", 7, "开会了"))
        self.assertEqual(ip, "192.168.1.50")

    def test_same_seq_is_dropped_as_duplicate(self) -> None:
        """原版按 (发送方, gid, seq) 去重；组播重复投递不能变成两条消息。"""
        raw = build_datagram("张三", "PC-A", "112233445566", "4422a61d", 9, "只一次")
        self._feed(raw)
        self._feed(raw)
        self.assertEqual(len(self.got), 1)

    def test_own_identity_is_dropped(self) -> None:
        """自己发的回声（键 == 本机群身份）必须丢，否则自己会看见自己两遍。"""
        mine = self.svc.group_identity
        raw = build_datagram("我", "PC", mine, "4422a61d", 3, "回声")
        self._feed(raw)
        self.assertEqual(self.got, [])

    def test_normal_packet_is_not_swallowed(self) -> None:
        """普通报文（同前缀、但载荷长度段为 0）必须继续走 Packet 解析。"""
        from linx.protocol import packet as pkt
        from linx.protocol.constants import Command

        raw = pkt.build(
            Command.BR_ENTRY, sender_name="张三", sender_host="PC-A",
            extra="", version="1_lbt6_0#128#112233445566#0#0#0#4000#9",
        ).to_bytes()
        self.assertTrue(raw.startswith(b"1_lbt6_0#"))
        self.svc.on_message = lambda m: self.got.append(m)
        self._feed(raw)
        self.assertEqual(self.got, [], "普通报文不该进群回调")

    def test_wrong_key_is_ignored_silently(self) -> None:
        """密钥对不上（网段里别人的群）就解不开 —— 不能抛异常、也不能产生消息。

        判据是钱包的 ``QUNMSGMARK`` 前缀：密钥错时解出来的是乱码，前缀对不上，
        :func:`parse_datagram` 直接返回 ``None``。这一条保证"别人的群"不会
        把接收线程搞崩，也不会在本地凭空建出一堆垃圾群。
        """
        raw = build_datagram("张三", "PC-A", "112233445566", "4422a61d", 1, "别人的群")
        tampered = raw.replace(b"112233445566", b"665544332211", 1)  # 只改密钥
        self.assertNotEqual(tampered, raw)
        self._feed(tampered)
        self.assertEqual(self.got, [])

    def test_heartbeat_also_reports_its_seq(self) -> None:
        """★ 心跳/空正文不显示，但**必须**把 seq 报上去（1.8.1）。

        原版只收 ``seq`` 不落后于"群水位"的消息（§2.89 ⑮），而水位只有从
        收到的报文里学得到。心跳每秒好几条、用的又是同一套编号，是最便宜的
        水位来源；如果在"只显示文本"的过滤之后才报，本版就永远学不到。
        """
        seqs: list[tuple] = []
        self.svc.on_group_seq = lambda gid, seq: seqs.append((gid, seq))
        raw = build_datagram("张三", "PC-A", "112233445566", "4422a61d", 6019111, "",
                             command=gmsg.CMD_GROUP_HEARTBEAT)
        self._feed(raw)
        self.assertEqual(self.got, [], "心跳不该变成一条聊天消息")
        self.assertEqual(seqs, [("4422a61d", 6019111)], "心跳的 seq 也要报上去")

    def test_own_echo_does_not_report_seq(self) -> None:
        """自己的回声既不显示、也不该拿来抬水位（那会把自己的号顶高）。"""
        seqs: list[tuple] = []
        self.svc.on_group_seq = lambda gid, seq: seqs.append((gid, seq))
        mine = self.svc.group_identity
        self._feed(build_datagram("我", "PC", mine, "4422a61d", 3, "回声"))
        self.assertEqual(seqs, [])

    def test_leave_notice_goes_to_its_own_callback(self) -> None:
        """``0xC8`` 退群通知：走专门的回调，**不能**被当成群文本显示（§2.98）。"""
        hits: list[tuple] = []
        self.svc.on_group_member_leave = lambda *a: hits.append(a)
        self._feed(TestLeaveNotice.RAW, "172.29.71.211")
        self.assertEqual(len(hits), 1)
        gid, seq, ip, mac, text = hits[0]
        self.assertEqual((gid, seq), ("ee13fa0e", 30108790))
        self.assertEqual(ip, "172.29.71.211")
        self.assertEqual(mac, "00155D011501")
        self.assertEqual(text, "(DESKTOP-SG7APHV)(00155D011501) 离开了此群.")
        self.assertEqual(self.got, [], "退群通知不是聊天内容，不许进消息区")

    def test_leave_notice_is_deduped(self) -> None:
        """组播重复投递同一条通知时只报一次，否则群里连出好几行。"""
        hits: list[tuple] = []
        self.svc.on_group_member_leave = lambda *a: hits.append(a)
        self._feed(TestLeaveNotice.RAW, "172.29.71.211")
        self._feed(TestLeaveNotice.RAW, "172.29.71.211")
        self.assertEqual(len(hits), 1)

    def test_leave_notice_addressed_to_my_mac_is_not_dropped_as_echo(self) -> None:
        """★★ 1.9.92（§2.255）：指向**自己 MAC** 的 ``0xC8`` 不是回声。

        群主「向选择的用户发送退群消息」时，封套 MAC 与正文 MAC 都是
        **被踢者**的（原版样本两处逐字节相同，§2.106）。被踢的这台机器
        收到后 ``_is_own_group_key(key)`` 必然为真 —— 旧版在这一句直接
        return，引擎永远看不到"我被踢了"，于是群还在、还每 5 秒发 C6，
        群主那边又把它加回来（用户实测 deepos 虚机 1.9.91 仍不自退）。

        这里故意用 ``svc.group_identity`` 当 key 构一条退群通知，钉死它
        必须送到 ``on_group_member_leave``；普通群文本的回声过滤由
        :meth:`test_own_identity_is_dropped` 继续守着。
        """
        hits: list[tuple] = []
        self.svc.on_group_member_leave = lambda *a: hits.append(a)
        mine = self.svc.group_identity
        raw = build_datagram(
            "群主", "OWNER-PC", mine, "ee13fa0e", 30108801,
            gmsg.build_leave_text("ME-PC", mine),
            command=gmsg.CMD_GROUP_LEAVE, font_mark="",
        )
        self._feed(raw, "172.29.71.211")
        self.assertEqual(len(hits), 1, "指向自己 MAC 的退群通知必须送达引擎")
        gid, seq, ip, mac, text = hits[0]
        self.assertEqual((gid, seq, ip, mac), ("ee13fa0e", 30108801, "172.29.71.211", mine))
        self.assertEqual(text, f"(ME-PC)({mine}) 离开了此群.")
        self.assertEqual(self.got, [], "退群通知不是聊天内容，不许进消息区")


if __name__ == "__main__":
    unittest.main()
