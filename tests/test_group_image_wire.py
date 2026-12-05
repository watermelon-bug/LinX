# -*- coding: utf-8 -*-
"""1.9.17/1.9.18（§2.157、§2.158）群聊内嵌图片互通回归 —— 双向、协议层判据。

用户实测的三个现象（同一个根，v161/v162 日志 + 两张截图）：

* 复刻版往群里发截图，原版群窗**看不到**，反倒收到单聊信息；
* 原版往群里发截图，复刻版群窗显示 `` /~#>0e44fe72<B~`` 乱码；
* 同时又弹出一个单聊窗。

真因不是 UI：群图 = 群通道 ``0x400023`` 的一条**占位标记文本** +
单播 ``SENDIMAGE 0xC0`` 分块。复刻版既没把占位标记认出来，也没在
发图时把它发成原版认得的形状。

★ 收发两侧**不对称**，别混为一谈（v163/v164 真机实测）：

* **收**原版群图：v163 日志 23:13:35 只有组播占位 + 0xC0 分块，没有
  "预告了一张图片"（即没有单播 ``SENDMSG`` 占位）；而且群占位里的编号
  与分块头传输号未必相等，所以必须留 tid 之外的兜底。
* **发**给原版：v163「只发组播占位 + 0xC0 分块」⇒ 原版画一枚绿色小
  图片图标、不画本体，但**不崩**。v164 为了画图补了一条单播 ``SENDMSG``
  占位 ⇒ 原版发 ``OPEN_YOU(0x77)`` 后**直接闪退**（§2.159 真机）。
  所以 1.9.19 起**禁止**在群图里发单播 ``SENDMSG`` 占位。

⚠️ 教训：1.9.17 把"收侧没有单播占位"误推成"发侧也不用发"；
1.9.18 又反过来把"原版画不出图"误推成"发侧必须补单播占位"，
两次都是**拿推论当观测**，各换来一次真机故障。判据只断言报文事实。

跑法（tests/ 没有 __init__.py，必须显式列模块名）：

    python -m unittest tests.test_group_image_wire -q
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_grpimg_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import (  # noqa: E402
    Direction, Message, MessageKind, MessageState,
)
from linx.protocol import group_message as gmsg, lzw_image  # noqa: E402
from linx.protocol.constants import Command, Option  # noqa: E402
from linx.protocol.inline_image import (  # noqa: E402
    ImageAssembler, ImageHeader, make_marker, split_marker,
)
from linx.ui.message_view import group_head_html  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_MAC = "00155D011101"
_JPEG_MAGIC = b"\xff\xd8\xff"
PEER_IP = "172.19.118.198"
TID = "0e44fe72"


class TestGroupImageWire(unittest.TestCase):
    def setUp(self) -> None:
        self.app = LinxApp()
        self.app.settings.chat_groups = [
            {"id": "g1", "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        self.app.engine._groups = None
        # normalize() 会重算 wire_gid，构包必须用规范化后的真值
        self.wire_gid = self.app.engine.groups()[0]["wire_gid"]
        self.engine = self.app.engine
        self.service = self.engine.service
        self.session = groups_mod.group_session_id("g1")
        self.multicast: list[bytes] = []
        self.unicast: list[tuple[str, bytes]] = []
        self.service.transport.send_multicast = (
            lambda data, addr: self.multicast.append(data) or True
        )
        self.service._send_to = (
            lambda ip, data: self.unicast.append((ip, data)) or True
        )

    def sent_chunks(self) -> list[bytes]:
        """本次发出的 ``0xC0`` 分块，**按块序号去重**。

        默认出口是 `both`（单播 + 组播各一份），同一块会出现两次；
        这里的语义是"一共有哪些块"，所以按头里的块序号去重。
        """
        out: list[bytes] = []
        seen: set[bytes] = set()
        every = list(self.multicast) + [d for _ip, d in self.unicast]
        for data in every:
            head = data.split(b":", 5)
            if len(head) <= 4 or int(head[4]) & 0xFF != int(Command.SENDIMAGE):
                continue
            idx = head[5].split(b"|")[4]
            if idx in seen:
                continue
            seen.add(idx)
            out.append(data)
        return out

    def _placeholder(self) -> bytes:
        """原版群图那条群通道占位报文（真实形状，25 条抓包样本）。"""
        return gmsg.build_datagram(
            "haha", "DESKTOP-SG7APHV", PEER_MAC, self.wire_gid,
            30_000_000, " " + make_marker(TID),
        )

    def _last_group_message(self):
        return self.engine.conversation(self.session).messages[-1]

    # ---------------------------------------------------------------- 收

    def test_placeholder_is_stripped_instead_of_showing_garbage(self) -> None:
        """群文本里的 ``/~#>tid<B~`` 不许显示成乱码，且要标成图片消息。"""
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        msg = self._last_group_message()
        self.assertNotIn("/~#>", msg.text)
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertEqual(msg.direction, Direction.IN)

    def test_placeholder_registers_the_image_slot(self) -> None:
        """占位消息要登记传输号，供随后到达的 0xC0 分块回查。"""
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        self.assertIn(TID, self.service._group_image_slots)  # noqa: SLF001
        self.assertIs(
            self.service._group_image_slots[TID],  # noqa: SLF001
            self._last_group_message(),
        )

    def test_chunk_attaches_to_group_message_not_private_chat(self) -> None:
        """0xC0 收齐 ⇒ 图挂到群消息，**不许**新建单聊消息。"""
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        before = len(self.engine.conversation(PEER_IP).messages)
        self.engine._on_inline_image_data(  # noqa: SLF001
            PEER_IP, b"\xff\xd8\xff\xe0fake-jpeg", TID, None
        )
        self.assertEqual(len(self.engine.conversation(PEER_IP).messages), before)
        msg = self._last_group_message()
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertTrue(msg.attachments, "图没挂到群消息上")
        self.assertNotIn(TID, self.service._group_image_slots)  # noqa: SLF001

    def test_group_chunk_uses_the_native_group_envelope(self) -> None:
        """★★ 1.9.47（§2.200）：群图分块必须和原版自己发的**逐字节同形**。

        原版原件（``_ref/cap_grpimg_v166/000010.bin``，636 字节）：

        ``1_lbt6_0#262272#00155D011101#0#0#0#4000#9:<pkt>:haha:<host>:6291648:``
        ``<头>#\x00`` + 512 字节载荷 —— **群封套、能力段 262272、尾部没有 NUL**。

        我们以前发的是单聊封套（``ver:pktno:nick:host:cmd:``、能力段 ``128``）
        并且尾部多一个 ``\x00``。真机现象就是：原版把占位认成图片
        （一行消息 + 一枚绿色小图标），分块一个都不归位。
        """
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "s.png")
        QImage(20, 20, QImage.Format_RGB32).save(png)
        self.app.send_group_image("g1", png)
        chunks = self.sent_chunks()
        self.assertTrue(chunks, "一个分块都没发出去")
        data = chunks[0]
        self.assertTrue(
            data.startswith(b"1_lbt6_0#262272#"),
            f"封套不是群封套/能力段不是 262272：{data[:40]!r}",
        )
        self.assertIn(b"#0#0#0#4000#9:", data[:48], "封套第 6 段（密文长度）不是 0")
        rest = data.split(b":", 5)[5]
        head, _sep, body = rest.partition(b"#")
        self.assertTrue(body.startswith(b"\x00"), "头后面缺分隔 NUL")
        blob = body[1:]
        declared = int(head.decode("ascii").split("|")[5])
        self.assertEqual(
            len(blob), declared,
            f"载荷 {len(blob)} 字节 ≠ 头里声明的 {declared}（尾部多送了字节）",
        )

    def test_group_image_head_keeps_the_chat_link(self) -> None:
        """群图片消息头仍要有原版那颗蓝色「对话」链接。"""
        msg = Message(
            peer_ip=self.session,
            peer_name="ttt",
            text="haha: ",
            note=groups_mod.group_wire_sender(
                "DESKTOP-SG7APHV", "haha", PEER_MAC, PEER_IP
            ),
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
        )
        html = group_head_html(msg, "ttt", get_palette("fluent"), "我")
        self.assertIn("对话", html)
        # ★ 1.9.72（§2.226）：原版群消息头是「名字(MAC对话) 时间」，不含机器名
        self.assertIn("haha(", html)
        self.assertNotIn("DESKTOP-SG7APHV", html, "发言人串不该带机器名")

    # ---------------------------------------------------------------- 发

    def test_outgoing_group_image_has_the_native_wire_shape(self) -> None:
        """发出去只有两段：0x400023 组播占位 + 0xC0 分块，**没有单播 SENDMSG**。

        ★ 1.9.19（§2.159）：v164 曾按"补图片槽位"的推论加了单播
        ``SENDMSG`` 占位，真机把原版飞秋打崩（OPEN_YOU 后闪退）。
        v163 这个形状虽然只画图标，但**已验证不会崩**，先守住它。
        """
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "s.png")
        QImage(20, 20, QImage.Format_RGB32).save(png)
        n, reached = self.app.send_group_image("g1", png)
        self.assertEqual(n, 1)
        self.assertEqual(reached, [PEER_IP])

        # ★ 1.9.48（§2.201）：分块默认**两条出口都发**（单播 + 组播），
        #   所以组播里是 [占位] + N 块；占位必须仍然是**第一条**。
        self.assertGreaterEqual(len(self.multicast), 1, "没发群通道占位")
        parsed = gmsg.parse_datagram(self.multicast[0])
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.command, gmsg.CMD_GROUP_TEXT)
        tid, rest = split_marker(parsed.text)
        self.assertEqual(tid and len(tid), 8)
        self.assertFalse(rest.strip(), "占位消息正文除了标记不该有别的字")

        slot_cmds = int(Command.SENDMSG)
        # ★★ 这条是"原版不闪退"的硬判据，别再为了画图把它改回 1
        every = [d for d in self.multicast] + [d for _ip, d in self.unicast]
        slots = [d for d in every
                 if int(d.split(b":", 5)[4]) & 0xFF == slot_cmds]
        chunks = self.sent_chunks()
        self.assertEqual(slots, [], "群图发单播 SENDMSG 占位会把原版飞秋打崩")
        self.assertTrue(chunks, "没发 0xC0 分块")
        # 出口是 both ⇒ 同一块会发两份；这里数**原始数据报**，不按块去重
        raw_chunks = [
            d for d in every
            if int(d.split(b":", 5)[4]) & 0xFF == int(Command.SENDIMAGE)
        ]
        self.assertEqual(len(raw_chunks), len(every) - 1,
                         "除了那一条组播占位，不许夹带任何别的命令")
        self.assertNotIn(make_marker(tid).encode("ascii"), b"".join(chunks[:1]),
                         "分块载荷里不该混进占位标记")
        chunk_tids = {
            d.split(b":", 5)[5].split(b"|", 1)[0].decode("ascii", "replace")
            for d in chunks
        }
        self.assertEqual(chunk_tids, {tid}, "分块与占位必须用同一个传输号")

        # ★★ 1.9.21（§2.162）真机抓包原件的分块头形状，逐字段对齐。
        #   原件：1e781dc8|29294|0|58|1|512|0|1|0|872271e5#
        first_head = chunks[0].split(b":", 5)[5].partition(b"\x00")[0]
        fields = first_head.decode("ascii", "replace").rstrip("#").split("|")
        self.assertEqual(len(fields), 10, "分块头必须是 10 段")
        # ★★ 1.9.54（§2.208）：原版发**大图**群图时载荷是 JPEG、第 7~9 字段
        #   是 0|2|0（实测原件 `b6acde07|1264197|0|2470|1|512|0|2|0|872271e5`）；
        #   只有小图才用 LZW + 0|1|0。我们现在发 JPEG，所以是 0|2|0。
        self.assertEqual(fields[6:9], ["0", "2", "0"],
                         "JPEG 载荷必须是 0|2|0（原版大图实测）")
        self.assertEqual(fields[9], self.wire_gid.lower(),
                         "★ 第 10 字段必须是群 gid：原版靠它把分块挂到群消息")
        self.assertNotEqual(fields[9], "00000000",
                            "尾字段填 0 就是单聊形状，原版画不出群图")
        self.assertTrue(
            all(int(d.split(b":", 5)[4]) & int(Option.ENCRYPTOPT)
                for d in chunks),
            "原版群图命令字段 0x006000C0 带 ENCRYPTOPT",
        )
        self.assertEqual(len(chunks), int(fields[3]),
                         "原版每块只发 1 遍，不许 3 遍瞬间连发")

    def test_group_chunk_channel_switch(self) -> None:
        """★ 1.9.48（§2.201）：`LINX_GRPIMG_CH` 能把分块出口切成单播/组播/两条。

        为什么要这个开关：原版对**群图分块**一条 `0xC1` 都不回（单聊分块会回），
        说明它压根没进图片分支。最可能是"只认组播通道上的 `0x6000C0`"，
        但我们没有抓包能证到目的地址 ⇒ **不赌**：默认两条都发，真机哪条生效
        再摘掉另一条。这里钉住三条分支都真的生效。
        """
        import os as _os
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "c.png")
        QImage(20, 20, QImage.Format_RGB32).save(png)
        old = _os.environ.get("LINX_GRPIMG_CH")
        try:
            for value, want_uni, want_mcast in (
                ("uni", True, False), ("mcast", False, True), ("both", True, True),
            ):
                _os.environ["LINX_GRPIMG_CH"] = value
                self.multicast.clear()
                self.unicast.clear()
                self.app.send_group_image("g1", png)
                chunks_uni = [d for _ip, d in self.unicast]
                # 组播里第一条是占位（0x400023），其余是分块
                mcast_chunks = [
                    d for d in self.multicast[1:]
                ] if self.multicast else []
                self.assertEqual(
                    bool(chunks_uni), want_uni, f"{value}: 单播出口判断错"
                )
                self.assertEqual(
                    bool(mcast_chunks), want_mcast, f"{value}: 组播出口判断错"
                )
                self.assertEqual(len(self.multicast[:1]), 1, f"{value}: 占位该发一条")
        finally:
            if old is None:
                _os.environ.pop("LINX_GRPIMG_CH", None)
            else:
                _os.environ["LINX_GRPIMG_CH"] = old

    def test_group_payload_is_not_padded(self) -> None:
        """★★ 1.9.55（§2.209）：**不补尾**，最后一块可以和原版一样是短的。

        1.9.52 曾把载荷补齐到 512 整数倍（赌"对端按整块拷贝会越界"），
        1.9.54 那次 519 块本来就是整数倍，照样崩 ⇒ 推论作废。
        原版自己发的群图 `1264197 % 512 = 197`，最后一块就是短的，
        所以这里断言"块数 = ceil(total/512)"、且**允许**最后一块不满。
        """
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "p.png")
        img = QImage(97, 61, QImage.Format_RGB32)
        img.fill(0xFF224466)
        img.save(png)
        self.app.send_group_image("g1", png)
        chunks = self.sent_chunks()
        self.assertTrue(chunks, "没发分块")
        heads = [
            d.split(b":", 5)[5].partition(b"#")[0].decode("ascii")
            for d in chunks
        ]
        fields = [h.split("|") for h in heads]
        total = int(fields[0][1])
        nchunks = int(fields[0][3])
        self.assertEqual(nchunks, (total + 511) // 512, "块数不等于 ceil(total/512)")
        lens = [int(f[5]) for f in fields]
        self.assertEqual(sum(lens), total, "各块长度之和必须等于总字节数")
        # 允许最后一块是短的（与原版一致）；这里只在 total 不是 512 倍数时才检查
        if total % 512:
            self.assertLess(lens[-1], 512, "最后一块本该是短的（不补尾）")

    def test_private_chat_shape_unchanged_and_header_roundtrip_faithful(self) -> None:
        """单聊形状一字不改；parse→format 不许把对端原始字段洗成本版常量。"""
        from linx.protocol.inline_image import (
            CONST_FIELDS, CONST_TAIL, GROUP_CONST_FIELDS,
            split_group_image, split_image,
        )

        blob = b"x" * 600
        priv = split_image(blob, transfer_id="aabbccdd")
        pf = priv[0][0].rstrip("#").split("|")
        self.assertEqual(pf[6:9], list(CONST_FIELDS))
        self.assertEqual(pf[9], CONST_TAIL)

        grp = split_group_image(blob, "aabbccdd", "872271E5")
        gf = grp[0][0].rstrip("#").split("|")
        self.assertEqual(gf[6:9], list(GROUP_CONST_FIELDS))
        self.assertEqual(gf[9], "872271e5", "gid 要规范化成小写")

        # 把抓到的原版原件解析后重新发出去，0|1|0 和 gid 都必须原样保留
        orig = "1e781dc8|29294|0|58|1|512|0|1|0|872271e5#"
        parsed = ImageHeader.parse(orig)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.format(), orig,
                         "format() 用全局常量会把原版形状洗掉")
        # 非法 gid 不许把脏值发给对端
        bad = split_group_image(b"y", "aabbccdd", "not-a-gid")
        self.assertEqual(bad[0][0].rstrip("#").split("|")[9], CONST_TAIL)

    def test_outgoing_group_image_payload_is_jpeg_like_the_original(self) -> None:
        """★★ 1.9.54（§2.208）：群图载荷改成 **JPEG**，与**原版发大图时一致**。

        实测原件（`dist_v200/Linx/unknown_cmd/raw`，原版 2026-12-03 21:55 发的
        群图，2470 块）：首块 `...|1264197|0|2470|1|512|0|2|0|872271e5#`，
        载荷前 16 字节 `ff d8 ff e0 00 10 4a 46 49 46` = **JFIF**。
        而它发小图时才是 `LZW!` + `0|1|0`（§2.160 的 v165 样本）。

        我们一直只会发 LZW；而两次把原版打崩（c0000374）的都是 LZW 群图。
        这里只断言本地可观测事实：载荷是 JPEG、能解回原图尺寸。
        """
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "s.png")
        img = QImage(24, 16, QImage.Format_RGB32)
        img.fill(0xFF336699)
        img.save(png)
        n, _reached = self.app.send_group_image("g1", png)
        self.assertEqual(n, 1)

        assembler = ImageAssembler()
        full: bytes | None = None
        for data in self.sent_chunks():
            extra = data.split(b":", 5)[5]
            head, _sep, rest = extra.partition(b"\x00")
            header = ImageHeader.parse(head.decode("ascii", "replace"))
            self.assertIsNotNone(header, "分块头解不出来")
            blob = rest[: header.chunk_size]
            got = assembler.feed(PEER_IP, header, blob)
            if got is not None:
                full = got
        self.assertIsNotNone(full, "分块没收齐")
        assert full is not None
        self.assertEqual(full[:3], _JPEG_MAGIC, "群图载荷必须是 JPEG（原版大图实测）")
        decoded = QImage.fromData(full)
        self.assertFalse(decoded.isNull(), "拼回来的 JPEG 解不出图")
        self.assertEqual((decoded.width(), decoded.height()), (24, 16))

    def test_image_still_attaches_when_tid_does_not_match(self) -> None:
        """★ v163 真机：群占位与分块传输号对不上 ⇒ 群里只剩时间戳。

        兜底按"同一来源 IP 最近一条还没挂图的群图片消息"找落点，
        不能依赖 tid 相等；也不许因此新建单聊消息。
        """
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        group_msg = self._last_group_message()
        before = len(self.engine.conversation(PEER_IP).messages)
        # 故意用一个完全不同的传输号（v163 库 23:13:35 的现象）
        self.engine._on_inline_image_data(  # noqa: SLF001
            PEER_IP, b"\xff\xd8\xff\xe0fake", "272f41fb", None
        )
        self.assertEqual(len(self.engine.conversation(PEER_IP).messages), before,
                         "不许把群图挂成单聊消息")
        self.assertTrue(group_msg.attachments, "图没挂到群消息上")
        self.assertEqual(group_msg.kind, MessageKind.IMAGE)

    def test_chunk_attaches_when_unicast_source_ip_differs(self) -> None:
        """组播占位与 0xC0 分块来自同一台机器的不同网卡 ⇒ 仍要归群。

        多网卡 / Hyper-V 虚机里组播源地址常是另一张网卡；只按 IP 精确
        匹配会把这条兜底判成"没落点"，于是图又变成单聊消息。
        """
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        group_msg = self._last_group_message()
        other_ip = "172.24.28.89"
        before = len(self.engine.conversation(other_ip).messages)
        self.engine._on_inline_image_data(  # noqa: SLF001
            other_ip, b"\xff\xd8\xff\xe0fake", "272f41fb", None
        )
        self.assertEqual(len(self.engine.conversation(other_ip).messages), before)
        self.assertTrue(group_msg.attachments, "换个源 IP 图就丢了")

    def test_attached_image_is_written_back_to_history(self) -> None:
        """★ 图挂上后必须写回 ``linx.db``，否则关窗重开又只剩时间戳。

        ``emit("message")`` 只刷内存；占位消息入库时 ``attachments`` 是空的。
        1.9.18 补上 ``history.add_message(slot)``，与 ``_on_receive_done``
        回填下载图片路径同一口径。
        """
        self.app.settings.save_history = True
        self.service._on_group_datagram(self._placeholder(), (PEER_IP, 2425))
        group_msg = self._last_group_message()
        self.assertEqual(self._history_for(group_msg.uid)[0].attachments, [])
        self.engine._on_inline_image_data(  # noqa: SLF001
            PEER_IP, b"\xff\xd8\xff\xe0fake", TID, None
        )
        rows = self._history_for(group_msg.uid)
        self.assertEqual(len(rows), 1, "回写不能新增一条重复消息")
        self.assertTrue(rows[0].attachments, "库里还是空附件")
        self.assertEqual(rows[0].attachments[0].local_path,
                         group_msg.attachments[0].local_path)

    def _history_for(self, uid: str):
        """按 uid 取库里那条消息（History 只提供 recent_messages）。"""
        return [m for m in self.engine.history.recent_messages(self.session, 200)
                if m.uid == uid]

    def test_outgoing_group_image_is_recorded_in_the_group_session(self) -> None:
        """自己发的图要出现在群消息区（v162 点完发送群窗一片空白）。"""
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "s.png")
        QImage(20, 20, QImage.Format_RGB32).save(png)
        self.app.send_group_image("g1", png)
        msg = self._last_group_message()
        self.assertEqual(msg.direction, Direction.OUT)
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertTrue(msg.attachments)
        self.assertEqual(msg.attachments[0].local_path, os.path.abspath(png))

    def test_group_channel_failure_never_degrades_to_private_chat(self) -> None:
        """★ 群通道占位发不出去 ⇒ 明确判失败，**绝不**偷偷改道发单聊图。

        1.9.16 干过这种"贴心兜底"：组播失败就逐人 ``send_text`` /
        ``send_image``，结果用户在单聊窗收到群消息。这里把出口整个打桩
        成失败，断言一条单播都不许产生。
        """
        self.service.send_group_datagram = lambda *a, **k: False
        png = os.path.join(tempfile.mkdtemp(prefix="linx_t_"), "s.png")
        QImage(20, 20, QImage.Format_RGB32).save(png)
        n, reached = self.app.send_group_image("g1", png)
        self.assertEqual((n, reached), (0, []))
        self.assertEqual(self.multicast, [], "组播失败后不该有组播报文")
        self.assertEqual(self.unicast, [], "组播失败后不许白发分块 / 降级单聊")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
