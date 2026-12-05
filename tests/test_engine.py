"""引擎级端到端集成测试。

这是最接近"真的在用"的一组测试：两个完整的 :class:`LinxEngine` 实例
（协议服务 + 文件服务 + SQLite 存储全套）在同一台机器上真实收发。

为什么要跑在一台机器上：两台机器的场景没法在 CI 里自动化。回环能成立
靠两个实现细节：

  1. 应答/请求都发回**数据报的源端口**，所以两个实例用不同端口也能互相找到；
  2. 主机名可以覆盖，否则服务会把"本机地址 + 与自己同名"的报文当成
     自己发出的广播丢掉。

覆盖：文本消息落库、文件端到端传输（协商 -> TCP -> 原子改名）、
传输记录、离线消息、联系人持久化。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model.message import (  # noqa: E402
    Direction,
    MessageKind,
    MessageState,
    TransferState,
    TransferTask,
)
from linx.model.peer import Peer  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol.constants import Command, Option  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402


#: 本进程内已经发出去的端口号，保证不会把同一个号发两次。
#:
#: 朴素写法是 ``bind(0)`` → 读号 → ``close()`` → 交给引擎再 ``bind``。
#: 这条路有两个坑（都实测过）：
#:
#:   1. ★ **UDP 和 TCP 必须一起验**（2026-10-16 定案）。引擎在**同一个端口号**上
#:      同时绑 UDP（``net/transport.py``）和 TCP（``net/transfer.py``）。
#:      而 Windows 的 TCP 与 UDP **各自有独立的排除端口区间**，两者并不重合::
#:
#:          UDP 排除: 50000-50059* / 50271-50770 / 51086-51185 / 51286-51385 / …
#:          TCP 排除: 49712-49811 / 50000-50059* / 50360-50459 /
#:                    54677-54976 / 54977-55076 / 55077-55176
#:
#:      ``54977..55176`` 整段**只在 TCP 里被排除**，UDP 是空的。所以
#:      "UDP 可绑"推不出"引擎起得来"：只验 UDP 会挑到 TCP 被排除的号，
#:      引擎报 ``WinError 10013``（WSAEACCES，不是常见的 10048），
#:      ``start()`` 返回 ``False``。
#:      ⚠️ 而 ``bind(0)`` 分配的临时端口是**递增**的（实测连续取号
#:      54294、54295、54296…），排除区间宽 100 ⇒ 一旦落进去，夹具里连续重试
#:      8 次会**全部**撞在区间内，表现成"引擎连续 8 次都起不来"。
#:
#:      这一点此前被**误判过两次**：先归因于"和打包并行跑"，又归因于
#:      "本机飞秋在跑"。都不对 —— 飞秋退出后照样复现，而 UDP 全段可绑、
#:      ``netsh … protocol=udp`` 里也查不到那段，**因为要查的是
#:      ``protocol=tcp``**。
#:   2. 同一夹具里连续两次取值必须**不同**（``EnginePair`` 要两个引擎各绑一个），
#:      虽然实测 Windows 的临时端口是递增发放、基本不会撞号，但也不该依赖这一点。
#:
#: 注意：这里**不能**靠"记住 Windows 喜欢复用刚释放的号"来解释 ——
#: 那是个想当然的猜测，实测连续取号是 54294、54295、54296… 递增的。
#:
#: 记下已发放的号解决第 2 个问题；下发前用第二个套接字**复核可绑定**
#: （UDP + TCP 都验）把第 1 个问题压到最小（残余窗口由夹具侧的
#: "失败就换端口重试"兜底）。
#: 取号逻辑（``bind(0)`` 在 Windows 上递增发放 ⇒ 失败重试其实是连续取号，
#: 落进排除区间时会连续失败）已经挪到 ``tests/_ports.py``，两个测试模块共用。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ports import free_udp_port  # noqa: E402


def wait_for(predicate, timeout: float = 8.0, interval: float = 0.03) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class EnginePair:
    """两个互相能通的引擎，作为测试夹具。"""

    def __init__(self, tmp_dir: str, *, auto_accept_b: bool = True) -> None:
        self.tmp = tmp_dir
        self.auto_accept_b = auto_accept_b

        self.settings_a = Settings()
        self.settings_a.user_name = "Alice"
        self.settings_a.group = "研发部"
        self.settings_a.download_dir = os.path.join(tmp_dir, "a-recv")

        self.settings_b = Settings()
        self.settings_b.user_name = "Bob"
        self.settings_b.group = "研发部"
        self.settings_b.download_dir = os.path.join(tmp_dir, "b-recv")
        self.settings_b.auto_accept_files = auto_accept_b

        self.logs_a: list[str] = []
        self.logs_b: list[str] = []
        self.messages_b: list = []
        self.offers_b: list = []

        self.history_a = History(os.path.join(tmp_dir, "a.db"))
        self.history_b = History(os.path.join(tmp_dir, "b.db"))

        self._build_and_start()

    def _build_and_start(self, attempts: int = 8) -> None:
        """建两个引擎并启动；端口被瞬时占用就换端口重来。

        为什么要重试见 :func:`free_udp_port` 顶部：本机有别的进程在 49xxx 段
        抢端口，而"复核可绑定"与"引擎真正 bind"之间始终有个窗口。
        夹具层重试是正解 —— 这里要验证的是**协议行为**，
        不是操作系统的端口分配策略，不该把环境噪声算成产品缺陷。
        """
        last_error = ""
        for _ in range(attempts):
            self.port_a = free_udp_port()
            self.port_b = free_udp_port()
            self.settings_a.port = self.port_a
            self.settings_b.port = self.port_b

            self.a = LinxEngine(
                self.settings_a,
                history=self.history_a,
                host_name="host-alice",
                callbacks=EngineCallbacks(log=self.logs_a.append),
            )
            self.b = LinxEngine(
                self.settings_b,
                history=self.history_b,
                host_name="host-bob",
                callbacks=EngineCallbacks(
                    log=self.logs_b.append,
                    message=self.messages_b.append,
                    file_offer=lambda ip, atts, pno: self.offers_b.append((ip, atts, pno)),
                ),
            )
            try:
                self.a.start()
            except OSError as exc:
                last_error = f"A@{self.port_a}: {exc}"
                continue
            try:
                self.b.start()
            except OSError as exc:
                last_error = f"B@{self.port_b}: {exc}"
                self.a.stop()
                continue
            return

        raise AssertionError(f"连续 {attempts} 次都无法让引擎对启动（最后：{last_error}）")

    def handshake(self) -> None:
        """A 主动向 B 打招呼，双方都进入对方的在线表。"""
        entry = pkt.build(
            Command.BR_ENTRY,
            sender_name=self.a.service.user_name,
            sender_host=self.a.service.host_name,
            extra=self.a.service._build_entry_extra(0),  # noqa: SLF001
        )
        self.a.service.transport.send(entry.to_bytes(), "127.0.0.1", self.port_b)
        if not wait_for(
            lambda: "127.0.0.1" in self.a.service.peers
            and "127.0.0.1" in self.b.service.peers
        ):
            raise AssertionError("握手失败")

    def make_file(self, name: str, size: int, subdir: str = "src") -> str:
        folder = os.path.join(self.tmp, subdir)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(os.urandom(size))
        return path

    def close(self) -> None:
        for engine in (self.a, self.b):
            try:
                engine.stop()
            except Exception:  # noqa: BLE001
                pass
        for hist in (self.history_a, self.history_b):
            try:
                hist.close()
            except Exception:  # noqa: BLE001
                pass


class TestEngineMessaging(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)
        self.pair = EnginePair(self.tmpdir.name)
        self.addCleanup(self.pair.close)
        self.pair.handshake()

    def test_inline_image_without_placeholder_is_displayed(self) -> None:
        """§2.38 回归：**没有占位消息**的小图也不能丢，且载荷错位要修好。

        用户日志实证（原版 3.0.0.1 → 本机）::

            172.31.84.167 开始接收内嵌图片：412 字节 / 1 块（传输号 5ca4673f）
            172.31.84.167 的内嵌图片已收齐（412 字节，传输号 5ca4673f）
            ERROR 处理报文失败: 'LinxEngine' object has no attribute 'peers'

        两个坑叠在一起：

        1. ``_on_inline_image_data`` 的"没有槽位"分支写的是 ``self.peers``，
           而 LinxEngine 上这个属性根本不存在 ⇒ 图片收齐了却在最后一步炸掉。
        2. 取载荷时"跳过 # 后所有 NUL"会把**以 0x00 开头的块**吃掉一个字节
           （症状：要 512 字节，只有 511），那块永远补不上、整张图收不齐。

        这里造一张 2 块的图，第二块故意以 0x00 开头，发完整的
        ``<头部>#\\x00<载荷>\\x00``，且**不发占位消息**。
        """
        payload = bytearray(
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01"
            + bytes((i * 11) % 256 for i in range(2000))
        )
        # 让**第二块的首字节**正好是 0x00 —— 这正是被"跳过所有 NUL"吃掉的场景
        payload[512] = 0x00
        payload = bytes(payload)
        self.assertEqual(payload[512], 0x00, "用例前提：第二块首字节必须是 0x00")
        self.assertEqual(payload[:3], b"\xff\xd8\xff", "首块要能被图片魔数认出来")

        chunk_size = 512
        total_chunks = (len(payload) + chunk_size - 1) // chunk_size
        tid = "5ca4673f"

        # 先清空回调记录，只看这一轮
        self.pair.messages_b.clear()
        for index in range(total_chunks):
            offset = index * chunk_size
            blob = payload[offset:offset + chunk_size]
            header = (
                f"{tid}|{len(payload)}|{offset}|{total_chunks}|{index + 1}"
                f"|{len(blob)}|0|1|0|00000000#"
            )
            raw = pkt.build(
                Command.SENDIMAGE,
                # 必须用**发送方**的名字：写成 "Bob"（= 接收方自己）会被回声
                # 过滤当成自己发出去的包丢掉（第一版就是这么白跑的）
                sender_name="Alice",
                sender_host="host-alice",
                extra="",
                options=int(Option.FILEATTACHOPT),
            )
            wire = self.pair.a.service._wire_with_raw_extra(  # noqa: SLF001
                raw, header.encode("ascii") + b"\x00" + blob + b"\x00"
            )
            self.pair.a.service.transport.send(wire, "127.0.0.1", self.pair.port_b)

        self.assertTrue(
            wait_for(lambda: any(m.kind.value == "image" for m in self.pair.messages_b)),
            "没有占位消息的小图没有生成 IMAGE 消息（多半又炸在 self.peers 上）",
        )
        msg = next(m for m in self.pair.messages_b if m.kind.value == "image")
        self.assertEqual(len(msg.attachments), 1)
        saved = msg.attachments[0].local_path
        with open(saved, "rb") as fh:
            self.assertEqual(fh.read(), payload, "拼回来的图片字节不一致（载荷错位）")

    def test_feishu_lzw_image_is_saved_as_displayable_bmp(self) -> None:
        """§2.41 回归：原版飞秋发的是 ``LZW!`` 压缩图，落盘前必须转成 BMP。

        用户报障原文：**「已收齐（8113 字节）……收到图片依旧不显示」**。

        真因：原版 3.0.0.1 的 ``0xC0`` 分块里装的不是 JPEG，而是自家的
        ``LZW!`` 压缩 DIB。分块收齐、字节也一字不差，但存成 ``.img`` 之后
        ``QImage`` 认不出格式（它按后缀挑解码器）、``isNull()`` 为真，
        界面就**静默**没有图。修复点：``save_image`` 落盘前解压并包成 BMP。

        这条用例覆盖**带占位消息**的真实路径（现有那条只测"没有占位"），
        顺带钉住"图要挂到占位消息上、不许另起一条"。
        """
        from test_lzw_image import make_dib, make_lzw

        from linx.protocol import lzw_image
        from linx.protocol.inline_image import split_image

        dib = make_dib(24, 12)
        payload = make_lzw(dib, list(dib))
        tid = "deaffc42"

        self.pair.messages_b.clear()
        self.pair.logs_b.clear()

        # 1) 占位消息：正文里带 /~#><传输号><B~
        raw = pkt.build(
            Command.SENDMSG,
            sender_name="Alice",
            sender_host="host-alice",
            extra=f"/~#>{tid}<B~",
            options=0,
        )
        self.pair.a.service.transport.send(raw.to_bytes(), "127.0.0.1", self.pair.port_b)
        self.assertTrue(
            wait_for(lambda: [m for m in self.pair.messages_b if m.kind.value == "image"]),
            "占位消息没有到达（槽位建不起来，图就没地方挂）",
        )
        slot = next(m for m in self.pair.messages_b if m.kind.value == "image")
        self.assertEqual(slot.attachments, [])

        # 2) 分块数据
        for header, blob in split_image(payload, tid):
            raw = pkt.build(
                Command.SENDIMAGE,
                sender_name="Alice",
                sender_host="host-alice",
                extra="",
                options=int(Option.FILEATTACHOPT),
            )
            wire = self.pair.a.service._wire_with_raw_extra(  # noqa: SLF001
                raw, header.encode("ascii") + b"\x00" + blob + b"\x00"
            )
            self.pair.a.service.transport.send(wire, "127.0.0.1", self.pair.port_b)

        self.assertTrue(
            wait_for(lambda: slot.attachments),
            "收齐后没有把附件挂回占位消息",
        )
        self.assertIs(slot.kind, MessageKind.IMAGE)

        path = slot.attachments[0].local_path
        self.assertTrue(path.endswith(".bmp"), f"落盘后缀必须是 .bmp，实际 {path}")
        with open(path, "rb") as fh:
            saved = fh.read()
        self.assertEqual(saved, lzw_image.dib_to_bmp(dib), "落盘内容不是解出来的 BMP")
        self.assertTrue(
            any("已转 BMP" in line for line in self.pair.logs_b),
            f"缺少格式转换日志：{self.pair.logs_b}",
        )
        # 图必须挂在占位消息上，不许另起一条（否则聊天窗多一个空气泡）
        self.assertEqual(
            len({m.uid for m in self.pair.messages_b if m.attachments}), 1
        )

    def test_loopback_peer_is_not_mistaken_for_self(self) -> None:
        """§2.187 的「127.0.0.1 = 自己」不许吞掉**真的在线的 loopback 对端**。

        1.9.45 之前 ``is_self("127.0.0.1")`` 恒为 True，于是单机联调里两端
        互发的文字和文件全走进「和自己对话」—— 对方一条都收不到、也不报错。
        本模块 16 条用例因此长期失败（每条卡满 15 秒超时）。
        判据：**在 peers 里 ⇒ 不是自己**；不在 peers 里 ⇒ 仍是自己（双击自己照旧）。
        """
        self.assertIn("127.0.0.1", self.pair.a.service.peers)
        self.assertFalse(self.pair.a.is_self("127.0.0.1"))
        self.assertTrue(self.pair.a.is_self("localhost"))

    def test_send_text_persists_to_both_databases(self) -> None:
        msg = self.pair.a.send_text("127.0.0.1", "中午吃什么？")
        self.assertTrue(wait_for(lambda: len(self.pair.messages_b) >= 1))

        # A 侧：自己发的消息要落库
        rows_a = self.pair.history_a.recent_messages("127.0.0.1")
        self.assertEqual([m.text for m in rows_a], ["中午吃什么？"])
        self.assertEqual(rows_a[0].direction.value, "out")
        _ = msg

        # B 侧：收到的消息要落库，且能查到来源
        rows_b = self.pair.history_b.recent_messages("127.0.0.1")
        self.assertEqual([m.text for m in rows_b], ["中午吃什么？"])
        self.assertEqual(rows_b[0].direction.value, "in")
        self.assertEqual(rows_b[0].peer_name, "Alice")

    def test_ack_updates_state(self) -> None:
        msg = self.pair.a.send_text("127.0.0.1", "在吗")
        self.assertTrue(
            wait_for(lambda: msg.state.value == "acked"),
            f"回执未到达，状态 {msg.state}",
        )

    def test_conversation_merges_history(self) -> None:
        self.pair.a.send_text("127.0.0.1", "第一条")
        self.assertTrue(wait_for(lambda: len(self.pair.messages_b) >= 1))

        conv = self.pair.b.conversation("127.0.0.1")
        self.assertTrue(conv.messages, "会话应从数据库加载历史")

    def test_contact_persisted_for_offline_display(self) -> None:
        # 夹具里的另一个引擎走 127.0.0.1，按 1.9.76 的规则它不该落库。
        self.assertFalse(
            any(p.ip == "127.0.0.1" for p in self.pair.history_a.load_peers()),
            "回环地址是夹具自己，不能变成好友列表里的幽灵条目",
        )
        # 真实局域网对端（非回环）必须落库，离线后仍能在列表里显示。
        peer = Peer(ip="192.0.2.20", name="Bob", host="host-bob")
        self.pair.history_a.save_peer(peer)
        rows = [p for p in self.pair.history_a.load_peers() if p.ip == peer.ip]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "Bob")
        self.assertEqual(rows[0].host, "host-bob")

    def test_search_across_conversations(self) -> None:
        self.pair.a.send_text("127.0.0.1", "周五之前交材料")
        self.assertTrue(wait_for(lambda: len(self.pair.messages_b) >= 1))
        hits = self.pair.history_b.search_messages("材料")
        self.assertEqual(len(hits), 1)

    def test_knock_recorded_as_knock_kind(self) -> None:
        self.pair.a.send_knock("127.0.0.1")
        self.assertTrue(
            wait_for(lambda: any(m.kind.value == "knock" for m in self.pair.messages_b))
        )

    def test_signature_can_be_cleared(self) -> None:
        """回归：传空串签名必须真的把它清掉。

        原来（引擎与 service 各一处）写的是 ``if signature:`` —— 空串被判成
        "没传"，于是用户在主界面签名栏按回车清空、回头一看签名还在。
        正确写法是 ``if signature is not None:``：``None`` = 别动，空串 = 清空。
        """
        a = self.pair.a
        a.set_absence(0, "在开会，稍后回复")
        self.assertEqual(a.settings.signature, "在开会，稍后回复")
        self.assertEqual(a.service.signature, "在开会，稍后回复")

        a.set_absence(0, "")
        self.assertEqual(a.settings.signature, "", "空串必须能清掉持久化的签名")
        self.assertEqual(a.service.signature, "", "空串必须能清掉内存里的签名")

    def test_absence_change_keeps_signature(self) -> None:
        """只改在线状态不该把签名一起抹掉（``signature=None`` 表示"别动"）。"""
        a = self.pair.a
        a.set_absence(0, "外出中")
        a.set_absence(3)  # 开会，不带签名

        self.assertEqual(a.settings.absence, 3)
        self.assertEqual(a.settings.signature, "外出中")
        self.assertEqual(a.service.signature, "外出中")


class TestEngineFileTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)
        self.pair = EnginePair(self.tmpdir.name, auto_accept_b=True)
        self.addCleanup(self.pair.close)
        self.pair.handshake()

    def _recv_path(self, name: str) -> str:
        return os.path.join(self.pair.settings_b.download_dir, name)

    def test_end_to_end_file_transfer(self) -> None:
        src = self.pair.make_file("报告.txt", 200 * 1024)
        self.pair.a.send_files("127.0.0.1", [src], "文件来了")

        target = self._recv_path("报告.txt")
        self.assertTrue(
            wait_for(lambda: os.path.exists(target), timeout=15),
            f"文件未到达。B 侧日志：\n" + "\n".join(self.pair.logs_b[-12:])
            + "\nA 侧日志：\n" + "\n".join(self.pair.logs_a[-12:]),
        )

        with open(src, "rb") as f1, open(target, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

        # 传输记录要落库，供传输面板与"重发"使用
        self.assertTrue(
            wait_for(lambda: self.pair.history_b.stats()["transfers"] >= 1),
            "传输记录未写入数据库",
        )
        # 不应该留下 .part 临时文件
        self.assertFalse(os.path.exists(target + ".part"))

    def test_chinese_filename_survives(self) -> None:
        src = self.pair.make_file("季度总结 2026Q1（终稿）.docx", 4096)
        self.pair.a.send_files("127.0.0.1", [src], "")
        target = self._recv_path("季度总结 2026Q1（终稿）.docx")
        self.assertTrue(
            wait_for(lambda: os.path.exists(target), timeout=15),
            f"中文文件名未正确落地。B 日志：{self.pair.logs_b[-8:]}",
        )

    def test_same_name_does_not_overwrite(self) -> None:
        src = self.pair.make_file("重复.txt", 1024)
        self.pair.a.send_files("127.0.0.1", [src], "")
        first = self._recv_path("重复.txt")
        self.assertTrue(wait_for(lambda: os.path.exists(first), timeout=15))

        self.pair.a.send_files("127.0.0.1", [src], "")
        second = self._recv_path("重复 (1).txt")
        self.assertTrue(
            wait_for(lambda: os.path.exists(second), timeout=15),
            "第二次同名文件应自动改名为「重复 (1).txt」，而不是覆盖",
        )

    def test_directory_offered_as_single_entry_and_unpacked(self) -> None:
        """§2.46：发文件夹时**待接收列表里只有一个目录名**。

        以前（§2.23~2.45）是把目录 ``walk`` 成逐文件清单，名字里带
        ``资料包/a.txt`` 这种相对路径 —— 对端看到的是**一堆文件**，
        而不是一个目录。用户实测后明确要求改成"只发目录本身"。

        现在：一条 ``FileType.DIR`` 附件，大小 = 文件内容之和；对端点"接收"
        之后一次连接拉走整条清单流，由 ``dirpack`` 解包成同样的树。
        """
        folder = os.path.join(self.tmpdir.name, "资料包")
        os.makedirs(os.path.join(folder, "子目录"), exist_ok=True)
        with open(os.path.join(folder, "a.txt"), "wb") as fh:
            fh.write(b"A" * 512)
        with open(os.path.join(folder, "子目录", "b.txt"), "wb") as fh:
            fh.write(b"B" * 512)

        self.pair.b.settings.auto_accept_files = False
        _msg, tasks = self.pair.a.send_files("127.0.0.1", [folder], "整个文件夹给你")
        self.assertEqual(len(tasks), 1, "一个目录只该建一条传输任务")

        self.assertTrue(
            wait_for(lambda: len(self.pair.offers_b) >= 1), "未收到文件邀约"
        )
        ip, atts, packet_no = self.pair.offers_b[0]
        self.assertEqual(
            [att.name for att in atts], ["资料包"], "待接收列表里只该有一个目录名"
        )
        self.assertTrue(atts[0].is_directory)
        # 原版口径：目录附件的大小是"文件内容之和"，不含清单流头部
        self.assertEqual(atts[0].size, 1024)

        self.pair.b.accept_files(ip, atts, packet_no=packet_no)

        target_a = self._recv_path("资料包/a.txt")
        target_b = self._recv_path("资料包/子目录/b.txt")
        self.assertTrue(
            wait_for(lambda: os.path.exists(target_a) and os.path.exists(target_b),
                     timeout=20),
            f"目录未完整传输。B 日志：{self.pair.logs_b[-10:]}",
        )
        with open(target_a, "rb") as fh:
            self.assertEqual(fh.read(), b"A" * 512)
        with open(target_b, "rb") as fh:
            self.assertEqual(fh.read(), b"B" * 512)
        self.assertFalse(
            os.path.exists(self._recv_path("资料包.part")),
            "解包完成后不该留下 .part",
        )
        # 等两边的任务都落成 DONE，避免 tearDown 关库后后台线程还在写记录
        self.assertTrue(
            wait_for(
                lambda: any(t.state == TransferState.DONE for t in self.pair.a.all_transfers())
                and any(t.state == TransferState.DONE for t in self.pair.b.all_transfers()),
                timeout=10,
            ),
            "两侧任务未标记完成",
        )
        time.sleep(0.2)

    def test_offer_callback_fired_when_not_auto_accept(self) -> None:
        """关掉自动接收时，邀约应交给上层弹窗，而不是默默丢进下载队列。"""
        self.pair.b.settings.auto_accept_files = False
        src = self.pair.make_file("等确认.txt", 128)
        self.pair.a.send_files("127.0.0.1", [src], "")

        self.assertTrue(
            wait_for(lambda: len(self.pair.offers_b) >= 1),
            "未触发文件邀约回调",
        )
        ip, atts, packet_no = self.pair.offers_b[0]
        self.assertEqual(atts[0].name, "等确认.txt")
        self.assertGreater(packet_no, 0)

        # 用户点了"接收" -> 任务建立并最终完成
        tasks = self.pair.b.accept_files(ip, atts, packet_no=packet_no)
        self.assertEqual(len(tasks), 1)
        target = self._recv_path("等确认.txt")
        self.assertTrue(wait_for(lambda: os.path.exists(target), timeout=15))

    def test_reject_does_not_download(self) -> None:
        self.pair.b.settings.auto_accept_files = False
        src = self.pair.make_file("拒绝我.txt", 128)
        self.pair.a.send_files("127.0.0.1", [src], "")
        self.assertTrue(wait_for(lambda: len(self.pair.offers_b) >= 1))

        ip, atts, packet_no = self.pair.offers_b[0]
        self.pair.b.reject_files(ip, atts, packet_no)
        time.sleep(1.0)
        self.assertFalse(os.path.exists(self._recv_path("拒绝我.txt")))

    def test_accept_into_chosen_directory(self) -> None:
        """「另存」端到端：``accept_files(save_dir=…)`` 落盘到指定目录。

        聊天窗右上那颗「另存」按钮就是走这条路 —— 选完目录一路透传到引擎。
        默认目录是 ``settings.download_dir``，这条验证**覆盖**它真的生效
        （否则点了"另存"文件还是飞进默认目录，用户会以为按钮坏了）。
        """
        self.pair.b.settings.auto_accept_files = False
        src = self.pair.make_file("另存我.txt", 4096)
        self.pair.a.send_files("127.0.0.1", [src], "")
        self.assertTrue(wait_for(lambda: len(self.pair.offers_b) >= 1))

        elsewhere = os.path.join(self.tmpdir.name, "另存目录")
        os.makedirs(elsewhere, exist_ok=True)

        ip, atts, packet_no = self.pair.offers_b[0]
        self.pair.b.accept_files(ip, atts, packet_no=packet_no, save_dir=elsewhere)

        target = os.path.join(elsewhere, "另存我.txt")
        self.assertTrue(
            wait_for(lambda: os.path.exists(target), timeout=15),
            f"文件没进「另存」目录。B 日志：{self.pair.logs_b[-8:]}",
        )
        self.assertFalse(
            os.path.exists(self._recv_path("另存我.txt")),
            "另存之后不该在默认下载目录里再落一份",
        )

    def test_transfer_task_recorded_in_engine(self) -> None:
        src = self.pair.make_file("小文件.bin", 256)
        _msg, tasks = self.pair.a.send_files("127.0.0.1", [src], "")
        self.assertEqual(len(tasks), 1)

        self.assertTrue(
            wait_for(
                lambda: any(
                    t.state.value == "done" for t in self.pair.a.all_transfers()
                ),
                timeout=15,
            ),
            "发送侧任务状态未变为已完成",
        )
        self.assertTrue(
            wait_for(
                lambda: any(
                    t.state.value == "done" for t in self.pair.b.all_transfers()
                ),
                timeout=15,
            ),
            "接收侧任务状态未变为已完成",
        )

    def test_transfer_uid_stays_stable_via_reconcile(self) -> None:
        """§2.30 鬼影回归：预建任务 uid 全程稳定，两侧都**只有一条**任务。

        曾经 FileServer/FileReceiver 在 TCP 流动时另建新任务（uid B），
        进度全记 B 上，预建那条（uid A）永远"排队中"，传完才多出一条
        "已完成"。归并后引擎任务表里每方向只能有一条记录。
        """
        src = self.pair.make_file("归并.txt", 2048)
        _msg, tasks = self.pair.a.send_files("127.0.0.1", [src], "")
        self.assertEqual(len(tasks), 1)
        send_uid = tasks[0].uid

        self.assertTrue(
            wait_for(lambda: os.path.exists(self._recv_path("归并.txt")), timeout=15),
            "文件未到达",
        )

        a_tasks = self.pair.a.all_transfers()
        mine = [t for t in a_tasks if t.uid == send_uid]
        self.assertEqual(len(mine), 1, f"A 侧找不到预建任务 {send_uid}：{a_tasks}")
        self.assertEqual(
            mine[0].state, TransferState.DONE, "预建任务应被推进到 done",
        )
        self.assertEqual(
            len(a_tasks), 1, f"A 侧出现鬼影任务：{[(t.uid, t.state) for t in a_tasks]}",
        )

        b_tasks = self.pair.b.all_transfers()
        self.assertEqual(
            len(b_tasks), 1, f"B 侧出现鬼影任务：{[(t.uid, t.state) for t in b_tasks]}",
        )
        self.assertEqual(b_tasks[0].state, TransferState.DONE)

    def test_reconcile_merges_into_prebuilt_task(self) -> None:
        """``_reconcile_task`` 单元回归：ACTIVE/DONE 都要归并回预建任务。

        匹配条件必须是 PENDING **或 ACTIVE**（§2.30）：FileServer 对一次
        传输全程用同一个任务对象回调 on_progress（ACTIVE）→ on_done（DONE），
        若只匹配 PENDING，on_done 时会找不到可归并的任务，鬼影复活。
        """
        src = self.pair.make_file("单元.txt", 32)
        _msg, tasks = self.pair.a.send_files("127.0.0.1", [src], "")
        pending = tasks[0]
        self.assertEqual(pending.state, TransferState.PENDING)

        incoming = TransferTask(
            peer_ip=pending.peer_ip,
            attachment=pending.attachment,
            direction=Direction.OUT,
            state=TransferState.ACTIVE,
            transferred=10,
            file_id=pending.file_id,
        )
        merged = self.pair.a._reconcile_task(incoming)  # noqa: SLF001
        self.assertIs(merged, pending, "应归并回预建任务，而不是另立新条目")
        self.assertEqual(merged.state, TransferState.ACTIVE)
        self.assertEqual(merged.transferred, 10)

        # on_progress 之后预建任务已是 ACTIVE，on_done 还要能归并上
        incoming.state = TransferState.DONE
        incoming.transferred = 32
        merged2 = self.pair.a._reconcile_task(incoming)  # noqa: SLF001
        self.assertIs(merged2, pending, "DONE 回调也要归并回同一条任务")
        self.assertEqual(merged2.state, TransferState.DONE)
        # 引擎任务表里只有预建那条，B 没被登记
        self.assertEqual(
            [t.uid for t in self.pair.a.all_transfers()],
            [pending.uid],
            "引擎任务表不应出现第二条",
        )

    def test_reconcile_registers_when_no_prebuilt(self) -> None:
        """找不到预建任务（接收方主动下载等）就原样登记，不丢任务。"""
        task = TransferTask(
            peer_ip="10.0.0.9",
            attachment=Attachment(file_id=999, name="野任务.txt", size=64),
            direction=Direction.IN,
            state=TransferState.DONE,
        )
        merged = self.pair.a._reconcile_task(task)  # noqa: SLF001
        self.assertIs(merged, task)
        self.assertIn(task.uid, [t.uid for t in self.pair.a.all_transfers()])


class TestEngineOfflineBehaviour(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)

    def test_send_to_unknown_peer_fails_immediately(self) -> None:
        """向从未见过的 IP 发消息：**直接判发送失败**，不排队等补发。

        这是与飞秋对齐的行为 —— 飞秋列表里离线用户根本不显示，
        也没有"离线暂存、上线补发"这回事。
        """
        settings = Settings()
        settings.port = free_udp_port()
        settings.user_name = "Solo"
        settings.download_dir = os.path.join(self.tmpdir.name, "recv")

        history = History(os.path.join(self.tmpdir.name, "solo.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-solo")
        engine.start()
        self.addCleanup(engine.stop)

        msg = engine.send_text("192.0.2.123", "有人吗")
        self.assertEqual(msg.text, "有人吗")
        self.assertEqual(msg.state, MessageState.FAILED)
        self.assertTrue(msg.error, "失败消息应带上原因，供气泡提示")
        # 仍然要为它建一个占位联系人（聊天窗、备注都还要用它）
        self.assertIsNotNone(engine.get_peer("192.0.2.123"))

    def test_bind_ip_pins_the_card_and_the_displayed_ip(self) -> None:
        """★★ 1.9.63（§2.217）：指定网卡地址 = 「我是谁」和「从哪块网卡发」一起定死。

        原版「网络设置 → 多网卡电脑请指定 → 指定 IP 地址」。多网卡机器上
        以前只能靠 ip_rank 猜，界面还可能显示 APIPA（169.254.x）。
        """
        settings = Settings()
        settings.bind_ip = "127.0.0.1"
        settings.port = free_udp_port()
        settings.download_dir = os.path.join(self.tmpdir.name, "bindrecv")
        history = History(os.path.join(self.tmpdir.name, "bind.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-bind")
        engine.start()
        self.addCleanup(engine.stop)

        # ① 显示的"我的 IP"就是钉住的那个
        self.assertEqual(engine.self_ip(), "127.0.0.1")

    def test_bind_ip_filters_interfaces_to_the_chosen_card(self) -> None:
        """钉住真实网卡时，网卡列表只剩它一条（广播/组播都只走它）。"""
        from linx.net.transport import list_interfaces

        ifaces = list_interfaces()
        if not ifaces:
            self.skipTest("本机没有可用网卡")
        # 挑一个**真的能绑定**的地址（本机可能有已断开的虚拟网卡，绑它会 10049）
        import socket as _socket

        ip = ""
        for iface in ifaces:
            probe = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            try:
                probe.bind((iface.ip, 0))
                ip = iface.ip
            except OSError:
                ip = ""
            finally:
                probe.close()
            if ip:
                break
        if not ip:
            self.skipTest("本机网卡都绑不上（虚拟网卡）")
        settings = Settings()
        settings.bind_ip = ip
        settings.port = free_udp_port()
        settings.download_dir = os.path.join(self.tmpdir.name, "bindcard")
        history = History(os.path.join(self.tmpdir.name, "card.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-card")
        engine.start()
        self.addCleanup(engine.stop)
        self.assertEqual(
            [i.ip for i in engine.service.transport.interfaces], [ip]
        )
        self.assertEqual(engine.self_ip(), ip)

    def test_bind_ip_falls_back_when_the_card_is_gone(self) -> None:
        """指定的地址已不存在（拔掉网卡）⇒ 退回自动选择，不许起不来。"""
        settings = Settings()
        settings.bind_ip = "192.0.2.77"          # TEST-NET，本机不可能有
        settings.port = free_udp_port()
        settings.download_dir = os.path.join(self.tmpdir.name, "bindgone")
        history = History(os.path.join(self.tmpdir.name, "gone.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-gone")
        engine.start()
        self.addCleanup(engine.stop)
        self.assertTrue(engine.service.transport.interfaces, "网卡列表不该被筛空")
        self.assertNotEqual(engine.self_ip(), "192.0.2.77")

    def test_send_file_to_offline_peer_keeps_attachments(self) -> None:
        """离线发文件：判失败，但附件清单要保留，用户才知道哪些没发出去。"""
        settings = Settings()
        settings.port = free_udp_port()
        settings.download_dir = os.path.join(self.tmpdir.name, "recv2")

        history = History(os.path.join(self.tmpdir.name, "files.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-files")
        engine.start()
        self.addCleanup(engine.stop)

        sample = os.path.join(self.tmpdir.name, "不发了.txt")
        with open(sample, "w", encoding="utf-8") as fh:
            fh.write("hi")

        msg, tasks = engine.send_files("192.0.2.200", [sample], "给你")
        self.assertEqual(msg.state, MessageState.FAILED)
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].name, "不发了.txt")
        self.assertEqual(tasks, [], "离线时不应建立传输任务")

    def test_ack_timeout_marks_message_failed(self) -> None:
        """发出后迟迟收不到 RECVMSG -> 判发送失败（对端悄悄掉线的场景）。"""
        settings = Settings()
        settings.port = free_udp_port()
        history = History(os.path.join(self.tmpdir.name, "ack.db"))
        self.addCleanup(history.close)
        engine = LinxEngine(settings, history=history, host_name="host-ack")
        engine.start()
        self.addCleanup(engine.stop)

        # 造一个"看起来在线"的对端，绕开离线快路径，走真正的发送+等回执
        ghost = Peer(ip="192.0.2.77", name="ghost", host="host-ghost")
        with engine.service._peers_lock:
            engine.service.peers[ghost.ip] = ghost

        msg = engine.send_text(ghost.ip, "在吗")
        self.assertEqual(msg.state, MessageState.SENT)

        # timeout=0 -> 全部立刻超时
        expired = engine.service.sweep_ack_timeouts(timeout=0.0)
        self.assertEqual([m.uid for m in expired], [msg.uid])
        self.assertEqual(msg.state, MessageState.FAILED)
        self.assertTrue(msg.error)


class TestEngineResume(unittest.TestCase):
    """断点续传（官网:"默认文件大于 1M 时才开启，也可自定义设置"）。

    这条走的是**完整链路**：接收侧发现同名的 ``.part`` → 从它的大小算起点 →
    把起点写进 TCP 请求报文的第三个字段 → 发送侧 ``seek`` 到那里再发。

    所以这个用例同时钉住了那个**以前被忽略的偏移字段**：
    旧代码只读请求里的文件号，偏移一律当 0。那样一来接收侧会把整个文件
    从第 0 字节追加到 ``.part`` 后面，长度校验还照样通不过 —— 文件要么
    直接失败，要么（如果对端文件恰好是两倍长）悄悄坏掉。
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)
        # B 不自动接收 —— 我们要在"接收"之前把断点文件摆好
        self.pair = EnginePair(self.tmpdir.name, auto_accept_b=False)
        self.addCleanup(self.pair.close)
        self.pair.handshake()

    def _wait_offer(self) -> tuple:
        self.assertTrue(
            wait_for(lambda: bool(self.pair.offers_b), timeout=15),
            "B 没收到文件邀约：" + "\n".join(self.pair.logs_b[-8:]),
        )
        return self.pair.offers_b[-1]

    def test_resumes_from_existing_part(self) -> None:
        size = 3 * 1024 * 1024
        src = self.pair.make_file("大文件.bin", size)
        with open(src, "rb") as fh:
            payload = fh.read()

        self.pair.a.send_files("127.0.0.1", [src], "大文件来了")
        ip, atts, pno = self._wait_offer()

        # 摆一个"上次传了一半"的断点：前 1,000,000 字节已经有了
        target_dir = self.pair.settings_b.download_dir
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, "大文件.bin")
        already = 1_000_000
        with open(target + ".part", "wb") as fh:
            fh.write(payload[:already])

        self.pair.b.accept_files(ip, atts, packet_no=pno)

        self.assertTrue(
            wait_for(lambda: os.path.exists(target), timeout=20),
            "续传没能完成。B 日志：\n" + "\n".join(self.pair.logs_b[-12:])
            + "\nA 日志：\n" + "\n".join(self.pair.logs_a[-12:]),
        )
        with open(target, "rb") as fh:
            got = fh.read()
        # ★ 这一个断言就把整条链钉死了：只要发送侧还忽略偏移，这里必不相等
        self.assertEqual(got, payload, "续传出来的文件必须和源文件一字节不差")
        self.assertEqual(len(got), size)
        self.assertFalse(os.path.exists(target + ".part"), "传完要清掉断点文件")

        # 两侧都该有"续传"的痕迹，方便以后排查
        self.assertTrue(
            any("断点续传" in line for line in self.pair.logs_b),
            f"B 侧日志没提到断点续传：{self.pair.logs_b[-12:]}",
        )
        self.assertTrue(
            any("续传" in line for line in self.pair.logs_a),
            f"A 侧日志没提到从偏移处发：{self.pair.logs_a[-12:]}",
        )

    def test_small_file_ignores_part(self) -> None:
        """小于阈值的文件**不**续传 —— 直接从头来（小文件重传更划算）。"""
        from linx.model.message import Direction, TransferTask
        from linx.protocol.attachment import Attachment

        target_dir = os.path.join(self.tmpdir.name, "small")
        os.makedirs(target_dir, exist_ok=True)

        att = Attachment(file_id=1, name="小文件.bin", size=200 * 1024)
        task = TransferTask(
            peer_ip="127.0.0.1",
            attachment=att,
            direction=Direction.IN,
            local_path=os.path.join(target_dir, "小文件.bin"),
        )
        with open(task.local_path + ".part", "wb") as fh:
            fh.write(b"x" * 100)

        self.assertEqual(self.pair.settings_b.resume_threshold_kb, 1024, "默认阈值应为 1M")
        self.assertEqual(self.pair.b._resume_offset(task), 0)  # noqa: SLF001

        # 把阈值调小到"所有文件都续传"后，同一个断点就该被认了
        self.pair.settings_b.resume_threshold_kb = 0
        self.assertEqual(self.pair.b._resume_offset(task), 100)  # noqa: SLF001

    def test_part_larger_than_target_is_ignored(self) -> None:
        """``.part`` 比目标还大 ⇒ 那个断点肯定不属于这个文件，别拿它接着传。"""
        from linx.model.message import Direction, TransferTask
        from linx.protocol.attachment import Attachment

        target_dir = os.path.join(self.tmpdir.name, "bad")
        os.makedirs(target_dir, exist_ok=True)
        att = Attachment(file_id=2, name="x.bin", size=4096)
        task = TransferTask(
            peer_ip="127.0.0.1",
            attachment=att,
            direction=Direction.IN,
            local_path=os.path.join(target_dir, "x.bin"),
        )
        with open(task.local_path + ".part", "wb") as fh:
            fh.write(b"z" * 8192)      # 比 4096 的目标还大

        self.assertEqual(self.pair.b._resume_offset(task), 0)  # noqa: SLF001


if __name__ == "__main__":
    unittest.main(verbosity=2)
