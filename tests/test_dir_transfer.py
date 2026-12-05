"""文件夹传输（飞秋"清单流"）的格式 / 打包 / 解包 / 端到端测试。

覆盖：

* ``linx.protocol.dirpack`` 的字节格式（头部、条目、``.`` 返回上级）
* 打包 → 解包 的往返一致性（多层目录、中文名、空文件、空目录）
* 头部长度对不上时靠"条目形状"兜底定位
* 截断、路径穿越、同名不覆盖
* ``FileServer`` 用一条 TCP 连接吐完整棵树；``FileReceiver`` 解包落盘

真实样本（原版发来的 130 MB ``report.part``）不进单测 —— 太大太慢，
它的结论已经固化成 :data:`tests.test_dir_transfer.SAMPLE_ENTRY` 那几行断言。
"""

from __future__ import annotations

import os
import socket
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.net.transfer import FileReceiver, FileServer  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol import dirpack  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.protocol.constants import Command, FileType  # noqa: E402

#: 原版真实样本里第一条与最后一条条目的样子（逐字节比对过）。
SAMPLE_ENTRY = b"0029:report:000000000:2:14=6aa812f9:0=16:"
SAMPLE_UP = b"001c:.:0:3:14=6aa812f9:0=16:"


def free_tcp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def build_tree(root: str) -> None:
    """造一棵有层次的目录树：中文名、空文件、空目录、子目录、二级子目录。"""
    os.makedirs(os.path.join(root, "子目录", "更深一层"), exist_ok=True)
    os.makedirs(os.path.join(root, "空目录"), exist_ok=True)
    with open(os.path.join(root, "a.txt"), "wb") as fh:
        fh.write(b"A" * 512)
    with open(os.path.join(root, "空文件.txt"), "wb") as fh:
        fh.write(b"")
    with open(os.path.join(root, "子目录", "b.bin"), "wb") as fh:
        fh.write(bytes(range(256)) * 4)
    with open(os.path.join(root, "子目录", "更深一层", "c.md"), "wb") as fh:
        fh.write("中文内容".encode("utf-8"))


class _FakeConn:
    """假连接：记下每次 ``sendall`` 的大小，用来断言发送端的**分片节奏**。

    走真 socket 时内核会把相邻两次 write 合并成一个 recv，边界没法断言，
    所以分片类的测试必须在这一层拦。
    """

    def __init__(self, request: bytes) -> None:
        self.request = request
        self.writes: list[bytes] = []
        self.timeout = None
        self._served = False

    def gettimeout(self):  # noqa: ANN201
        return self.timeout

    def settimeout(self, value) -> None:  # noqa: ANN001
        self.timeout = value

    def setsockopt(self, *args) -> None:  # noqa: ANN002
        pass

    def sendall(self, data) -> None:  # noqa: ANN001
        self.writes.append(bytes(data))

    def recv(self, size: int) -> bytes:  # noqa: ARG002
        if not self._served:
            self._served = True
            return self.request
        return b""

    def shutdown(self, *args) -> None:  # noqa: ANN002
        pass

    def close(self) -> None:
        pass


