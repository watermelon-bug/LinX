"""与原版飞秋 3.0.0.1 互通时暴露出来的问题 —— 回归测试。

这个文件的每一条都对应一次**真机实测**（或独立实现交叉验证）中踩到的坑，
不是凭空写的：

  1. ``Command`` 用 IntFlag 建模导致 25 个成员里丢了 19 个（命令名全变 UNKNOWN）
  2. 飞秋的 Ver 段不是 ``"1"``，而是 ``1_lbt6_0#128#<MAC>#0#0#0#4000#9`` 这样的能力信标
  3. **空附加段报文必须补尾随分隔符** —— 命令号全对，飞秋却毫无反应，
     根因是它按"分隔符个数"判报文合法性（来源：独立实现交叉验证，
     回归在 ``tests/test_protocol.py::TestEmptyExtraWireForm``）

其中"金标准"字节串 :data:`REAL_FEIQ_ANSENTRY` 是原版飞秋回给本客户端的
真实应答报文，直接当夹具用 —— 协议实现只要能让它解析正确，就说明
分段、编码、命令字段拆分三处都对。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.protocol.constants import (  # noqa: E402
    FEIQ_VER_TAG,
    LEGACY_ENCODING,
    Command,
    Option,
    command_name,
    decode_command,
    feiq_version_string,
    has_option,
    parse_feiq_version,
)
from linx.protocol.packet import Packet, build  # noqa: E402

#: 原版飞秋（3.0.0.1）对本客户端 BR_ENTRY 广播的真实应答，逐字节照抄。
#:
#: 拆开看：
#:   Ver   = 1_lbt6_0#128#7070FC074F17#0#0#0#4000#9
#:   PktNo = 1791752969
#:   Name  = PC
#:   Host  = DESKTOP-CJHATP8
#:   Cmd   = 6291459 = 0x00600003 = ANSENTRY | FILEATTACHOPT | ENCRYPTOPT
#:   Extra = "PC\0\0"（三段：正文 / 附件清单 / 扩展信息）
REAL_FEIQ_ANSENTRY = (
    b"1_lbt6_0#128#7070FC074F17#0#0#0#4000#9"
    b":1791752969:PC:DESKTOP-CJHATP8:6291459:PC\x00\x00"
)

REAL_FEIQ_VER = "1_lbt6_0#128#7070FC074F17#0#0#0#4000#9"


class TestCommandEnum(unittest.TestCase):
    """命令号必须全部可枚举、可读 —— 这是 IntFlag→IntEnum 那次的回归点。"""

    def test_every_declared_member_is_canonical(self) -> None:
        """所有声明成员必须全部出现在枚举迭代里。

        用 IntFlag 时 ``ANSENTRY(0x03) = BR_ENTRY|BR_EXIT`` 这类"和值"
        会被判为组合值而剔除，于是下面的断言会挂。

        这里**刻意不写死成员总数** —— 数字会随新增命令变化，
        写死了就变成"改协议要先改测试"的负担，而且会让人误以为
        数字本身有意义。真正要守的是"声明过的一个都不能丢"。
        """
        declared = set(Command.__members__)
        canonical = {c.name for c in Command}
        self.assertEqual(
            declared,
            canonical,
            f"这些成员在枚举迭代里消失了：{sorted(declared - canonical)}",
        )
        self.assertGreaterEqual(len(canonical), 25)

    def test_no_known_command_renders_as_unknown(self) -> None:
        """所有声明过的命令号都必须能翻译出名字，不能是 UNKNOWN_0xXX。"""
        bad = [
            f"{name}(0x{int(member):02X}) → {command_name(int(member))}"
            for name, member in Command.__members__.items()
            if "UNKNOWN" in command_name(int(member))
        ]
        self.assertEqual(bad, [], f"命令名查表缺失：{bad}")

    def test_real_ansentry_command_field(self) -> None:
        """真机那条 0x00600003 必须解析成 ANSENTRY + 两个选项位。"""
        base, flags = decode_command(6291459)
        self.assertEqual(base, int(Command.ANSENTRY))
        self.assertEqual(flags, 0x00600000)
        self.assertTrue(has_option(6291459, Option.FILEATTACHOPT))
        self.assertTrue(has_option(6291459, Option.ENCRYPTOPT))
        self.assertIn("ANSENTRY", command_name(6291459))

    def test_private_extensions_are_present(self) -> None:
        """飞秋私有命令号必须与**独立实现**逐条一致。

        ⚠️ 别把这条用例的证据来源搞错。它**不是**靠 Ghidra 报告里那份
        "命令字立即数出现次数"表 —— 那份统计已证伪：``0x79``/``0x7A`` 的命中
        是 ``local_8._0_1_ = 0x79``（MSVC 的 SEH 作用域状态字节），
        ``0xD1`` 的命中是 ``unaff_EBP - 0xd1c``（栈帧偏移），
        **没有一条是协议命令常量**。

        真正的依据是 ``compilelife/feiq`` —— 一个用 Qt 写的 Mac 版飞秋，
        其 README 明确声称支持"窗口抖动"、且"可与飞秋互发表情"，即
        **已实测双向互通**。它的 ``feiqlib/ipmsg.h`` 用注释
        ``//飞秋的扩展协议`` 单独划出这一组：

            #define IPMSG_OPEN_YOU  0x00000077//no extra
            #define IPMSG_INPUTING  0x00000079//no extra
            #define IPMSG_INPUT_END 0x0000007a//no extra
            #define IPMSG_KNOCK     0x000000d1//窗口抖动
            #define IPMSG_SENDIMAGE 0x000000c0//发送图片

        注意它每条都标了 ``//no extra`` —— 这几个命令**不带附加段**。
        这条结构约束比命令号更容易被忽略，也更容易致命：
        空附加段的报文若没有尾随分隔符，会被飞秋按"字段数不足"整包丢弃，
        外部表现就是"命令号明明对了，对端却毫无反应"。
        回归见 ``tests/test_protocol.py::TestEmptyExtraWireForm``。
        """
        self.assertEqual(int(Command.OPEN_YOU), 0x77)
        self.assertEqual(int(Command.SENDINPUTING), 0x79)
        self.assertEqual(int(Command.SENDINPUTEND), 0x7A)
        self.assertEqual(int(Command.SENDIMAGE), 0xC0)
        self.assertEqual(int(Command.KNOCK), 0xD1)

    def test_private_command_table_matches_reference_implementation(self) -> None:
        """整张私有命令表逐项对照 —— 防止以后有人"顺手改个值"。

        左边是本项目的常量名，右边是参考实现的宏名与值。
        这条用例的价值在于：**它是唯一一处把外部证据写进代码的地方**，
        以后谁改了这些值，测试会直接把出处指出来。
        """

        reference_table = {
            # 本项目常量名     参考实现宏名        命令号
            "OPEN_YOU": ("IPMSG_OPEN_YOU", 0x77),
            "SENDINPUTING": ("IPMSG_INPUTING", 0x79),
            "SENDINPUTEND": ("IPMSG_INPUT_END", 0x7A),
            "SENDIMAGE": ("IPMSG_SENDIMAGE", 0xC0),
            "KNOCK": ("IPMSG_KNOCK", 0xD1),
        }
        for ours, (theirs, value) in reference_table.items():
            with self.subTest(command=ours):
                self.assertEqual(
                    int(Command[ours]),
                    value,
                    f"{ours} 与参考实现的 {theirs} 不一致"
                    "（出处：compilelife/feiq 的 feiqlib/ipmsg.h）",
                )

    def test_private_commands_carry_no_extra(self) -> None:
        """``//no extra`` 是硬约束：这几条命令的附加段必须为空。

        如果哪天有人给窗口抖动"顺手加个说明正文"，报文就可能被对端拒掉 ——
        这条用例把那个约束钉住。
        """
        for cmd in (
            Command.KNOCK,
            Command.OPEN_YOU,
            Command.SENDINPUTING,
            Command.SENDINPUTEND,
        ):
            with self.subTest(command=cmd.name):
                wire = Packet(
                    packet_no=1,
                    command=int(cmd),
                    sender_name="linx",
                    sender_host="PC",
                ).to_bytes()
                # 5 个分隔符之后必须什么都没有（空附加段）
                self.assertEqual(wire.decode(LEGACY_ENCODING).split(":", 5)[5], "")


class TestLinxVersionString(unittest.TestCase):
    """飞秋 Ver 段的构造与解析。"""

    def test_builds_byte_identical_to_real_client(self) -> None:
        """用真机那台机器的 MAC 构造，必须与它自己发的一模一样。"""
        self.assertEqual(feiq_version_string("7070FC074F17"), REAL_FEIQ_VER)

    def test_mac_is_normalized(self) -> None:
        """MAC 允许带分隔符/小写，输出要归一成 12 位大写。"""
        for raw in ("70:70:fc:07:4f:17", "70-70-FC-07-4F-17", "7070fc074f17"):
            with self.subTest(raw=raw):
                self.assertEqual(feiq_version_string(raw), REAL_FEIQ_VER)

    def test_empty_mac_still_well_formed(self) -> None:
        self.assertTrue(feiq_version_string("").startswith("1_lbt6_0#128#"))

    def test_parse_real_version(self) -> None:
        info = parse_feiq_version(REAL_FEIQ_VER)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info["protocol"], 1)
        self.assertEqual(info["tag"], FEIQ_VER_TAG)
        self.assertEqual(info["major"], 6)
        self.assertEqual(info["minor"], 0)
        self.assertEqual(info["mac"], "7070FC074F17")

    def test_parse_roundtrip(self) -> None:
        self.assertEqual(parse_feiq_version(feiq_version_string("AABBCCDDEEFF"))["mac"],
                         "AABBCCDDEEFF")

    def test_parse_rejects_non_feiq(self) -> None:
        """规范值 "1" 与随便的串都不该被当成飞秋格式。"""
        for value in ("1", "", "1_lbt", "hello:world"):
            with self.subTest(value=value):
                self.assertIsNone(parse_feiq_version(value))


class TestRealLinxPacket(unittest.TestCase):
    """用真机抓到的报文当夹具，验证解析链路。"""

    def test_parse_real_ansentry(self) -> None:
        p = Packet.from_bytes(REAL_FEIQ_ANSENTRY)
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.version, REAL_FEIQ_VER)
        self.assertEqual(p.packet_no, 1791752969)
        self.assertEqual(p.sender_name, "PC")
        self.assertEqual(p.sender_host, "DESKTOP-CJHATP8")
        self.assertEqual(p.command, 6291459)
        self.assertEqual(p.command_id, int(Command.ANSENTRY))

    def test_real_packet_extra_has_three_segments(self) -> None:
        """附加段必须是 \\0 三分 —— 这是本客户端解析约定成立的前提。"""
        p = Packet.from_bytes(REAL_FEIQ_ANSENTRY)
        assert p is not None
        self.assertEqual(p.extra_segments(), ["PC", "", ""])
        self.assertEqual(p.message_text, "PC")

    def test_real_packet_is_recognized_as_feiq(self) -> None:
        p = Packet.from_bytes(REAL_FEIQ_ANSENTRY)
        assert p is not None
        self.assertIsNotNone(parse_feiq_version(p.version))

    def test_our_packet_has_same_shape_as_real_one(self) -> None:
        """本客户端发出的报文，字段布局必须与真机那条同构。

        做法：用同样的字段值构造一条，跟真机字节串比对（除报文号外应全等）。
        """
        ours = build(
            Command.ANSENTRY,
            sender_name="PC",
            sender_host="DESKTOP-CJHATP8",
            extra="PC\x00\x00",
            options=int(Option.FILEATTACHOPT) | int(Option.ENCRYPTOPT),
            packet_no=1791752969,
            version=REAL_FEIQ_VER,
        )
        self.assertEqual(ours.to_bytes(), REAL_FEIQ_ANSENTRY)

    def test_version_survives_roundtrip(self) -> None:
        ours = build(
            Command.BR_ENTRY,
            sender_name="甲",
            sender_host="pc",
            version=REAL_FEIQ_VER,
        )
        back = Packet.from_bytes(ours.to_bytes())
        assert back is not None
        self.assertEqual(back.version, REAL_FEIQ_VER)
        # 默认仍应是规范值
        default = build(Command.BR_ENTRY, sender_name="甲", sender_host="pc")
        self.assertEqual(default.version, "1")


class TestServiceVersionWiring(unittest.TestCase):
    """服务层必须把 Ver 段注入到**每一条**出站报文。"""

    def test_service_uses_feiq_version_by_default(self) -> None:
        from linx.net.service import LinxService

        svc = LinxService("测试", host_name="h", port=0)
        try:
            self.assertIn("_lbt", svc.packet_version)
            p = svc._build(Command.BR_ENTRY, sender_name="a", sender_host="b")
            self.assertEqual(p.version, svc.packet_version)
        finally:
            svc.stop()

    def test_service_can_fall_back_to_spec_version(self) -> None:
        from linx.net.service import LinxService

        svc = LinxService("测试", host_name="h", port=0, feiq_compat_ver=False)
        try:
            self.assertEqual(svc.packet_version, "1")
            p = svc._build(Command.BR_ENTRY, sender_name="a", sender_host="b")
            self.assertEqual(p.version, "1")
        finally:
            svc.stop()


class TestUnknownCommandDump(unittest.TestCase):
    """未知命令的原始报文要**整份**落盘，不能只留日志里那一段。

    2026-10-31 抓原版「加群邀请」（命令 `0xC5`，724 字节）时，日志里的 hex
    只保留前 400 字节 —— 恰好把后 324 字节切掉了，而群号/群名很可能就在
    那一段里。日志是拼出来的字符串，天然有上限；取证必须落文件。
    """

    #: 真机 0xC5 的前半段（原样取自 2026-10-31 的抓包十六进制）。
    HEAD = (
        b"1_lbt6_0#524416#00155D011501#0#0#24#4000#9"
        b":1793396351:haha:DESKTOP-SG7APHV:2097349:"
    )

    def _payload(self, total: int = 724) -> bytes:
        """凑一条与真机同样长度的报文（尾部用 0 填，只为验长度不被截）。"""
        return self.HEAD + b"\x00" * (total - len(self.HEAD))

    def test_dump_keeps_the_whole_datagram(self) -> None:
        import pathlib
        import tempfile
        from unittest.mock import patch

        from linx.net.service import LinxService

        payload = self._payload()
        svc = LinxService("测试", host_name="h", port=0)
        try:
            svc.log = lambda *_a, **_k: None      # type: ignore[method-assign]
            with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"LINX_HOME": tmp}
            ):
                from linx.store import config as _cfg

                _cfg._reset_home_cache()  # noqa: SLF001
                svc._dump_unknown(0xC5, payload, "172.31.58.26")  # noqa: SLF001
                # ★ 1.9.98 起运行期文件统一收进 <工作目录>/data 下
                path = pathlib.Path(tmp) / "data" / "unknown_cmd" / "0x00C5_01.bin"
                self.assertTrue(path.exists(), f"没落盘：{list(pathlib.Path(tmp).rglob('*'))}")
                self.assertEqual(path.read_bytes(), payload, "落盘内容被截断了")
                self.assertEqual(len(path.read_bytes()), 724)
        finally:
            svc.stop()

    def test_dump_is_capped_per_command(self) -> None:
        """同一命令最多留 10 份 —— 端口上还有第三方软件的心跳，别把盘写满。"""
        import pathlib
        import tempfile
        from unittest.mock import patch

        from linx.net.service import LinxService

        payload = self._payload(80)
        svc = LinxService("测试", host_name="h", port=0)
        try:
            svc.log = lambda *_a, **_k: None      # type: ignore[method-assign]
            with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"LINX_HOME": tmp}
            ):
                from linx.store import config as _cfg

                _cfg._reset_home_cache()  # noqa: SLF001
                for _ in range(15):
                    svc._dump_unknown(0xC5, payload, "172.31.58.26")  # noqa: SLF001
                files = list(
                    (pathlib.Path(tmp) / "data" / "unknown_cmd").glob("*.bin")
                )
                self.assertEqual(len(files), 10)
        finally:
            svc.stop()


class TestPrimaryMac(unittest.TestCase):
    """MAC 获取必须稳、格式必须对（拿不到也不能抛）。"""

    def test_format(self) -> None:
        from linx.net.transport import primary_mac

        mac = primary_mac()
        self.assertIsInstance(mac, str)
        if mac:
            self.assertEqual(len(mac), 12)
            self.assertTrue(all(c in "0123456789ABCDEF" for c in mac), mac)

    def test_usable_in_version_string(self) -> None:
        from linx.net.transport import primary_mac

        self.assertTrue(feiq_version_string(primary_mac()).startswith("1_lbt"))


class TestSplitTarget(unittest.TestCase):
    """额外单播目标的 ``ip[:port]`` 解析。

    同机联调必须靠它：上线广播默认走**本端端口**，而原版飞秋只听 2425，
    所以要把 ``127.0.0.1:2425`` 加进目标，它才收得到。
    """

    def test_forms(self) -> None:
        from linx.net.transport import split_target

        cases = {
            "192.168.2.7": ("192.168.2.7", None),
            "192.168.2.7:2425": ("192.168.2.7", 2425),
            "  127.0.0.1:2425  ": ("127.0.0.1", 2425),
            "192.168.2.7:abc": ("192.168.2.7", None),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(split_target(raw), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
