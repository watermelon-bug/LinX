"""端到端协议回环测试：两个 :class:`LinxService` 实例在 127.0.0.1 上真实收发。

这是最有价值的一组测试 —— 它验证的是**报文真的能被另一份实现理解**，
而不是"我 encode 了我自己 decode 得出来"。

回环能成立依赖一个实现细节：应答报文发回**数据报的源端口**，
而不是硬编码 2425。真实网络里所有人的端口都是 2425，所以行为一致；
同一台机器上跑两个实例时，靠源端口才能区分彼此。

覆盖的协议流程：
  1. ``BR_ENTRY`` -> ``ANSENTRY`` 握手（成员发现）
  2. ``SENDMSG|SENDCHECKOPT`` -> ``RECVMSG`` 回执（送达确认）
  3. ``SENDINPUTING`` 输入状态通知
  4. ``KNOCK`` 窗口抖动
  5. ``BR_EXIT`` 下线广播
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.model.message import Message, MessageKind, MessageState  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.net.service import LinxService  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol.constants import (  # noqa: E402
    DEFAULT_ENCODING,
    LEGACY_ENCODING,
    Command,
    Option,
)


#: 端口取号统一走 ``tests/_ports.py``。
#:
#: 原来这个文件自带一份 ``free_udp_port``：先 ``bind(("",0))`` 取号、再关掉、
#: 再让引擎去绑，失败就重试 32 次。**这套写法有个致命前提是错的** ——
#: Windows 上 ``bind(0)`` 是**递增发放**的，所以"重试 32 次"其实只是**连着的
#: 32 个号**；一旦第 1 个落进 ``netsh`` 报出的排除区间（有的宽 100），
#: 后面 31 次**全部**落在同一个区间里。
#: 共享模块改成"从排除区间之外挑号 + 洗牌池 + UDP/TCP 真绑复核"，
#: 并且**引擎同端口要同时绑 UDP 和 TCP**，所以两个协议都得验。
#:
#: 把 ``tests/`` 自己放进 ``sys.path``：``unittest discover -s tests`` 会自动加，
#: 但直接 ``python -m unittest tests.test_loopback`` 时只有项目根在路径上。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ports import free_udp_port  # noqa: E402


def wait_for(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    """轮询等待条件成立（比 sleep 固定时长更稳，也更快）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class LoopbackPair:
    """两个互相认识的 LinxService，作为测试夹具。"""

    def __init__(self) -> None:
        self.port_a = free_udp_port()
        self.port_b = free_udp_port()
        # 主机名取不同值只是为了断言好写；同主机名也必须能互通，
        # 见 TestSameHostPeers。
        self.a = LinxService("Alice", host_name="host-a", port=self.port_a)
        self.b = LinxService("Bob", host_name="host-b", port=self.port_b)

        self.b_messages: list[Message] = []
        self.a_messages: list[Message] = []
        self.b_typing: list[tuple[str, bool]] = []
        self.a_peers: list[Peer] = []

        self.b.on_message = self.b_messages.append
        self.a.on_message = self.a_messages.append
        self.b.on_typing = lambda ip, t: self.b_typing.append((ip, t))
        self.a.on_peer_online = self.a_peers.append

        self.a.start()
        self.b.start()

    def handshake(self) -> None:
        """让 A 主动向 B 打招呼，双方都进入对方的在线表。"""
        entry = pkt.build(
            Command.BR_ENTRY,
            sender_name=self.a.user_name,
            sender_host=self.a.host_name,
            extra=self.a._build_entry_extra(0),
        )
        # 绕过广播，直接单播到 B 的端口
        self.a.transport.send(entry.to_bytes(), "127.0.0.1", self.port_b)

        ok = wait_for(lambda: "127.0.0.1" in self.a.peers and "127.0.0.1" in self.b.peers)
        if not ok:
            raise AssertionError("BR_ENTRY / ANSENTRY 握手未完成")

    def close(self) -> None:
        try:
            self.a.stop()
        finally:
            self.b.stop()


class TestEntryHandshake(unittest.TestCase):
    def test_br_entry_gets_ansentry(self) -> None:
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            self.assertEqual(peer.name, "Bob")
            self.assertEqual(peer.host, "host-b")
            # B 也应该认识 Alice
            self.assertEqual(pair.b.peers["127.0.0.1"].name, "Alice")
            self.assertTrue(pair.a_peers, "on_peer_online 未触发")
        finally:
            pair.close()

    def test_exit_removes_peer(self) -> None:
        pair = LoopbackPair()
        try:
            pair.handshake()
            self.assertIn("127.0.0.1", pair.a.peers)

            gone: list[Peer] = []
            pair.a.on_peer_offline = gone.append
            bye = pkt.build(
                Command.BR_EXIT, sender_name="Bob", sender_host="host-b"
            )
            pair.b.transport.send(bye.to_bytes(), "127.0.0.1", pair.port_a)

            self.assertTrue(wait_for(lambda: "127.0.0.1" not in pair.a.peers))
            self.assertTrue(gone)
        finally:
            pair.close()