class TestEntryFormat(unittest.TestCase):
    """条目字节格式：必须和原版样本一模一样。"""

    def test_header_is_tag_plus_3072_zeros(self) -> None:
        head = dirpack.header_bytes()
        self.assertEqual(len(head), 3076)
        self.assertEqual(struct.unpack("<I", head[:4])[0], 15408)
        self.assertEqual(head[4:], b"\x00" * 3072)

    def test_directory_entry_matches_sample(self) -> None:
        entry = dirpack.StreamEntry(
            name="report", file_type=dirpack.TYPE_DIR, mtime=0x6AA812F9
        )
        self.assertEqual(entry.encode(), SAMPLE_ENTRY)

    def test_up_entry_uses_own_format(self) -> None:
        """``.`` 是一条**独立的格式串**：大小字段是字面量 ``0``，不是 9 位。"""
        entry = dirpack.StreamEntry(
            name=".", file_type=dirpack.TYPE_UP, mtime=0x6AA812F9
        )
        self.assertEqual(entry.encode(), SAMPLE_UP)

    def test_first_field_is_this_entry_length(self) -> None:
        """★ 第一段 = **本条目总字节数**，不是序号（§2.48）。

        原版是"先写占位 ``0000``，拼完整条再回填长度"；对端按它步进解析，
        写成递增序号会让整条流从第二条起失步 —— 真机症状是"文件传送错误 /
        共 0 个文件"。所以这里对每条都验算一遍自洽性。
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.join(tmp.name, "资料包")
        build_tree(root)
        for entry in dirpack.scan_dir(root):
            line = entry.encode()
            self.assertEqual(
                int(line.split(b":")[0], 16),
                len(line),
                f"{entry.name!r} 的第一段不等于条目长度：{line[:48]!r}",
            )

    def test_same_length_entries_share_first_field(self) -> None:
        """名字等长的条目第一段必然相同 —— 这正是样本里 ``0045``×3 的来源。

        如果哪天有人又把它改回序号，这条会立刻红（序号必然互不相同）。
        """
        a = dirpack.StreamEntry(name="技术规划成果汇报材料汇报-V1.0.docx",
                                file_type=dirpack.TYPE_FILE, size=1)
        b = dirpack.StreamEntry(name="技术规划成果汇报材料汇报-V1.2.docx",
                                file_type=dirpack.TYPE_FILE, size=2)
        first = [e.encode().split(b":")[0] for e in (a, b)]
        self.assertEqual(first[0], first[1])
        self.assertEqual(first[0], b"0045")  # 69 字节，与真实样本一致

    def test_up_entry_length_is_001c(self) -> None:
        entry = dirpack.StreamEntry(name=".", file_type=dirpack.TYPE_UP, mtime=1)
        self.assertEqual(len(entry.encode()), dirpack._UP_ENTRY_LEN)

    def test_size_field_is_nine_hex_digits(self) -> None:
        entry = dirpack.StreamEntry(name="x.7z", file_type=dirpack.TYPE_FILE, size=11805025)
        line = entry.encode()
        self.assertIn(b":000b42161:1:", line)

    def test_gbk_name_is_encoded(self) -> None:
        entry = dirpack.StreamEntry(name="参考解说词.docx", file_type=dirpack.TYPE_FILE)
        self.assertEqual(entry.encode().split(b":")[1], "参考解说词.docx".encode("gbk"))


class TestScanAndPack(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "资料包")
        build_tree(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_scan_order_is_depth_first_with_markers(self) -> None:
        entries = dirpack.scan_dir(self.root)
        names = [(e.name, e.file_type) for e in entries]
        self.assertEqual(names[0], ("资料包", dirpack.TYPE_DIR))
        self.assertIn(("子目录", dirpack.TYPE_DIR), names)
        self.assertEqual(names[-1], (".", dirpack.TYPE_UP))
        # 每个目录后面都跟一条"返回上级"：根 + 子目录 + 更深一层 + 空目录 = 4
        dirs = [e for e in entries if e.file_type == dirpack.TYPE_DIR]
        ups = [e for e in entries if e.file_type == dirpack.TYPE_UP]
        self.assertEqual(len(dirs), 4, [e.name for e in dirs])
        self.assertEqual(len(ups), len(dirs))

    def test_files_come_before_subdirs(self) -> None:
        """★ 顺序逐条钉死：**本层文件在前、子目录整块在后**（§2.55）。

        这条以前是反的（子目录整块在前），看起来"解析成同一棵树所以无所谓"，
        但对端是手写解析器，按条目顺序推进状态机。一手样本
        ``shots/pkt/hostdir111.stream`` 里原版给的就是"根 → a.txt → sub → b.txt
        → . → ."，所以这里把整串名字钉死，别再翻回去。
        """
        names = [
            e.name if e.file_type != dirpack.TYPE_UP else "."
            for e in dirpack.scan_dir(self.root)
        ]
        self.assertEqual(
            names,
            [
                "资料包",      # 根目录本身
                "a.txt",       # 本层文件（排在前）
                "空文件.txt",
                "子目录",      # 子目录整块
                "b.bin",
                "更深一层",
                "c.md",
                ".",           # 结束「更深一层」
                ".",           # 结束「子目录」
                "空目录",
                ".",
                ".",           # 结束根
            ],
        )

    def test_declared_size_counts_only_file_contents(self) -> None:
        entries = dirpack.scan_dir(self.root)
        self.assertEqual(dirpack.declared_size(entries), 512 + 0 + 1024 + 12)

    def test_stream_size_adds_all_headers(self) -> None:
        entries = dirpack.scan_dir(self.root)
        expected = dirpack.DIR_HEADER_SIZE + sum(len(e.encode()) for e in entries)
        expected += dirpack.declared_size(entries)
        self.assertEqual(dirpack.stream_size(entries), expected)

    def test_build_stream_starts_with_header(self) -> None:
        data = dirpack.build_stream(self.root)
        self.assertEqual(data[:3076], dirpack.header_bytes())
        self.assertEqual(len(data), dirpack.stream_size(dirpack.scan_dir(self.root)))

    def test_bare_stream_has_no_header(self) -> None:
        """``with_header=False`` ⇒ 直接从第一条条目开始，且长度少 3076（§2.58）。

        原版对"2 段式请求"回的就是这个形状（一手抓包 243 字节，第一段
        ``0027:zzq6:…``）。少一个字节都不行 —— 对端从第一个字节就开始解析。
        """
        root = os.path.join(self.tmp.name, "baredir")
        build_tree(root)
        entries = dirpack.scan_dir(root)

        bare = dirpack.build_stream(root, with_header=False)
        full = dirpack.build_stream(root)
        self.assertEqual(bare, full[dirpack.DIR_HEADER_SIZE:])
        self.assertTrue(bare.startswith(entries[0].encode()))
        self.assertFalse(bare.startswith(b"\x30\x3c"))
        self.assertEqual(
            dirpack.stream_size(entries, with_header=False),
            len(bare),
        )
        # 裸流仍然必须能被我们自己的解包器认出来（靠"条目形状"兜底定位）
        self.assertIsNotNone(dirpack._ENTRY_RE.match(bare))


class TestUnpack(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _pack(self, root: str) -> str:
        path = os.path.join(self.tmp.name, "tree.part")
        with open(path, "wb") as fh:
            fh.write(dirpack.build_stream(root))
        return path

    def test_round_trip_restores_tree(self) -> None:
        src = os.path.join(self.tmp.name, "src", "资料包")
        build_tree(src)
        stream = self._pack(src)

        dest = os.path.join(self.tmp.name, "dest", "资料包")
        result = dirpack.unpack_dir_stream(stream, dest)

        self.assertEqual(result.files, 4)
        self.assertEqual(result.dirs, 3)  # 子目录 / 更深一层 / 空目录（根那条不算）
        self.assertTrue(os.path.isdir(os.path.join(dest, "空目录")))
        self.assertEqual(
            read_bytes(os.path.join(dest, "子目录", "更深一层", "c.md")),
            "中文内容".encode("utf-8"),
        )
        self.assertEqual(os.path.getsize(os.path.join(dest, "a.txt")), 512)
        self.assertEqual(os.path.getsize(os.path.join(dest, "空文件.txt")), 0)

    def test_unpack_does_not_overwrite_existing_file(self) -> None:
        src = os.path.join(self.tmp.name, "src", "资料包")
        os.makedirs(src)
        with open(os.path.join(src, "同名.txt"), "wb") as fh:
            fh.write(b"new")
        stream = self._pack(src)

        dest = os.path.join(self.tmp.name, "dest", "资料包")
        os.makedirs(dest)
        with open(os.path.join(dest, "同名.txt"), "wb") as fh:
            fh.write(b"old")

        dirpack.unpack_dir_stream(stream, dest)
        self.assertEqual(read_bytes(os.path.join(dest, "同名.txt")), b"old")
        self.assertTrue(os.path.exists(os.path.join(dest, "同名(2).txt")))

    def test_path_traversal_name_is_neutralized(self) -> None:
        """名字里塞 ``..\\..\\evil`` 也只能落在目标目录内。"""
        body = (
            dirpack.header_bytes()
            + b"0001:..\\..\\evil.bin:000000003:1:14=00000000:0=16:"
            + b"evil"
            + b"001c:.:0:3:14=00000000:0=16:"
        )
        stream = os.path.join(self.tmp.name, "evil.part")
        with open(stream, "wb") as fh:
            fh.write(body)

        dest = os.path.join(self.tmp.name, "dest", "资料包")
        os.makedirs(os.path.join(self.tmp.name, "dest"))
        dirpack.unpack_dir_stream(stream, dest)
        # 反斜杠被洗成下划线 ⇒ 只能落在 dest 里，越不出去
        landing = os.path.join(dest, ".._.._evil.bin")
        self.assertTrue(os.path.exists(landing), os.listdir(dest))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.bin")))

    def test_truncated_stream_raises(self) -> None:
        src = os.path.join(self.tmp.name, "src", "资料包")
        os.makedirs(src)
        with open(os.path.join(src, "大.bin"), "wb") as fh:
            fh.write(b"X" * 4096)
        stream = self._pack(src)
        with open(stream, "r+b") as fh:
            fh.truncate(os.path.getsize(stream) - 1024)
        with self.assertRaises(OSError):
            dirpack.unpack_dir_stream(stream, os.path.join(self.tmp.name, "dest", "资料包"))

    def test_unknown_header_length_falls_back_to_scanning(self) -> None:
        """头部长度若与原版不同，靠"条目形状"也能定位到第一条。"""
        src = os.path.join(self.tmp.name, "src", "资料包")
        build_tree(src)
        stream = os.path.join(self.tmp.name, "odd.part")
        raw = dirpack.build_stream(src)
        with open(stream, "wb") as fh:
            fh.write(b"\xff" * 40 + raw[3076:])  # 换成 40 字节垃圾头
        dest = os.path.join(self.tmp.name, "dest", "资料包")
        result = dirpack.unpack_dir_stream(stream, dest)
        self.assertEqual(result.files, 4)

    def test_not_a_dir_stream(self) -> None:
        junk = os.path.join(self.tmp.name, "junk.bin")
        with open(junk, "wb") as fh:
            fh.write(b"just some bytes, no entries here")
        with self.assertRaises(ValueError):
            dirpack.unpack_dir_stream(junk, os.path.join(self.tmp.name, "dest"))
        self.assertFalse(dirpack.looks_like_dir_stream(junk))


class TestServeAndReceive(unittest.TestCase):
    """真起 FileServer / FileReceiver：一条连接把目录搬过去。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.server = FileServer(port=free_tcp_port())
        self.server.start()
        self.receiver = FileReceiver()

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _serve_dir(self, root: str) -> Attachment:
        att = Attachment(
            file_id=0x2A,
            name=os.path.basename(root),
            size=dirpack.declared_size(dirpack.scan_dir(root)),
            file_type=FileType.DIR,
        )
        self.server.register("127.0.0.1", att, root)
        return att

    def test_server_streams_whole_tree(self) -> None:
        root = os.path.join(self.tmp.name, "资料包")
        build_tree(root)
        att = self._serve_dir(root)

        request = pkt.build(
            Command.GETDIRFILES,
            sender_name="tester",
            sender_host="host",
            extra=f"1:{att.file_id:x}:0:",
        ).to_bytes() + b"\x00"

        self.assertTrue(self.server.enqueue_request("127.0.0.1", att.file_id))
        conn = socket.create_connection(("127.0.0.1", self.server.port), timeout=10)
        try:
            conn.sendall(request)
            chunks = []
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                chunks.append(data)
        finally:
            conn.close()

        payload = b"".join(chunks)
        self.assertEqual(payload, dirpack.build_stream(root))

    def test_header_is_sent_as_its_own_block(self) -> None:
        """流头部必须**单独成一次 write**（§2.57）。

        实测原版发送端（虚机原版 → 我们的接收端，zzq3，3326 字节）就是这么切的：
        头部 3076 单独一段，之后 79 / 115 / 56 各成一段。1.4.8 曾反过来"攒够
        64KB 再发、小目录整条一次写完"，那是被"条目顺序写反"污染出来的错误结论。

        这里用一个假连接直接调 `_serve_one`，把每次 `sendall` 的大小记下来 ——
        走真 socket 的话 recv 边界会被内核合并，断言必然时好时坏。
        """
        root = os.path.join(self.tmp.name, "小目录")
        build_tree(root)
        att = self._serve_dir(root)

        request = pkt.build(
            Command.GETDIRFILES,
            sender_name="tester",
            sender_host="host",
            extra=f"1:{att.file_id:x}:0:",
        ).to_bytes() + b"\x00"

        fake = _FakeConn(request)
        self.server._serve_one(fake, "127.0.0.1")

        header_len = len(dirpack.header_bytes())
        self.assertGreaterEqual(len(fake.writes), 2, "整条流被合并成了一次 write")
        self.assertEqual(
            len(fake.writes[0]), header_len,
            f"第一段应该是 {header_len} 字节的流头部，实际 {len(fake.writes[0])}",
        )
        self.assertEqual(b"".join(fake.writes), dirpack.build_stream(root))

    def _serve_with_extra(self, root: str, extra: str) -> bytes:
        """用指定形状的请求走一遍 `_serve_one`，返回对端收到的全部字节。"""
        att = self._serve_dir(root)
        request = pkt.build(
            Command.GETDIRFILES,
            sender_name="tester",
            sender_host="host",
            extra=extra.format(fid=att.file_id),
        ).to_bytes() + b"\x00"
        fake = _FakeConn(request)
        self.server._serve_one(fake, "127.0.0.1")
        return b"".join(fake.writes)

    def test_two_field_request_gets_bare_entries(self) -> None:
        """★ 2 段式请求 ⇒ 回**裸条目**，一个头部字节都不许带（§2.58）。

        一手抓包（全量 `all-all.pcapng`，成功方向）：原版接收端发的请求是
        `…:98:6adbea4a:0:`，附加段只有 ``报文号:文件号`` 两段；原版发送端回的是

            39B : 0027:zzq6:000000000:2:14=6adb798f:0=16:
            204B: 0028:a.txt:… / 0026:sub:… / 0028:b.txt:… / 001c:.:… / 001c:.:…

        共 243 字节 —— **没有** 3076 字节头部。我们以前无脑回"整条流"，
        对端从第一个条目位置解析，多出来的头部被当垃圾，直接判"共 0 个文件"。
        """
        root = os.path.join(self.tmp.name, "裸条目目录")
        build_tree(root)
        payload = self._serve_with_extra(root, "1:{fid:x}:")

        self.assertEqual(payload, dirpack.build_stream(root, with_header=False))
        self.assertTrue(
            payload.startswith(dirpack.scan_dir(root)[0].encode()),
            f"第一段应从条目开头起，实际 {payload[:48]!r}",
        )

    def test_three_field_request_keeps_header(self) -> None:
        """带偏移段的请求（我们自己的接收端就这么发）⇒ 仍回带头部的整条流。

        这是**已经验证通过**的方向（原版 → 我们，zzq3 = 3326 字节、首片正好
        3076 字节头部）。改响应形状绝不能把这条弄坏，所以单独钉一条。
        """
        root = os.path.join(self.tmp.name, "形状目录")
        build_tree(root)
        payload = self._serve_with_extra(root, "1:{fid:x}:0:")
        self.assertEqual(payload[:3076], dirpack.header_bytes())
        self.assertEqual(payload, dirpack.build_stream(root))

    def test_receiver_unpacks_directory(self) -> None:
        root = os.path.join(self.tmp.name, "资料包")
        build_tree(root)
        att = self._serve_dir(root)

        request = pkt.build(
            Command.GETDIRFILES,
            sender_name="tester",
            sender_host="host",
            extra=f"1:{att.file_id:x}:0:",
        ).to_bytes() + b"\x00"

        dest = os.path.join(self.tmp.name, "recv", "资料包")
        task = self.receiver.download(
            "127.0.0.1",
            att,
            dest,
            peer_port=self.server.port,
            request_wire=request,
            is_dir=True,
        )

        from linx.model.message import TransferState

        self.assertEqual(task.state, TransferState.DONE, task.error)
        self.assertTrue(os.path.isdir(dest))
        self.assertFalse(os.path.exists(dest + ".part"), "解包后应删掉 .part")
        self.assertEqual(
            read_bytes(os.path.join(dest, "子目录", "更深一层", "c.md")),
            "中文内容".encode("utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
