# -*- coding: utf-8 -*-
"""「图片收不全」（§2.165）：回执策略 + 进度统计 + 明确提示 + 发送节流。

真机证据（``dist_v168/LinX/linx.log`` 2026-11-22 16:27）：

    16:27:01,891 预告了一张图片（传输号 67f812e6），等分块数据
    16:27:01,930 开始接收内嵌图片：76894 字节 / 151 块（传输号 67f812e6）
    （此后一句都没有 —— 没有"收齐"、没有"已保存"、没有"已挂到消息"）

同一条会话里 16:28:34 的第二张（60 块）0.1 秒就收齐了；库里 64 条图片消息
有 25 条没有附件 —— 也就是**图永远不会显示**，界面上只留一个时间戳。

**推论被真机否掉了两次**，别再往回改：

* 1.9.24 据 §2.25 老抓包认定「原版收不到回执就整轮重发」，于是改成
  「收齐才回」，想骗它补发缺块；
* 2026-11-22 18:47 真机日志打出「重复 0 次」—— 这张 137 块的图每块**只发了
  一遍**，之后再无补发。这版原版发送端根本不重传，``0xC1`` 不是"重传开关"。
  反过来 ``done`` 还可能把它"发一批等回执"的窗口卡死在 118/137。

真正的原因在**发送侧**：137 块 × ~550 字节 ≈ 75KB 一瞬间灌进来，Windows
默认 64KB 的 UDP 发送缓冲被打爆，后段 ``sendto`` 直接失败。佐证是原版发
**群图**是节流的（223 块跑 4.4 秒），群图从没这个毛病。

这里钉四件事：

1. 回执恢复**逐块**（与原版接收方对称；``LINX_IMG_ACK=done`` 只留作对照实验）；
2. 组装器能报出「收到几块 / 缺几块 / 缺口在哪」，且**不删半成品**（补发迟到还能拼上）；
3. 收不全的图会在聊天窗里留一条 ``kind=SYSTEM`` 的明确提示，不再是一条空白消息；
4. 我们**发**单聊图也按 ``IMAGE_PACE`` 留间隔，发不全要记日志说话。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_image_incomplete -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_imginc_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.model.message import (  # noqa: E402
    Direction, Message, MessageKind, MessageState,
)
from linx.model.peer import Peer  # noqa: E402
from linx.net import service as service_mod  # noqa: E402
from linx.net.service import LinxService  # noqa: E402
from linx.protocol.inline_image import (  # noqa: E402
    ImageAssembler, ImageHeader, split_image,
)

PEER_IP = "172.19.118.198"


def make_packet(header_text: str, blob: bytes):
    """按真实组帧造一个「附加段只有分块」的报文壳。

    ``_handle_image_chunk`` 只读 ``packet.raw``，所以不需要真的 Packet ——
    但**必须**照发送端的形状拼：``format()`` 自带结尾 ``#``，
    后面接一个 NUL 分隔符、载荷、再一个尾 NUL。
    """
    raw = (
        b"1_lbt6_0#1#00155D011101#0#0#0#4000#9:1700000000:haha:PC:192:"
        + header_text.encode("ascii") + b"\x00" + blob + b"\x00"
    )
    return SimpleNamespace(raw=raw)


class TestAssemblerProgress(unittest.TestCase):
    """组装器要能说清"差多少、差在哪"，而且不许把半成品扔掉。"""

    def setUp(self) -> None:
        self.assembler = ImageAssembler()
        self.payload = bytes(range(256)) * 8          # 2048 字节 → 4 块
        self.chunks = split_image(self.payload, "aaaa1111")

    def _feed(self, count: int) -> None:
        for header_text, blob in self.chunks[:count]:
            header = ImageHeader.parse(header_text)
            assert header is not None
            self.assembler.feed(PEER_IP, header, blob)

    def test_progress_reports_missing_blocks_and_gaps(self) -> None:
        self._feed(3)                                 # 4 块只喂 3 块
        prog = self.assembler.progress(PEER_IP, "aaaa1111")
        self.assertIsNotNone(prog)
        assert prog is not None
        self.assertEqual(prog.blocks, 3)
        self.assertEqual(prog.chunk_total, 4)
        self.assertEqual(prog.filled, 1536)
        self.assertEqual(prog.missing_blocks, 1)
        self.assertEqual(prog.gaps, [(1536, 2048)])
        self.assertIn("1536~2048", prog.describe_gaps())

    def test_stalled_reports_once_but_keeps_partial(self) -> None:
        self._feed(3)
        first = self.assembler.stalled(idle=0.0)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0][0], PEER_IP)
        self.assertEqual(first[0][1], "aaaa1111")
        # 同一单只报一次 —— 不然界面会被提示刷屏
        self.assertEqual(self.assembler.stalled(idle=0.0), [])
        # 但半成品必须还在：补发迟到要能拼上
        self.assertEqual(self.assembler.pending(), 1)

    def test_late_chunk_still_completes_after_report(self) -> None:
        self._feed(3)
        self.assembler.stalled(idle=0.0)               # 已经报过"收不全"
        header_text, blob = self.chunks[3]
        header = ImageHeader.parse(header_text)
        assert header is not None
        data = self.assembler.feed(PEER_IP, header, blob)
        self.assertEqual(data, self.payload, "补发的块到了却没拼成整图")
        self.assertEqual(self.assembler.pending(), 0)
        self.assertIsNone(self.assembler.progress(PEER_IP, "aaaa1111"))

    def test_stalled_ignores_fresh_transfer(self) -> None:
        self._feed(3)
        self.assertEqual(self.assembler.stalled(idle=60.0), [],
                         "刚收到块不到 60 秒，不该报收不全")

    def test_partial_table_is_bounded(self) -> None:
        """永远收不齐的图会一直留着，表不能无限涨。"""
        for i in range(200):
            header = ImageHeader(
                transfer_id=f"t{i:07d}", total=1024, offset=0,
                chunk_total=2, chunk_index=1, chunk_size=512,
            )
            self.assembler.feed(PEER_IP, header, b"\x01" * 512)
        self.assertLessEqual(self.assembler.pending(), 128)


class TestAckPolicy(unittest.TestCase):
    """回执：逐块回（与原版接收方一致）。

    1.9.24 曾试过「收齐才回」，2026-11-22 18:47 真机否掉：不回执时原版那张
    137 块的图**每块仍只发一遍**（「重复 0 次」），之后再无补发，缺的 19 块
    永远补不上 —— 这版原版发送端根本不重传，回执不是"重传开关"。反过来
    还可能把它"发一批等回执"的窗口卡死在 118/137。所以恢复逐块回执。
    """

    def setUp(self) -> None:
        self.svc = LinxService("我", host_name="PC", port=2425)
        self.acks: list[str] = []
        self.images: list[tuple[str, str]] = []
        self.svc._ack_image_chunk = lambda ip, tid: self.acks.append(tid)  # noqa: SLF001
        self.svc.on_inline_image_data = (  # type: ignore[assignment]
            lambda ip, data, tid, slot: self.images.append((tid, ""))
        )
        self.svc.log = lambda *a, **k: None  # type: ignore[assignment]

    def tearDown(self) -> None:
        try:
            self.svc.stop()
        except Exception:  # noqa: BLE001 - 没起来就别管
            pass

    def _feed_all(self, tid: str, total: int) -> list[str]:
        payload = bytes((i * 7) % 256 for i in range(total))
        return split_image(payload, tid)

    def test_default_is_ack_each_block(self) -> None:
        self.assertEqual(service_mod.IMAGE_ACK_MODE, "each",
                         "默认必须逐块回执，与对端对称")
        chunks = self._feed_all("bbbb2222", 1280)     # 3 块
        for header_text, blob in chunks:
            self.svc._handle_image_chunk(make_packet(header_text, blob), PEER_IP)
        self.assertEqual(self.acks, ["bbbb2222"] * 3, "每块都该回一次 0xC1")
        self.assertEqual(len(self.images), 1, "整图没交给上层")

    def test_duplicate_chunks_do_not_complete(self) -> None:
        chunks = self._feed_all("cccc3333", 1280)
        # 第 2 块连喂三遍（对端重发时的常态）
        for _ in range(3):
            self.svc._handle_image_chunk(make_packet(*chunks[1]), PEER_IP)
        self.assertEqual(self.images, [], "重复块被当成收齐了")
        prog = self.svc._image_assembler.progress(PEER_IP, "cccc3333")  # noqa: SLF001
        assert prog is not None
        self.assertEqual(prog.blocks, 1)
        self.assertEqual(prog.duplicates, 2)

    def test_done_mode_is_kept_as_experiment_switch(self) -> None:
        """``LINX_IMG_ACK=done`` 留着做对照实验（不是产品默认）。"""
        with open(service_mod.__file__, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('os.environ.get("LINX_IMG_ACK")', source)


class TestIncompleteNotice(unittest.TestCase):
    """收不全要**说话**：聊天窗里一条明确提示，不许留空白消息。"""

    def setUp(self) -> None:
        self.logs: list[str] = []
        stalled = [
            (
                PEER_IP, "dddd4444",
                SimpleNamespace(
                    blocks=150, chunk_total=151, missing_blocks=1,
                    total=76894, describe_gaps=lambda: "76800~76894",
                ),
                Message(
                    peer_ip=PEER_IP, peer_name="haha", text="",
                    direction=Direction.IN, kind=MessageKind.IMAGE,
                ),
            )
        ]
        self.service = SimpleNamespace(
            take_stalled_images=lambda idle=6.0: stalled
        )
        self.noted: list[Message] = []
        self.engine = SimpleNamespace(
            service=self.service,
            callbacks=SimpleNamespace(
                emit=lambda name, payload: (
                    self.noted.append(payload) if name == "message"
                    else self.logs.append(payload) if name == "log" else None
                )
            ),
            get_peer=lambda ip: None,
        )

    def _run(self) -> int:
        from linx.core.engine import LinxEngine
        return LinxEngine.expire_incomplete_images(self.engine, idle=6.0)  # type: ignore[arg-type]

    def test_emits_a_system_notice_on_the_right_session(self) -> None:
        self.assertEqual(self._run(), 1)
        self.assertEqual(len(self.noted), 1, "没有给用户任何提示")
        note = self.noted[0]
        self.assertEqual(note.kind, MessageKind.SYSTEM)
        self.assertEqual(note.peer_ip, PEER_IP)
        self.assertIn("150/151", note.text)
        self.assertIn("缺 1 块", note.text)
        self.assertIn("重发", note.text, "得告诉用户下一步怎么办")

    def test_notice_goes_to_group_session_when_slot_is_group(self) -> None:
        stalled = self.service.take_stalled_images()
        stalled[0] = (
            PEER_IP, "eeee5555", stalled[0][2],
            Message(
                peer_ip="grp:ccb199a4", peer_name="haha", text="",
                direction=Direction.IN, kind=MessageKind.IMAGE,
            ),
        )
        self._run()
        self.assertEqual(self.noted[0].peer_ip, "grp:ccb199a4",
                         "群图收不全的提示发到了单聊窗")

    def test_log_line_carries_gap_details(self) -> None:
        self._run()
        joined = " ".join(self.logs)
        self.assertIn("缺 1 块", joined)
        self.assertIn("76800~76894", joined)

    def test_notice_is_persisted_so_reopening_still_explains(self) -> None:
        """提示要留痕：关掉聊天窗再打开，那条消息不能又变成没解释的空白气泡。"""
        saved: list[Message] = []
        self.engine.settings = SimpleNamespace(save_history=True)
        self.engine.history = SimpleNamespace(add_message=saved.append)
        self._run()
        self.assertEqual(len(saved), 1, "提示没落库")
        self.assertEqual(saved[0].kind, MessageKind.SYSTEM)
        self.assertIn("重发", saved[0].text)


class TestSendPacing(unittest.TestCase):
    """我们**发**单聊图也要节流（1.9.25 / §2.165）。

    原版单聊发图完全不节流：一张 137 块的图 ≈75KB 一瞬间灌进 Windows 默认
    只有 64KB 的 UDP 发送缓冲，后段 ``sendto`` 直接失败 —— 真机就是这样停在
    118/137 块、重复 0 次、系统接收错误 0（缺的块压根没出去）。它发**群图**
    是节流的（223 块跑 4.4 秒），群图从没这个毛病。自家单聊补同样的间隔。
    """

    def setUp(self) -> None:
        self.svc = LinxService("我", host_name="PC", port=2425)
        self.logs: list[str] = []
        self.svc.log = lambda *a, **k: self.logs.append(  # noqa: SLF001
            " ".join(str(x) for x in a)
        )
        self.stamps: list[float] = []
        self.drop: set[int] = set()
        self.svc._send_to = self._fake_send  # noqa: SLF001
        self.peer = Peer(ip="192.168.1.5", name="张三", host="PC-1")
        self._old_pace = service_mod.IMAGE_PACE

    def tearDown(self) -> None:
        service_mod.IMAGE_PACE = self._old_pace
        try:
            self.svc.stop()
        except Exception:  # noqa: BLE001 - 没起来就别管
            pass

    def _fake_send(self, ip: str, data: bytes) -> bool:
        """第 0 次是占位 SENDMSG，之后才是一块一个的 SENDIMAGE。"""
        index = len(self.stamps)
        self.stamps.append(time.monotonic())
        return index not in self.drop

    def test_default_pace_is_positive(self) -> None:
        self.assertGreater(
            self._old_pace, 0, "默认必须给发送留间隔，否则重演 118/137"
        )

    def test_chunks_are_paced_apart(self) -> None:
        """连续两块之间必须有可测的间隔 —— 这就是"不再打爆发送缓冲"。"""
        service_mod.IMAGE_PACE = 0.02
        payload = bytes(range(256)) * 12  # 3072 字节 → 6 块
        msg = self.svc.send_inline_image(self.peer, payload, name="a.png", repeat=1)

        self.assertEqual(len(self.stamps), 1 + 6, "占位 1 个 + 分块 6 个")
        gaps = [b - a for a, b in zip(self.stamps[1:], self.stamps[2:])]
        self.assertTrue(gaps, "只发了一块？")
        self.assertGreaterEqual(
            min(gaps), 0.015, f"分块之间没有留间隔，发送缓冲必爆：{gaps}"
        )
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertEqual(msg.attachments[0].name, "a.png")

    def test_partial_send_is_reported(self) -> None:
        """发不全不许静默：对端会拿到一张永远凑不齐的图，日志要留证据。"""
        service_mod.IMAGE_PACE = 0
        payload = bytes(range(256)) * 12  # 6 块，索引 1..6
        self.drop = {5, 6}                # 丢最后两块
        msg = self.svc.send_inline_image(self.peer, payload, name="b.png", repeat=1)

        joined = " ".join(self.logs)
        self.assertIn("只发出 4/6", joined, f"没有报告少了多少：{joined}")
        self.assertIn("对端可能收不全", joined)
        self.assertNotEqual(msg.state, MessageState.FAILED, "还有 4 块发出去了")

    def test_all_sent_does_not_warn(self) -> None:
        service_mod.IMAGE_PACE = 0
        payload = bytes(range(256)) * 12
        self.svc.send_inline_image(self.peer, payload, name="c.png", repeat=1)
        joined = " ".join(self.logs)
        self.assertNotIn("只发出", joined, "全发成功了不该报缺")
        self.assertIn("已发送内嵌图片", joined)


if __name__ == "__main__":
    unittest.main()