class TestMessaging(unittest.TestCase):
    def test_text_message_and_ack(self) -> None:
        """完整链路：A 发 SENDMSG -> B 收到 -> B 回 RECVMSG -> A 标记已送达。"""
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            msg = pair.a.send_text(peer, "晚上一起吃饭？", need_ack=True)
            self.assertEqual(msg.state, MessageState.SENT)

            # B 收到了
            self.assertTrue(wait_for(lambda: len(pair.b_messages) >= 1))
            received = pair.b_messages[0]
            self.assertEqual(received.text, "晚上一起吃饭？")
            self.assertEqual(received.peer_name, "Alice")
            self.assertEqual(received.kind, MessageKind.TEXT)

            # A 收到回执后状态变为已送达
            self.assertTrue(
                wait_for(lambda: msg.state == MessageState.ACKED),
                f"回执未到达，状态仍为 {msg.state}",
            )
        finally:
            pair.close()

    def test_feishu_rich_text_marker_is_parsed_on_receive(self) -> None:
        """飞秋正文尾部的 ``{/font;...;}`` 标记：收下来必须是干净正文 + 字体信息。

        样本从真机 ``messages.body`` 列逐字抄来（见 ``tests/test_richtext.py``），
        这里再走一遍**完整 UDP 链路**：编码（GBK）、附加段切分、命令路由
        任何一环出问题，这条都会红 —— 单测过而链路不过，正是上次
        "空附加段少分隔符"那种坑的典型形态。
        """
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            raw = "你是谁\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}"
            pair.a.send_text(peer, raw, need_ack=True)

            self.assertTrue(wait_for(lambda: len(pair.b_messages) >= 1))
            received = pair.b_messages[0]
            self.assertEqual(received.text, "你是谁")
            self.assertNotIn("{/font", received.text)
            self.assertEqual(received.rich_source, raw)
            self.assertEqual(received.font_family, "微软雅黑")
            self.assertEqual(received.font_size, 12)
            self.assertEqual(received.font_color, "#004080")
            # 渲染层也不能把原始标记露出来
            self.assertEqual([r.text for r in received.rich_runs], ["你是谁"])
        finally:
            pair.close()

    def test_broadcast_message_flag(self) -> None:
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            pair.a.send_text(peer, "群发测试", broadcast=True)
            self.assertTrue(wait_for(lambda: len(pair.b_messages) >= 1))
            self.assertEqual(pair.b_messages[0].text, "群发测试")
        finally:
            pair.close()

    def test_auto_reply(self) -> None:
        """设置了自动回复时，收到消息要自动答一条，且不能形成乒乓。"""
        pair = LoopbackPair()
        try:
            pair.b.auto_reply = "我现在不在，稍后回复你。"
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            pair.a.send_text(peer, "在吗", need_ack=False)

            self.assertTrue(
                wait_for(lambda: len(pair.a_messages) >= 1),
                "未收到自动回复",
            )
            self.assertIn("稍后回复", pair.a_messages[0].text)
            # 等一会儿确认没有无限循环
            before = len(pair.a_messages)
            time.sleep(0.4)
            self.assertLessEqual(len(pair.a_messages) - before, 1)
        finally:
            pair.close()

    def test_typing_indicator(self) -> None:
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            pair.a.send_typing(peer, True)
            self.assertTrue(wait_for(lambda: len(pair.b_typing) >= 1))
            self.assertEqual(pair.b_typing[0], ("127.0.0.1", True))
        finally:
            pair.close()

    def test_knock(self) -> None:
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            pair.a.send_knock(peer)
            self.assertTrue(
                wait_for(
                    lambda: any(m.kind == MessageKind.KNOCK for m in pair.b_messages)
                ),
                "未收到窗口抖动",
            )
        finally:
            pair.close()

    def test_typing_is_throttled(self) -> None:
        """同一状态 1 秒内只发一次，避免刷屏。"""
        pair = LoopbackPair()
        try:
            pair.handshake()
            peer = pair.a.peers["127.0.0.1"]
            for _ in range(10):
                pair.a.send_typing(peer, True)
            time.sleep(0.3)
            self.assertLessEqual(len(pair.b_typing), 1)
        finally:
            pair.close()

    def test_file_negotiation_packet(self) -> None:
        """带附件的 SENDMSG 要能被解析出附件清单，并触发文件邀约回调。"""
        pair = LoopbackPair()
        try:
            pair.handshake()
            offers: list[tuple[str, list, int]] = []
            pair.b.on_file_request = lambda ip, atts, pno: offers.append((ip, atts, pno))

            from linx.protocol.attachment import Attachment

            peer = pair.a.peers["127.0.0.1"]
            atts = [Attachment(file_id=0x100, name="说明.txt", size=42)]
            for att in atts:
                pair.a.register_outgoing_file("127.0.0.1", att, "/tmp/说明.txt")
            pair.a.send_text(peer, "文件来了", attachments=atts)

            self.assertTrue(wait_for(lambda: len(offers) >= 1), "未收到文件邀约")
            ip, got, packet_no = offers[0]
            self.assertEqual(got[0].name, "说明.txt")
            self.assertEqual(got[0].size, 42)
            self.assertGreater(packet_no, 0)
        finally:
            pair.close()


