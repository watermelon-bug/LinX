"""协议层单元测试：报文、附件、常量。

这些测试不碰网络与磁盘，跑起来是毫秒级的，适合在每次改动后回归。

运行::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.protocol.attachment import (  # noqa: E402
    Attachment,
    decode_attachments,
    encode_attachments,
)
from linx.protocol.constants import (  # noqa: E402
    LEGACY_ENCODING,
    Command,
    FileAttr,
    FileType,
    Option,
    command_name,
    decode_command,
    encode_command,
    has_option,
)
from linx.protocol.packet import Packet, build, next_packet_no  # noqa: E402


class TestPacket(unittest.TestCase):
    """报文头编解码。"""

    def test_roundtrip_simple(self) -> None:
        p = build(Command.BR_ENTRY, sender_name="张三", sender_host="pc-01")
        data = p.to_bytes()
        back = Packet.from_bytes(data)
        self.assertIsNotNone(back)
        assert back is not None
        self.assertEqual(back.sender_name, "张三")
        self.assertEqual(back.sender_host, "pc-01")
        self.assertEqual(back.command_id, Command.BR_ENTRY.base)
        self.assertEqual(back.packet_no, p.packet_no)

    def test_colon_in_name_is_sanitized(self) -> None:
        """用户名里的冒号是硬分隔符，必须被替换掉，否则报文结构会崩。"""
        p = build(Command.SENDMSG, sender_name="a:b:c", sender_host="h:1", extra="正文")
        data = p.to_bytes()
        # 出站默认 GBK（飞秋是 ANSI 客户端），所以这里也按 GBK 看线上字节
        text = data.decode(LEGACY_ENCODING)
        # 前 5 段之外只允许 1 个分隔用的冒号（第 6 段是附加段）
        head = text.split(":", 5)
        self.assertEqual(len(head), 6, "报文头段数不对")
        self.assertEqual(head[2], "a b c")
        self.assertEqual(head[3], "h 1")

    def test_colon_in_extra_is_preserved(self) -> None:
        """规范要求：第 5 个冒号之后的全部内容都是附加段，可自由含冒号。"""
        p = build(
            Command.SENDMSG,
            sender_name="me",
            sender_host="here",
            extra="时间 12:30:45，坐标 a:b",
        )
        back = Packet.from_bytes(p.to_bytes())
        assert back is not None
        self.assertEqual(back.extra, "时间 12:30:45，坐标 a:b")

    def test_extra_segments_split_by_nul(self) -> None:
        p = build(
            Command.SENDMSG,
            sender_name="me",
            sender_host="here",
            extra="正文\x00附件清单\x00扩展信息",
        )
        self.assertEqual(p.extra_segments(), ["正文", "附件清单", "扩展信息"])
        self.assertEqual(p.message_text, "正文")

    def test_empty_extra_yields_one_segment(self) -> None:
        p = build(Command.BR_EXIT, sender_name="me", sender_host="here")
        self.assertEqual(p.extra_segments(), [""])

    def test_gbk_fallback_decoding(self) -> None:
        """老版飞鸽传书用 GBK 发中文，解码要能兜住。"""
        p = build(Command.SENDMSG, sender_name="李四", sender_host="pc")
        gbk_bytes = p.to_bytes("gbk")
        back = Packet.from_bytes(gbk_bytes, "utf-8")
        assert back is not None
        self.assertEqual(back.sender_name, "李四")

    def test_malformed_returns_none(self) -> None:
        self.assertIsNone(Packet.from_bytes(b""))
        self.assertIsNone(Packet.from_bytes(b"garbage"))
        self.assertIsNone(Packet.from_bytes(b"1:abc:x:y:99999"))
        # command 不是数字
        self.assertIsNone(Packet.from_bytes(b"1:1:a:b:notanum"))

    def test_packet_no_is_monotonic(self) -> None:
        """同一秒内连续发多条也必须不撞号，否则回执无法对应。"""
        nums = [next_packet_no() for _ in range(2000)]
        self.assertEqual(len(nums), len(set(nums)))
        self.assertEqual(nums, sorted(nums))

    def test_oversize_packet_rejected(self) -> None:
        p = build(Command.SENDMSG, sender_name="me", sender_host="here", extra="x" * (70 * 1024))
        with self.assertRaises(ValueError):
            p.to_bytes()


class TestEmptyExtraWireForm(unittest.TestCase):
    """**空附加段报文的线上形态** —— 曾经漏测，代价是对端毫无反应。

    这里锁死一条容易被当成"无所谓"的格式约束：
    命令字段后面**必须**始终跟一个 ``:``，即使附加段是空的。

    为什么它是硬要求：飞秋的解析器按"能不能连续切出 5 个字段"判报文合法性，
    也就是报文里**至少要有 5 个冒号**。切成 4 段就把整个数据报丢掉，
    既不报错也不回执 —— 外部表现只是"什么都没发生"。

    受影响的是全部不带附加段的私有命令：窗口抖动（0xD1）、
    正在输入 / 结束输入（0x79 / 0x7A）。

    以前没有测试覆盖这里，是因为**所有有正文的消息都自带附加段**、
    天然凑够 5 个冒号，于是缺陷只在私有命令上暴露 —— 而那几条命令
    恰好没有独立的线上格式断言。现在补上。
    """

    def test_knock_exact_wire_form(self) -> None:
        """窗口抖动的完整线上字节（逐字节对齐参考实现）。

        ``compilelife/feiq``（实测可与飞秋互抖窗口）的封包代码是
        ``os<<mVersion<<sep<<packetNo<<sep<<mName<<sep<<mHost<<sep<<cmdId<<sep;``，
        且 ``SendKnockContent::write()`` 什么都不写 —— 于是线上就是
        5 个字段 + 一个**结尾分隔符**。
        """
        p = build(
            Command.KNOCK,
            sender_name="alice",
            sender_host="PC",
            packet_no=1699,
        )
        # 0xD1 = 209
        self.assertEqual(p.to_bytes(), b"1:1699:alice:PC:209:")

    def test_typing_notice_exact_wire_form(self) -> None:
        """正在输入 / 结束输入同样是"带尾随分隔符的空附加段"。"""
        for cmd, dec in ((Command.SENDINPUTING, 121), (Command.SENDINPUTEND, 122)):
            with self.subTest(command=cmd.name):
                p = build(cmd, sender_name="alice", sender_host="PC", packet_no=7)
                self.assertEqual(p.to_bytes(), f"1:7:alice:PC:{dec}:".encode())

    def test_every_empty_extra_command_has_at_least_five_separators(self) -> None:
        """没有附加段的命令，线上冒号数也不得少于 5。"""
        for cmd in (
            Command.NOOPERATION,
            Command.BR_EXIT,
            Command.KNOCK,
            Command.SENDINPUTING,
            Command.SENDINPUTEND,
        ):
            with self.subTest(command=cmd.name):
                text = build(
                    cmd, sender_name="n", sender_host="h", packet_no=1
                ).to_bytes().decode(LEGACY_ENCODING)
                self.assertGreaterEqual(
                    text.count(":"),
                    5,
                    f"{cmd.name} 的线上形态 {text!r} 分隔符不足 5 个，"
                    "飞秋会把整包丢弃",
                )

    def test_reference_parser_accepts_our_wire(self) -> None:
        """用参考实现的解析循环模拟一遍，确认它不会判废。

        直接照抄 ``feiqlib/feiqcommu.cpp`` 的 ``dumpRaw()`` 逻辑：
        连续找分隔符填满 5 个槽位，填不满就 ``return false``（整包丢弃）。
        """

        def reference_parser_ok(data: bytes) -> bool:
            text = data.decode(LEGACY_ENCODING)
            fields = 0
            pos = 0
            while fields < 5:
                found = text.find(":", pos)
                if found < 0:
                    break
                pos = found + 1
                fields += 1
            return fields >= 5

        for cmd in (Command.KNOCK, Command.SENDINPUTING, Command.SENDINPUTEND):
            with self.subTest(command=cmd.name):
                wire = build(
                    cmd, sender_name="alice", sender_host="PC", packet_no=1
                ).to_bytes()
                self.assertTrue(
                    reference_parser_ok(wire),
                    f"{cmd.name} 的报文会被参考解析器判废：{wire!r}",
                )
        # 对照组：旧形态（少了尾随冒号）确实会被判废 —— 证明这条测试有效
        self.assertFalse(reference_parser_ok(b"1:1:alice:PC:209"))

    def test_empty_extra_roundtrip_stays_empty(self) -> None:
        """补了尾随分隔符之后，回读仍必须是空附加段，不能变成别的。"""
        p = build(Command.KNOCK, sender_name="alice", sender_host="PC", packet_no=3)
        back = Packet.from_bytes(p.to_bytes())
        assert back is not None
        self.assertEqual(back.extra, "")
        self.assertEqual(back.message_text, "")
        self.assertEqual(back.command_id, Command.KNOCK.base)

    def test_old_style_without_trailing_separator_still_parses(self) -> None:
        """我方解析保持宽容：老实现发来的 4 段形态也要能读。"""
        back = Packet.from_bytes(b"1:1:alice:PC:209")
        assert back is not None
        self.assertEqual(back.extra, "")
        self.assertEqual(back.command_id, Command.KNOCK.base)

    def test_nonempty_extra_is_not_double_separated(self) -> None:
        """有附加段时不能多出一个冒号 —— 尾随分隔符与附加段共用同一个。"""
        p = build(
            Command.SENDMSG,
            sender_name="alice",
            sender_host="PC",
            packet_no=1699,
            extra="你好",
        )
        self.assertEqual(
            p.to_bytes(LEGACY_ENCODING).split(b":", 5)[5], "你好".encode("gbk")
        )
        self.assertEqual(p.to_bytes(LEGACY_ENCODING).count(b":"), 5)


class TestCommandField(unittest.TestCase):
    """32 位命令字段的合成与拆分。"""

    def test_encode_decode(self) -> None:
        value = encode_command(Command.SENDMSG, Option.UTF8OPT, Option.SENDCHECKOPT)
        base, flags = decode_command(value)
        self.assertEqual(base, Command.SENDMSG.base)
        self.assertTrue(has_option(value, Option.UTF8OPT))
        self.assertTrue(has_option(value, Option.SENDCHECKOPT))
        self.assertFalse(has_option(value, Option.FILEATTACHOPT))

    def test_absence_and_sendcheck_share_bit(self) -> None:
        """0x100 在"模式"和"发送"两个语境下含义不同 —— 规范的历史设计。"""
        self.assertEqual(int(Option.ABSENCEOPT), int(Option.SENDCHECKOPT))

    def test_command_name_readable(self) -> None:
        name = command_name(encode_command(Command.BR_ENTRY, Option.UTF8OPT))
        self.assertIn("BR_ENTRY", name)
        self.assertIn("UTF8OPT", name)

    def test_unknown_command_name(self) -> None:
        # 别拿 0x7E 当"未知"的例子了 —— 1.6.0 起它是我们自己的
        # SHARELISTREQ（文件共享，§2.83）。这里取 0xE0：飞秋的私有段是
        # 0xD0~0xDF，0xE0 之上没有任何一方声明过。
        self.assertIn("UNKNOWN", command_name(0xE0))


class TestAttachment(unittest.TestCase):
    """附件条目的编解码 —— 文件传输协商全靠它。"""

    def test_roundtrip_ascii(self) -> None:
        """ASCII 条目往返：文件名/大小/时间/类型必须保住。"""
        att = Attachment(file_id=0x1A2B, name="report.pdf", size=0x4F2C, mtime=0x6531A2C4)
        entry = att.encode()
        back = Attachment.decode(entry)
        assert back is not None
        self.assertEqual(back.file_id, 0x1A2B)
        self.assertEqual(back.name, "report.pdf")
        self.assertEqual(back.size, 0x4F2C)
        self.assertEqual(back.mtime, 0x6531A2C4)
        self.assertEqual(back.file_type, FileType.REGULAR)

    def test_roundtrip_chinese_name(self) -> None:
        att = Attachment(file_id=7, name="季度报告 2026Q1.docx", size=12345)
        back = Attachment.decode(att.encode())
        assert back is not None
        self.assertEqual(back.name, "季度报告 2026Q1.docx")

    def test_colon_in_filename_is_escaped(self) -> None:
        """文件名含冒号时要按规范转义成 ``::``，否则条目会被切错。"""
        att = Attachment(file_id=9, name="a:b:c.txt", size=1)
        entry = att.encode()
        self.assertIn("::", entry)
        back = Attachment.decode(entry)
        assert back is not None
        self.assertEqual(back.name, "a:b:c.txt")

    def test_directory_flag(self) -> None:
        att = Attachment(file_id=3, name="资料", size=0, file_type=FileType.DIR)
        back = Attachment.decode(att.encode())
        assert back is not None
        self.assertTrue(back.is_directory)
        self.assertFalse(back.is_regular)

    def test_readonly_attr_survives(self) -> None:
        att = Attachment(
            file_id=5, name="ro.txt", size=10, attrs=FileAttr.RONLYOPT | FileAttr.ARCHIVEOPT
        )
        back = Attachment.decode(att.encode())
        assert back is not None
        self.assertTrue(back.attrs & FileAttr.RONLYOPT)
        self.assertTrue(back.attrs & FileAttr.ARCHIVEOPT)

    def test_list_roundtrip(self) -> None:
        items = [
            Attachment(file_id=1, name="一.txt", size=100),
            Attachment(file_id=2, name="two.bin", size=200),
            Attachment(file_id=3, name="目录", file_type=FileType.DIR),
        ]
        seg = encode_attachments(items)
        back = decode_attachments(seg)
        self.assertEqual([a.name for a in back], ["一.txt", "two.bin", "目录"])
        self.assertEqual([a.size for a in back], [100, 200, 0])

    def test_decode_garbage(self) -> None:
        self.assertIsNone(Attachment.decode(""))
        self.assertIsNone(Attachment.decode("no-colons-here"))
        self.assertIsNone(Attachment.decode("zz:name.txt:02=1"))
        self.assertEqual(decode_attachments(""), [])


class TestAttachmentWireFormat(unittest.TestCase):
    """附件条目的**线上格式**必须逐字节对齐原版飞秋。

    这是真机联调反复踩坑的地方，前后错过三次：

    1. 最初把大小/属性写成了"扩展属性"（``02=1c,0d=1``），而它们必须是
       **位置参数**。飞秋据此丢弃整段附件 —— 表现是"报文被接受（回了
       ``RECVMSG``）但**不弹接收确认框**"，非常难猜。
    2. 改成 4 段（``序号:名:大小:属性``）：普通文件能传，但**文件夹在对端
       显示成普通文件**（1.4.4 实测："向原版发 report 文件夹，显示收到
       一个文件 report，收下来也是个 report 文件"）。因为对端把缺省的
       属性按 REGULAR 处理，而 REGULAR 永远不可能是 DIR。
    3. 正确形态是 **5 段**：``序号:名:大小:时间:属性:``，属性在**最后**。

    正确形态由反汇编的**入栈顺序**钉死（``FUN_0085e9c0``，VA ``0x85ec28``~）：

    * ``wsprintfA(dst, "%d:%s:%x%x:%x:", seq, name, sz_hi, sz_lo, t)``
      —— 3 个数字转换吃掉 5 个参数里的后 3 个；
    * 再 ``wsprintfA(dst+len, "%x:", item+0x18)`` —— 这才是属性，追加成第 5 段；
    * 再 ``wsprintfA(dst+len, "%c", 7)`` —— 条目分隔符。

    早年那次对照实验（``tools/probe_file_formats.py``）之所以选了 4 段，
    是因为唯一挂掉的 5 段候选 P4 恰好把**属性写成了 0**（无效类型），
    不是"多了一段"。这组用例把现在的结论钉死。
    """

    def test_exact_wire_form(self) -> None:
        """条目必须长成 ``序号:文件名:大小:时间:属性:``（后三者十六进制）。"""
        att = Attachment(
            file_id=26859,
            name="report.pdf",
            size=0x4F2C,
            mtime=0x6531A2C4,
            file_type=FileType.REGULAR,
        )
        self.assertEqual(att.encode(), "26859:report.pdf:04f2c:6531a2c4:1:")

    def test_attribute_is_the_last_field(self) -> None:
        """属性在第 5 段 —— 丢了它，对端就只能按普通文件处理。

        这条是 1.4.5 修复"文件夹变成文件"的回归钉子：段数必须是 5，
        且第 5 段是属性、第 4 段是时间。
        """
        att = Attachment(
            file_id=7, name="report", size=130887983, mtime=0x6AA812F9,
            file_type=FileType.DIR,
        )
        fields = att.encode().rstrip(":").split(":")
        self.assertEqual(len(fields), 5)
        self.assertEqual(fields[3], "6aa812f9")  # 时间
        self.assertEqual(fields[4], "2")         # 属性 = DIR

    def test_directory_type_survives_round_trip(self) -> None:
        att = Attachment(
            file_id=9, name="资料包", size=1024, mtime=0x6AA812F9,
            file_type=FileType.DIR,
        )
        back = Attachment.decode(att.encode())
        assert back is not None
        self.assertTrue(back.is_directory)
        self.assertEqual(back.size, 1024)
        self.assertEqual(back.mtime, 0x6AA812F9)

    def test_size_uses_two_32bit_halves(self) -> None:
        """大小照原版 ``%x%x`` 的写法：高位为 0 是 ``"0"+低位``，否则低位补 8 位。"""
        small = Attachment(file_id=1, name="a", size=0x1C)
        self.assertEqual(small.encode().split(":")[2], "01c")
        huge = Attachment(file_id=1, name="a", size=(5 << 32) | 0x1234)
        self.assertEqual(huge.encode().split(":")[2], "500001234")
        back = Attachment.decode(huge.encode())
        assert back is not None
        self.assertEqual(back.size, (5 << 32) | 0x1234)

    def test_file_id_is_decimal(self) -> None:
        """文件序号是**十进制**（飞秋用 ``wsprintfA`` 的 ``%d``）。

        写成十六进制是最容易犯的错：`int(x, 16)` 与 `int(x, 10)` 对
        含 a-f 的串才不同，纯数字串看不出差别，但飞秋那边读到的值会错。
        """
        att = Attachment(file_id=0x1A2B, name="a.txt", size=1)
        self.assertTrue(att.encode().startswith("6699:"))  # 0x1A2B == 6699

    def test_size_and_attr_are_positional(self) -> None:
        """大小/时间/属性必须各占一段，不能被合并进扩展段。"""
        att = Attachment(
            file_id=1, name="x", size=0x1C, mtime=0x6ACB9033,
            file_type=FileType.REGULAR, attrs=FileAttr.RONLYOPT,
        )
        # RONLYOPT = 0x100，叠加 REGULAR(0x01) 后 file_attr = 0x101
        self.assertEqual(
            att.encode().split(":")[:5], ["1", "x", "01c", "6acb9033", "101"]
        )

    def test_legacy_four_field_entry_still_decodes(self) -> None:
        """1.4.4 及以前我们自己发的 4 段条目仍要能解回来（别把老记录读坏）。"""
        att = Attachment.decode("0:P2.txt:1c:1:")
        assert att is not None
        self.assertEqual(att.name, "P2.txt")
        self.assertEqual(att.size, 0x1C)
        self.assertEqual(att.file_type, FileType.REGULAR)

    def test_matches_reference_implementation_shape(self) -> None:
        """与 ``FUN_0085e9c0`` 的输出同构：5 段 + 紧跟 ``\\x07``。"""
        items = [
            Attachment(file_id=1, name="a.txt", size=0x1C, mtime=0x100),
            Attachment(file_id=2, name="b.txt", size=0x2C, mtime=0x200),
        ]
        seg = encode_attachments(items)
        # 飞秋在**每条**后面都补 \x07（含最后一条），照抄它
        self.assertEqual(
            seg, "1:a.txt:01c:100:1:\x072:b.txt:02c:200:1:\x07"
        )
        back = decode_attachments(seg)
        self.assertEqual([a.name for a in back], ["a.txt", "b.txt"])
        self.assertEqual([a.size for a in back], [0x1C, 0x2C])
        self.assertEqual([a.mtime for a in back], [0x100, 0x200])

    def test_parses_ipmsg_five_field_sample(self) -> None:
        """规范形态 ``序号:名:大小:时间:属性:`` 要能解（现在这也是我们发的形态）。"""
        att = Attachment.decode("1:test.txt:14:6acb9033:1:")
        assert att is not None
        self.assertEqual(att.file_id, 1)
        self.assertEqual(att.name, "test.txt")
        self.assertEqual(att.size, 0x14)
        self.assertEqual(att.mtime, 0x6ACB9033)
        self.assertEqual(att.file_type, FileType.REGULAR)

    def test_round_trip_keeps_size_and_attr(self) -> None:
        """自己发的条目要能被自己完整解回来（大小/属性不丢）。"""
        att = Attachment(
            file_id=1234, name="报告.docx", size=123456, file_type=FileType.REGULAR
        )
        back = Attachment.decode(att.encode())
        assert back is not None
        self.assertEqual(back.file_id, 1234)
        self.assertEqual(back.name, "报告.docx")
        self.assertEqual(back.size, 123456)
        self.assertEqual(back.file_type, FileType.REGULAR)

    def test_directory_entry(self) -> None:
        # 飞秋 4 段形态
        four = Attachment.decode("3:资料:0:2:")
        assert four is not None
        self.assertEqual(four.name, "资料")
        self.assertTrue(four.is_directory)
        # 经典 5 段形态
        five = Attachment.decode("3:资料:0:6acb9033:2:")
        assert five is not None
        self.assertTrue(five.is_directory)

    def test_legacy_extended_form_still_parses(self) -> None:
        """旧式"扩展属性"写法仍要能解析 —— 收到别炸，兼容老对端。"""
        att = Attachment.decode("8a1b:报告.docx:02=4f2c,03=6531a2c4,0d=1,11=报告.docx")
        assert att is not None
        self.assertEqual(att.size, 0x4F2C)
        self.assertEqual(att.mtime, 0x6531A2C4)
        self.assertEqual(att.name, "报告.docx")

    def test_extended_attribute_segment_gives_unicode_name(self) -> None:
        """扩展属性段里若带 Unicode 名，应覆盖原文件名。"""
        att = Attachment.decode("1:?????.txt:1c:1:11=报告.docx:")
        assert att is not None
        self.assertEqual(att.name, "报告.docx")

    def test_human_size(self) -> None:
        self.assertEqual(Attachment(file_id=1, name="a", size=512).human_size(), "512 B")
        self.assertEqual(Attachment(file_id=1, name="a", size=2048).human_size(), "2.0 KB")
        self.assertEqual(
            Attachment(file_id=1, name="a", size=5 * 1024 * 1024).human_size(), "5.0 MB"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