class TestInlineImage(unittest.TestCase):
    """内嵌图片：发送用 ``SENDMSG + FILEATTACHOPT``，接收额外认私有的 ``SENDIMAGE``。

    这里的三条结论都是**真机实测**来的（README §2.23，2026-10-17）：

    1. 用 ``SENDMSG`` + 一个 PNG 附件发给虚机里的原版飞秋 3.0.0.1，它把图**当文件**：
       聊天窗里只有一句「给您发送了 1 个文件(夹),请在右侧接收」，文件进右侧
       接收队列（类型写着"文件"），必须手动接收。
    2. 改成私有命令 ``SENDIMAGE(0xC0)``（``compilelife/feiq`` 的 ``ipmsg.h``
       里写着 ``#define IPMSG_SENDIMAGE 0x000000c0``）—— **更糟**：
       三个变体（带/不带 SENDCHECKOPT、带/不带 FILEATTACHOPT）全被飞秋
       **整包丢弃**，连 RECVMSG 回执都没有。判定工具见 ``tools/probe_image_command.py``。
    3. 所以发送侧**保持 SENDMSG**；接收侧**额外**认 0xC0（万一别家客户端发它）。

    两条用例一条验发出去的命令号、一条验收进来的分类，缺一不可：
    只验前者会漏掉"收到了却不认识"，只验后者会漏掉"发出去了但对面不认"。
    """

    def _image_attachment(self, file_id: int = 0x321):
        from linx.protocol.attachment import Attachment

        return Attachment(file_id=file_id, name="截图.png", size=2048)

    def test_image_goes_out_as_sendmsg_with_attachment(self) -> None:
        """线上命令字段必须是 ``SENDMSG | FILEATTACHOPT | SENDCHECKOPT``。

        **曾经想改成 0xC0，被实验否掉了**（见 README §2.23）：把四个变体用不同
        文件名一次发给真机飞秋，只有 ``SENDMSG`` 那版出现在它的接收队列里，
        三个 ``SENDIMAGE`` 变体（带/不带 SENDCHECKOPT、带/不带 FILEATTACHOPT）
        **全被整包丢弃**，连回执都不给。所以这里钉住 SENDMSG —— 防止以后有人
        "根据参考实现的 ipmsg.h" 又把它改成 0xC0。
        """
        pair = LoopbackPair()
        try:
            pair.handshake()
            sent: list[bytes] = []
            original = pair.a.transport.send

            def spy(data, ip, port):  # noqa: ANN001
                sent.append(data)
                return original(data, ip, port)

            pair.a.transport.send = spy  # type: ignore[assignment]

            att = self._image_attachment()
            pair.a.register_outgoing_file("127.0.0.1", att, "/tmp/截图.png")
            pair.a.send_text(
                pair.a.peers["127.0.0.1"], "", attachments=[att],
                kind=MessageKind.IMAGE,
            )

            self.assertTrue(sent, "没有报文发出")
            packet = pkt.Packet.from_bytes(sent[-1])
            self.assertIsNotNone(packet)
            self.assertEqual(packet.command_id, int(Command.SENDMSG))
            self.assertTrue(
                packet.option_flags & int(Option.FILEATTACHOPT),
                "图片靠附件通道走，必须置 FILEATTACHOPT",
            )
        finally:
            pair.close()

    def test_received_sendimage_with_attachment_is_ignored(self) -> None:
        """0xC0 上塞**附件清单**必须被忽略，不能当成图片/文件收下。

        这条是 §2.24 那次实验的"负面回归"：四个变体全被真机飞秋丢掉，
        我们这边也不能例外地把它读成一堆乱码附件。真正的 0xC0 载荷是
        分块 JPEG（见 :class:`TestChunkedImageTransfer`）。
        """
        pair = LoopbackPair()
        try:
            pair.handshake()
            inline: list[tuple[str, list, int]] = []
            offers: list[tuple[str, list, int]] = []
            pair.b.on_inline_image = lambda ip, atts, pno: inline.append((ip, atts, pno))
            pair.b.on_file_request = lambda ip, atts, pno: offers.append((ip, atts, pno))

            from linx.protocol.attachment import encode_attachments

            att = self._image_attachment(0x322)
            extra = "\x00".join(["", encode_attachments([att]), ""])
            raw = pkt.build(
                Command.SENDIMAGE,
                sender_name="Alice",
                sender_host="host-a",
                extra=extra,
                options=int(Option.SENDCHECKOPT) | int(Option.FILEATTACHOPT),
            )
            pair.a.transport.send(raw.to_bytes(), "127.0.0.1", pair.port_b)
            time.sleep(0.6)

            self.assertEqual(inline, [], "带附件清单的 0xC0 不该被当成内嵌图片")
            self.assertEqual(offers, [], "也不该被当成文件邀约")
        finally:
            pair.close()


class TestChunkedImageTransfer(unittest.TestCase):
    """飞秋原生内嵌图片：``SENDIMAGE 0xC0`` + 512 字节分块 JPEG（README §2.25）。

    验证的是**跨实现**的那条链：把 JPEG 切块、每块发 3 遍、收端按偏移拼回，
    拼出来的字节必须与原文一字不差。载荷里故意塞了 ``\\x00`` 和 0x80~0xFF
    的高位字节 —— 只要实现走了 str 编解码就必然坏掉，这条用例就会红。
    """

    def test_chunked_image_roundtrip(self) -> None:
        from linx.protocol.inline_image import ImageHeader, split_image

        # 造一张"图"：JPEG 头 + 二进制噪声（含大量 \x00 与高位字节）
        payload = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + bytes(
            (i * 37) % 256 for i in range(3000)
        )
        self.assertGreater(len(payload), 512 * 4)

        pair = LoopbackPair()
        try:
            pair.handshake()
            got: list[tuple[str, bytes, str]] = []
            # 第 4 个参数是"占位消息"（原版先发的那条带 /~#>tid<B~ 的 SENDMSG）
            pair.b.on_inline_image_data = lambda ip, data, tid, slot=None: got.append(
                (ip, data, tid)
            )
            msgs: list[Message] = []
            pair.b.on_message = msgs.append

            chunks = split_image(payload, transfer_id="cafe0001")
            for header_text, blob in chunks:
                for _ in range(3):  # 原版每块发 3 遍
                    raw = pkt.build(
                        Command.SENDIMAGE,
                        sender_name="Alice",
                        sender_host="host-a",
                        extra="",
                        options=int(Option.FILEATTACHOPT),
                    )
                    wire = pair.a._wire_with_raw_extra(
                        raw, header_text.encode("ascii") + b"\x00" + blob + b"\x00"
                    )
                    pair.a.transport.send(wire, "127.0.0.1", pair.port_b)

            self.assertTrue(wait_for(lambda: len(got) == 1), "分块图片没有被拼起来")
            ip, data, tid = got[0]
            self.assertEqual(ip, "127.0.0.1")
            self.assertEqual(tid, "cafe0001")
            self.assertEqual(data, payload, "拼回来的字节与原文不一致（编码被改坏了）")
            # 一条 0xC0 只能触发**一次** on_inline_image_data（重复块不能再算一次）
            time.sleep(0.4)
            self.assertEqual(len(got), 1, "重复块又触发了一次完成回调")
        finally:
            pair.close()

    def test_receives_original_const_fields_variant(self) -> None:
        """原版发来的头部第 7 字段是 ``1``，我们必须照样能拼出图（1.3.9）。

        用户日志实证（172.22.20.149 → 本机）::

            08c0dd6b|123848|0|242|1|512|0|1|0|00000000

        我们抓包样本里第 7 字段是 ``2``，而 1.3.8 及以前把它写死成
        ``fields[6:9] == ("0","2","0")`` —— 对端每一块都被判"头部无法解析"
        并被静默丢弃，用户只看到"收到消息"，图永远不出现。这条用例不看
        ``split_image``（它发的是 0|2|0），而是**手工按原版格式造包**。
        """
        payload = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + bytes(
            (i * 53) % 256 for i in range(2600)
        )
        chunk_size = 512
        total_chunks = (len(payload) + chunk_size - 1) // chunk_size
        tid = "08c0dd6b"

        pair = LoopbackPair()
        try:
            pair.handshake()
            got: list[tuple[str, bytes, str]] = []
            pair.b.on_inline_image_data = lambda ip, data, tid_, slot=None: got.append(
                (ip, data, tid_)
            )
            for index in range(total_chunks):
                offset = index * chunk_size
                blob = payload[offset : offset + chunk_size]
                header = (
                    f"{tid}|{len(payload)}|{offset}|{total_chunks}|{index + 1}"
                    f"|{len(blob)}|0|1|0|00000000#"
                )
                raw = pkt.build(
                    Command.SENDIMAGE,
                    sender_name="haha",
                    sender_host="DESKTOP-SG7APHV",
                    extra="",
                    options=int(Option.FILEATTACHOPT),
                )
                wire = pair.a._wire_with_raw_extra(
                    raw, header.encode("ascii") + b"\x00" + blob + b"\x00"
                )
                pair.a.transport.send(wire, "127.0.0.1", pair.port_b)

            self.assertTrue(
                wait_for(lambda: len(got) == 1),
                "原版格式（0|1|0）的分块图片没有被拼起来",
            )
            ip, data, tid_got = got[0]
            self.assertEqual(tid_got, tid)
            self.assertEqual(data, payload)
        finally:
            pair.close()

    def test_service_send_inline_image(self) -> None:
        """走**真正的发送接口** ``send_inline_image``（而不是手工造包）。

        为什么必须单测这条：上一轮 ``send_image`` 栽在 ``describe_local_path``
        的解包上，400+ 用例全绿也没发现 —— 因为用例只覆盖了入参校验，
        **正常路径一次都没走过**。这里把正常路径钉死。
        """
        payload = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + bytes(range(256)) * 5
        pair = LoopbackPair()
        try:
            pair.handshake()
            got: list[tuple[str, bytes, str]] = []
            # 第 4 个参数是"占位消息"（原版先发的那条带 /~#>tid<B~ 的 SENDMSG）
            pair.b.on_inline_image_data = lambda ip, data, tid, slot=None: got.append(
                (ip, data, tid)
            )

            slots: list = []

            def _on_image(ip, data, tid, slot=None):
                got.append((ip, data, tid))
                slots.append(slot)

            pair.b.on_inline_image_data = _on_image

            peer = pair.a.peers["127.0.0.1"]
            msg = pair.a.send_inline_image(peer, payload, name="截图.jpg", repeat=1)

            self.assertEqual(msg.kind, MessageKind.IMAGE)
            self.assertEqual(msg.attachments[0].name, "截图.jpg")
            self.assertEqual(msg.attachments[0].size, len(payload))
            self.assertNotEqual(msg.state, MessageState.FAILED)
            self.assertTrue(wait_for(lambda: len(got) == 1), "对端没拼出图片")
            self.assertEqual(got[0][1], payload)
            self.assertTrue(got[0][2], "传输号不该为空")
            # ★ 关键：对端必须先收到那条**占位消息**（正文 /~#>tid<B~），
            # 否则飞秋那边数据收下了却无处显示（README §2.25 的坑）
            self.assertIsNotNone(slots[0], "对端没认出占位消息，图会无处安放")
        finally:
            pair.close()

    def test_inline_image_wire_matches_original_ver_and_packet_no(self) -> None:
        """★ 2026-12-19：图片链路要与原版单聊 0xC0 原件同形（`_cap/cap.pcap`）。

        原版单聊发图的两处实测特征：
          * Ver 段第 2 段是 **262272**（0x40080），不是普通消息的 128；
          * 同一块重复发送时**复用同一个 packet_no**（整轮重发才换新号）。

        我们之前 Ver 段是 128，且每遍 `_build` 一个新号 —— 原版会把同一块
        当多个不同报文重复处理；实测 158×345 小图把虚机里的飞秋打崩。
        """
        from linx.protocol.constants import parse_feiq_version
        from linx.protocol.inline_image import split_image

        payload = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + bytes(range(256)) * 3
        chunks = split_image(payload)
        self.assertGreaterEqual(len(chunks), 2, "用例要覆盖多个分块")

        captured: list[bytes] = []
        port = free_udp_port()
        svc = LinxService("A", host_name="ha", port=port)
        svc.start()
        try:
            def spy(data, target, port_=None):
                captured.append(data)
                return True  # 只抓出站字节，不真正发到网络（避免打进本机 2425 上正在运行的客户端）

            svc.transport.send = spy  # type: ignore[assignment]
            svc.send_inline_image(
                Peer(ip="127.0.0.1", name="X"), payload, name="t.jpg", repeat=3
            )
        finally:
            svc.stop()

        self.assertEqual(len(captured), 1 + len(chunks) * 3, "1 条槽位 + 每块 3 遍")
        slot = pkt.Packet.from_bytes(captured[0])
        assert slot is not None
        self.assertEqual(slot.command_id & 0xFF, int(Command.SENDMSG))
        self.assertEqual(parse_feiq_version(slot.version)["flag"], 262272)

        data_packets = captured[1:]
        per_block_first: list[int] = []
        for i in range(0, len(data_packets), 3):
            group = data_packets[i : i + 3]
            _header_text, blob = chunks[i // 3]
            expected_tail = b"#\x00" + blob
            for raw in group:
                self.assertTrue(
                    raw.endswith(expected_tail),
                    "0xC0 载荷必须恰好是 头#\\0 + blob —— 不许带尾随 NUL"
                    "（原版按实际载荷长 memcpy，多 1 字节会越界踩坏堆）",
                )
            parsed = [pkt.Packet.from_bytes(raw) for raw in group]
            assert all(p is not None for p in parsed)
            for p in parsed:
                assert p is not None
                self.assertEqual(p.command_id & 0xFF, int(Command.SENDIMAGE))
                self.assertEqual(parse_feiq_version(p.version)["flag"], 262272)
            self.assertEqual(
                len({p.packet_no for p in parsed}), 1,
                "同一块重复发送必须复用同一个 packet_no",
            )
            self.assertEqual(len(set(group)), 1, "重复发送的必须是同一个报文")
            per_block_first.append(parsed[0].packet_no)
        self.assertEqual(
            len(set(per_block_first)), len(per_block_first),
            "不同的块要用不同的 packet_no",
        )

    def test_header_offset_math_on_real_sample(self) -> None:
        """真机样本：最后一块的 偏移 + 长度 必须正好等于总长。"""
        from linx.protocol.inline_image import ImageHeader

        last = ImageHeader.parse("1fea7b37|328907|328704|643|643|203|0|2|0|00000000#")
        assert last is not None
        self.assertEqual(last.offset + last.chunk_size, last.total)


class TestSelfLoopFilter(unittest.TestCase):
    def test_own_broadcast_is_ignored(self) -> None:
        """自己发出的广播被自己收到时不应把自己加进好友列表。"""
        port = free_udp_port()
        svc = LinxService("Me", host_name="host-me", port=port)
        svc.start()
        try:
            entry = pkt.build(
                Command.BR_ENTRY,
                sender_name="Me",
                sender_host="host-me",
                extra=svc._build_entry_extra(0),
            )
            svc.transport.send(entry.to_bytes(), "127.0.0.1", port)
            time.sleep(0.5)
            self.assertEqual(svc.online_peers(), [], "把自己当成了好友")
        finally:
            svc.stop()


class TestOptionFlags(unittest.TestCase):
    def test_sendcheck_present_on_ack_request(self) -> None:
        """验证线上的字节里真的带上了 SENDCHECKOPT —— 不能只信内存里的对象。"""
        captured: list[bytes] = []
        port = free_udp_port()
        svc = LinxService("A", host_name="ha", port=port)
        svc.start()
        try:
            def spy(data, target, port_=None):
                captured.append(data)
                return True  # 只抓出站字节，不真正发到网络（避免打进本机 2425 上正在运行的客户端）

            svc.transport.send = spy  # type: ignore[assignment]
            svc.send_text(Peer(ip="127.0.0.1", name="X"), "hi", need_ack=True)
            self.assertTrue(captured)
            parsed = pkt.Packet.from_bytes(captured[0])
            assert parsed is not None
            self.assertTrue(parsed.option_flags & int(Option.SENDCHECKOPT))
        finally:
            svc.stop()

    def test_unknown_command_with_sendcheckopt_is_acked(self) -> None:
        """★ 回归（§2.22）：**任何**带 SENDCHECKOPT 的报文都要回 RECVMSG，
        哪怕命令号我们不认识。

        实测：向虚机飞秋发一次窗口抖动，它回三条 ——
        ``0x1D8``(=``0xD8``|SENDCHECKOPT) + ``0xD2`` + ``0x77``(OPEN_YOU)。
        回执逻辑原先只写在 ``_handle_sendmsg`` 里，于是 ``0x1D8`` 落到
        "暂未处理"分支、**永远等不到回执**，违反协议铁律 #2。
        这里用一个**故意不认识**的命令号 + SENDCHECKOPT 把它钉住。
        """
        captured: list[bytes] = []
        port = free_udp_port()
        svc = LinxService("A", host_name="ha", port=port)
        svc.start()
        try:
            def spy(data, target, port_=None):
                captured.append(data)
                return True  # 只抓出站字节，不真正发到网络（避免打进本机 2425 上正在运行的客户端）

            svc.transport.send = spy  # type: ignore[assignment]

            # 0x1D8 = 0xD8 | SENDCHECKOPT —— 照抄真机上抓到的那条报文
            weird = pkt.Packet(
                packet_no=1792097651,
                command=0x000001D8,
                sender_name="haha",
                sender_host="DESKTOP-SG7APHV",
                extra="0",
            ).to_bytes(DEFAULT_ENCODING)
            svc._on_datagram(weird, ("127.0.0.1", svc._port))  # noqa: SLF001

            self.assertTrue(captured, "未知命令带 SENDCHECKOPT 时必须回执")
            ack = pkt.Packet.from_bytes(captured[0])
            assert ack is not None
            self.assertEqual(ack.command_id, int(Command.RECVMSG))
            self.assertEqual(ack.extra_scalar, "1792097651",
                             "回执必须带上原报文的报文号")
        finally:
            svc.stop()

    def test_default_outbound_is_gbk_without_utf8_flag(self) -> None:
        """默认出站必须是 GBK 且**不带** UTF8OPT。

        这是与飞秋互通的关键回归点：原版飞秋用 ``wsprintfA`` 拼报文，
        全程走本地代码页（中文 Windows = GBK），并且它发来的报文里
        从不带 UTF8OPT。我们若一边声称 UTF-8、一边发 UTF-8 字节，
        它按 GBK 解读，好友列表和聊天正文就全是乱码。
        """
        captured: list[bytes] = []
        port = free_udp_port()
        svc = LinxService("邻讯", host_name="ha", port=port)
        svc.start()
        try:
            def spy(data, target, port_=None):
                captured.append(data)
                return True  # 只抓出站字节，不真正发到网络（避免打进本机 2425 上正在运行的客户端）

            svc.transport.send = spy  # type: ignore[assignment]
            svc.send_text(Peer(ip="127.0.0.1", name="X"), "你好", need_ack=True)
            self.assertTrue(captured)
            raw = captured[0]

            parsed = pkt.Packet.from_bytes(raw)
            assert parsed is not None
            self.assertFalse(
                parsed.option_flags & int(Option.UTF8OPT),
                "没声明 UTF-8 的对端不该收到 UTF8OPT",
            )
            # 线上字节要能被 GBK 解出原文，而不是被 UTF-8 解出乱码
            self.assertIn("你好", raw.decode(LEGACY_ENCODING))
        finally:
            svc.stop()

    def test_peer_declaring_utf8_switches_encoding(self) -> None:
        """对端声明 UTF-8 能力后，我们改用 UTF-8 并带上 UTF8OPT。"""
        captured: list[bytes] = []
        port = free_udp_port()
        svc = LinxService("A", host_name="ha", port=port)
        svc.start()
        try:
            def spy(data, target, port_=None):
                captured.append(data)
                return True  # 只抓出站字节，不真正发到网络（避免打进本机 2425 上正在运行的客户端）

            # 伪造一条来自 127.0.0.1、带 CAPUTF8OPT 的报文，触发能力登记
            hello = pkt.build(
                Command.BR_ENTRY,
                sender_name="张三",
                sender_host="hb",
                options=int(Option.CAPUTF8OPT),
                packet_no=1,
            )
            svc._on_datagram(hello.to_bytes(DEFAULT_ENCODING), ("127.0.0.1", svc._port))
            self.assertIn("127.0.0.1", svc._utf8_peers)

            svc.transport.send = spy  # type: ignore[assignment]
            svc.send_text(Peer(ip="127.0.0.1", name="张三"), "你好", need_ack=True)
            self.assertTrue(captured)
            parsed = pkt.Packet.from_bytes(captured[0])
            assert parsed is not None
            self.assertTrue(parsed.option_flags & int(Option.UTF8OPT))
            # 声明是 UTF-8，字节就必须真的是 UTF-8
            self.assertIn("你好", captured[0].decode("utf-8"))
        finally:
            svc.stop()


class TestChunkPayloadSplit(unittest.TestCase):
    """§2.35：分块图的分隔符必须**宽容**解析。

    原版是 ``<头部>#\x00<载荷>``；但真机上遇到过 ``#`` 后多/少一个 NUL
    的变体。以前严格要求 ``#\x00``，不符就**静默丢弃整块** —— 用户只看到
    占位消息、永远等不到图，日志里也没有任何线索。
    """

    def test_split_variants(self) -> None:
        from linx.net.service import _split_chunk_payload

        for payload in (b"#\x00JPEGDATA", b"#JPEGDATA", b"#\x00\x00JPEGDATA",
                        b"#\r\nJPEGDATA"):
            head, ok, rest = _split_chunk_payload(b"HEAD" + payload)
            self.assertTrue(ok, payload)
            self.assertEqual(head, b"HEAD")
            self.assertTrue(rest.startswith(b"JPEG"), f"{payload} -> {rest!r}")

    def test_no_separator_is_rejected(self) -> None:
        from linx.net.service import _split_chunk_payload

        _head, ok, _rest = _split_chunk_payload(b"NOSEPARATOR")
        self.assertFalse(ok)

    def test_take_payload_when_chunk_starts_with_nul(self) -> None:
        """§2.38：载荷首字节是 0x00 时不能被当分隔符吃掉。

        用户日志实证："载荷不足：要 512 字节，只有 511" —— 分隔符 NUL 与载荷
        首字节连在一起，"跳过所有 NUL"就多吃了一个字节，这块永远补不上。
        """
        from linx.net.service import _take_chunk_payload

        blob = b"\x00" + bytes(range(255)) + bytes(range(256))  # 恰 512，首字节 0x00
        self.assertEqual(len(blob), 512)
        raw = b"HEADER#" + b"\x00" + blob + b"\x00"
        self.assertEqual(_take_chunk_payload(raw, 512), blob)

    def test_take_payload_variants(self) -> None:
        from linx.net.service import _take_chunk_payload

        blob = bytes(((i * 7) + 1) % 256 for i in range(512))  # 首字节 0x01
        cases = [
            b"HEAD#" + b"\x00" + blob + b"\x00",      # 标准：1 个分隔符 + 尾 NUL
            b"HEAD#" + b"\x00\x00" + blob + b"\x00",  # 多一个 NUL
            b"HEAD#" + blob,                          # 前后都没有 NUL
        ]
        for raw in cases:
            self.assertEqual(_take_chunk_payload(raw, 512), blob, raw[:12])

    def test_ambiguous_single_nul_is_resolved_by_hint(self) -> None:
        """``#`` 后只有 1 个 NUL 时，单包分不清"缺分隔符"还是"缺尾 NUL"。

        所以设计上靠**首块的图片魔数**定出 skip，后续块用 ``skip_hint`` 沿用
        （见 :func:`_infer_chunk_skip`）。这条把两个方向都钉住。
        """
        from linx.net.service import _infer_chunk_skip, _take_chunk_payload

        blob = bytes(((i * 7) + 1) % 256 for i in range(512))
        standard = b"HEAD#" + b"\x00" + blob        # 有分隔符、无尾 NUL（skip=1）
        no_sep = b"HEAD#" + blob + b"\x00"          # 无分隔符、有尾 NUL（skip=0）
        self.assertEqual(_take_chunk_payload(standard, 512, skip_hint=1), blob)
        self.assertEqual(_take_chunk_payload(no_sep, 512, skip_hint=0), blob)

        # 首块（offset=0）用 JPEG 魔数自动判定，不需要外部 hint
        jpeg = b"\xff\xd8\xff\xe0" + bytes(508)
        for raw, expected in (
            (b"HEAD#" + b"\x00" + jpeg + b"\x00", 1),
            (b"HEAD#" + jpeg + b"\x00", 0),
        ):
            self.assertEqual(_infer_chunk_skip(raw, 512), expected)
            self.assertEqual(_take_chunk_payload(raw, 512, offset=0), jpeg)

    def test_take_payload_uses_image_magic_to_disambiguate(self) -> None:
        """歧义时用首块的图片魔数裁决（0x00 开头那些块不许错位）。"""
        from linx.net.service import _take_chunk_payload

        blob = b"\xff\xd8\xff\xe0" + bytes(508)
        raw = b"HEAD#" + b"\x00" + blob + b"\x00"
        got = _take_chunk_payload(raw, 512, offset=0)
        self.assertEqual(got, blob)
        self.assertTrue(got.startswith(b"\xff\xd8\xff"))

    def test_take_payload_short_returns_what_it_has(self) -> None:
        from linx.net.service import _take_chunk_payload

        raw = b"HEAD#" + b"\x00" + b"12345"
        self.assertEqual(_take_chunk_payload(raw, 512, skip_hint=1), b"12345")
        self.assertEqual(_take_chunk_payload(b"NOHASH", 512), b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestSameHostPeers(unittest.TestCase):
    """同一台机器上跑两个客户端（主机名相同、都在 127.0.0.1）。

    这不是假想场景 —— "本客户端与原版飞秋同机联调"就长这样：两者主机名
    必然相同、IP 都是回环或同一张网卡。

    早期版本靠「来自本机地址 + 主机名相同」判定"这是自己的回声"，会把
    真实对端一起丢掉，症状是"同机的飞秋永远发现不了"。现在改为按
    **报文指纹**（报文号 + 命令字段 + 发送者名）判定，下面两条分别锁住
    "不误杀对端"和"仍能过滤自己"。
    """

    HOST = "same-host-machine"

    def test_two_services_with_same_host_name_can_handshake(self) -> None:
        port_a, port_b = free_udp_port(), free_udp_port()
        a = LinxService("Alice", host_name=self.HOST, port=port_a)
        b = LinxService("Bob", host_name=self.HOST, port=port_b)
        try:
            a.start()
            b.start()

            entry = pkt.build(
                Command.BR_ENTRY, sender_name="Alice", sender_host=self.HOST
            )
            a.transport.send(entry.to_bytes(), "127.0.0.1", port_b)

            self.assertTrue(
                wait_for(lambda: "127.0.0.1" in a.peers and "127.0.0.1" in b.peers),
                "同主机名的两个实例未能互相发现 —— 自我过滤误杀了真实对端",
            )
            self.assertEqual(a.peers["127.0.0.1"].name, "Bob")
            self.assertEqual(b.peers["127.0.0.1"].name, "Alice")
        finally:
            a.stop()
            b.stop()

    def test_own_packet_echo_is_filtered_even_with_other_name(self) -> None:
        """自己发出的报文被回环回来必须丢掉。

        这里刻意把发送者名换成别的 —— "身份完全一致"那条兜底判据不成立，
        只有报文指纹能识别出来，因此这条用例精确地锁住了指纹机制。
        """
        port_a = free_udp_port()
        a = LinxService("Alice", host_name=self.HOST, port=port_a)
        try:
            a.start()
            echo = a._build(
                Command.BR_ENTRY, sender_name="别的名字", sender_host="别的机器"
            )
            # 模拟本机广播被网络栈回环回自己
            a.transport.send(echo.to_bytes(), "127.0.0.1", port_a)
            time.sleep(0.4)
            self.assertNotIn("127.0.0.1", a.peers, "自己的回声没被过滤掉")
        finally:
            a.stop()

    def test_own_broadcast_echo_is_filtered(self) -> None:
        """本机广播会回环给自己，必须被丢掉 —— 不能把自己加成好友。

        这比上一条更贴近真实：真实场景就是广播上线。Windows 上发往
        ``255.255.255.255:<本端端口>`` 的广播一定会回环到本进程，
        且回环报文的源地址是**某个本机网卡地址**（不是发送时指定的地址），
        所以"来自本机 IP ⇒ 我的回声"这种推断会顺带误杀同机的真实对端。
        """
        port_a = free_udp_port()
        a = LinxService("Alice", host_name=self.HOST, port=port_a)
        try:
            a.start()
            before = a.transport.stats["recv"]
            # 测试里服务默认静默（§2.230），refresh() 不再向真实局域网广播；
            # 构造一条自己的上线报文，只单播回本机端口，等价于"广播回环"。
            own = a._build(
                Command.BR_ENTRY, sender_name="Alice", sender_host=self.HOST
            )
            a.transport.send(a._wire(own), "127.0.0.1", a._port)
            self.assertTrue(
                wait_for(lambda: a.transport.stats["recv"] > before, timeout=3.0),
                "没收到自己的广播回环 —— 本机行为与预期不符，用例前提不成立",
            )
            time.sleep(0.3)  # 给过滤后的残余处理留点时间
            self.assertEqual(
                dict(a.peers), {}, "自己的广播把自己加成了好友（自我过滤失效）"
            )
        finally:
            a.stop()

    def test_nul_terminated_recvmsg_marks_ack(self) -> None:
        """飞秋回的 RECVMSG 附加段带尾随 NUL，必须仍能标记为已送达。

        真机原样：``...:33:1791725057\\x00``。早期用 ``extra.strip()``
        解析，而 strip 不去 NUL，``int()`` 直接抛异常，回执被静默丢弃，
        表现为消息永远停在"已发送"。
        """
        port_a, port_b = free_udp_port(), free_udp_port()
        a = LinxService("Alice", host_name=self.HOST, port=port_a)
        b = LinxService("Bob", host_name=self.HOST, port=port_b)
        try:
            a.start()
            b.start()

            peer = Peer(ip="127.0.0.1", name="Bob", host=self.HOST)
            msg = a.send_text(peer, "你好", need_ack=True)
            self.assertEqual(msg.state, MessageState.SENT)

            # 伪造一条"飞秋风格"的回执：命令 0x21，附加段带 \x00
            ack = pkt.build(
                Command.RECVMSG,
                sender_name="Bob",
                sender_host=self.HOST,
                extra=f"{msg.packet_no}\x00",
            )
            b.transport.send(ack.to_bytes(), "127.0.0.1", port_a)

            self.assertTrue(
                wait_for(lambda: msg.state == MessageState.ACKED),
                f"带 NUL 的回执未被识别，消息仍停在 {msg.state.name}",
            )
        finally:
            a.stop()
            b.stop()


class TestNulTerminatedExtras(unittest.TestCase):
    """附加段尾随 NUL 的解析 —— 这是与真机互通后才暴露的一类问题。"""

    def test_extra_scalar_strips_nul(self) -> None:
        p = pkt.build(
            Command.RECVMSG, sender_name="a", sender_host="h", extra="123\x00"
        )
        self.assertEqual(p.extra_scalar, "123")
        self.assertEqual(int(p.extra_scalar), 123)

    def test_extra_scalar_keeps_inner_segments_apart(self) -> None:
        """只取第一段，不能把后两段拼进来。"""
        p = pkt.build(
            Command.SENDMSG, sender_name="a", sender_host="h",
            extra="正文\x00附件\x00扩展",
        )
        self.assertEqual(p.extra_scalar, "正文")

    def test_file_request_tolerates_trailing_nul(self) -> None:
        """文件协商同样受影响：``<报文号>:<文件号>`` 末尾带 NUL 也要能解析。"""
        self.assertEqual(
            LinxService._parse_file_request("1791725057:1f\x00"),
            (1791725057, 0x1F, 0),
        )

    def test_file_request_rejects_garbage(self) -> None:
        for bad in ("", "onlyone", "abc:1", "1:zz"):
            with self.subTest(bad=bad):
                self.assertIsNone(LinxService._parse_file_request(bad))


class TestAnyPacketKeepsPeerAlive(unittest.TestCase):
    """§2.28：任何来自对端的报文都应刷新它的 ``last_seen``。

    过去只有 BR_ENTRY/ANSENTRY/SENDMSG 会 touch —— 回执、正在输入、
    0xC1 这些高频报文统统不算数，一个安安静静挂着的原版飞秋会在
    ``stale_timeout`` 后被误判成离线（它明明只是没说话）。
    """

    def _make_service(self) -> LinxService:
        port = free_udp_port()
        svc = LinxService("Me", host_name="host-me", port=port)
        svc.start()
        return svc

    def _inject(self, svc: LinxService, command, **kw) -> None:
        """从"另一个 UDP 端口"向服务注入一条报文（源 = 127.0.0.1）。"""
        import socket

        packet = pkt.build(command, sender_name="Peer", sender_host="host-peer", **kw)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(packet.to_bytes(), ("127.0.0.1", svc._port))
        # 给接收线程一点时间
        for _ in range(50):
            if not svc.peers or time.time() - _last_seen_of(svc) < 90:
                break
            time.sleep(0.02)

    def test_receipt_packet_refreshes_last_seen(self) -> None:
        """回执（RECVMSG）这种"不进业务"的报文也必须算"对端还活着"。"""
        svc = self._make_service()
        try:
            peer = Peer(ip="127.0.0.1", name="Peer", host="host-peer")
            svc.peers["127.0.0.1"] = peer
            peer.touch()
            peer.last_seen -= 100  # 制造"已经 100 秒没出声"的状态

            self._inject(svc, Command.RECVMSG, extra="1")
            age = time.time() - _last_seen_of(svc)
            self.assertLess(age, 5, f"回执到达后 last_seen 应该刚刷新（实际 {age:.0f}s 前）")
        finally:
            svc.stop()

    def test_typing_packet_refreshes_last_seen(self) -> None:
        """「正在输入」(0x79) 同理。"""
        svc = self._make_service()
        try:
            peer = Peer(ip="127.0.0.1", name="Peer", host="host-peer")
            svc.peers["127.0.0.1"] = peer
            peer.touch()
            peer.last_seen -= 100

            self._inject(svc, Command.SENDINPUTING)
            age = time.time() - _last_seen_of(svc)
            self.assertLess(age, 5)
        finally:
            svc.stop()


def _last_seen_of(svc: LinxService) -> float:
    peer = svc.peers.get("127.0.0.1")
    return peer.last_seen if peer is not None else 0.0
