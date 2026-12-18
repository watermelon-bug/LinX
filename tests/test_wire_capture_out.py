# -*- coding: utf-8 -*-
"""§2.194 取证设施：**出站**数据报逐条落盘 + 离线复盘。

这一轮不碰任何报文形状（§2.194 明令：不许按推论改报文），只加"看得见"：

* ``UdpTransport.on_send`` —— 每条 ``sendto`` **成功之后**回调一次
  ``(字节, 目标, 端口, 单播/组播)``；
* ``LinxService._capture_outbound`` —— ``LINX_CAPTURE_OUT=1`` 时把每一条
  落到 ``<数据目录>/unknown_cmd/out/``，文件名就带序号/时刻/通道/目标/
  端口/命令号/长度；
* ``tools/_grpimg_out_report.py`` —— 把这些原件读成"每个目标收到几块、
  缺没缺、尾部多不多字节、拼回来能不能过 LZW 自检"。

判据只断言**本地可观测事实**：钩子收到什么、磁盘上写了什么、报告里有没有
那几行结论。不推测原版会不会崩（§2.158）。

跑法（tests/ 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_wire_capture_out -q
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.net.service import LinxService, outbound_command_of    # noqa: E402
from linx.net.transport import UdpTransport                      # noqa: E402
from linx.protocol import inline_image, lzw_image                # noqa: E402


class TestSendHook(unittest.TestCase):
    """钩子必须挂在**真正发出去**那一刻，且两种通道都要覆盖。"""

    def setUp(self) -> None:
        self.transport = UdpTransport(port=0)
        self.transport.start()
        self.seen: list[tuple[bytes, str, int, str]] = []
        self.transport.on_send = (
            lambda data, target, port, kind: self.seen.append(
                (data, target, port, kind)
            )
        )

    def tearDown(self) -> None:
        self.transport.stop()

    def test_unicast_datagram_is_reported(self) -> None:
        ok = self.transport.send(b"hello", "127.0.0.1", 2425)
        self.assertTrue(ok)
        self.assertEqual(len(self.seen), 1)
        data, target, port, kind = self.seen[0]
        self.assertEqual((data, target, port, kind), (b"hello", "127.0.0.1", 2425, "uni"))

    def test_failed_send_is_not_reported(self) -> None:
        """**没发出去的**不许算进"我们发了什么"。"""
        self.transport.stop()          # 套接字关掉 ⇒ sendto 必然失败
        self.assertFalse(self.transport.send(b"x", "127.0.0.1", 2425))
        self.assertEqual(self.seen, [])

    def test_multicast_datagram_is_reported(self) -> None:
        n = self.transport.send_multicast(b"grp", "226.81.9.8", 2425)
        if not n:
            self.skipTest("本机没有可用网卡，组播发不出去")
        kinds = [k for *_rest, k in self.seen]
        self.assertIn("mcast", kinds)
        data, target, port, kind = self.seen[0]
        self.assertEqual((data, target, port), (b"grp", "226.81.9.8", 2425))

    def test_hook_exception_does_not_break_sending(self) -> None:
        """取证失败绝不能影响发送（照抄入站抓包的纪律）。"""
        def boom(*_args):
            raise RuntimeError("取证炸了")

        self.transport.on_send = boom
        self.assertTrue(self.transport.send(b"still-ok", "127.0.0.1", 2425))


class TestCommandTag(unittest.TestCase):
    """抓包文件名要靠命令号分类，两种封套都得认。"""

    def test_plain_envelope(self) -> None:
        raw = b"1:12345:PC:HOST:6291648:payload"
        self.assertEqual(outbound_command_of(raw), 6291648)

    def test_group_envelope(self) -> None:
        raw = (
            b"1_lbt6_0#262272#00155D011101#0#0#104#4000#9:"
            b"1795347133:haha:DESKTOP-SG7APHV:4194339:abc"
        )
        self.assertEqual(outbound_command_of(raw), 0x00400023)

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(outbound_command_of(b"\x00\x01\x02"))


class TestOutboundCaptureFiles(unittest.TestCase):
    """``LINX_CAPTURE_OUT=1``：每条发出的数据报一份原件。"""

    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="linx_capout_home_")
        self._env = dict(os.environ)
        os.environ["LINX_HOME"] = self.home
        os.environ["LINX_CAPTURE_OUT"] = "1"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)

    def _out_dir(self) -> str:
        # ★ 1.9.98 起运行期文件统一在 <工作目录>/data 下
        return os.path.join(self.home, "data", "unknown_cmd", "out")

    def test_each_sent_datagram_lands_on_disk(self) -> None:
        svc = LinxService("PC", port=0)
        svc.transport.start()
        try:
            svc._send_to("127.0.0.1", b"1:1:PC:HOST:6291648:abc")  # noqa: SLF001
            svc._send_to("127.0.0.1", b"1:2:PC:HOST:6000000:def")  # noqa: SLF001
        finally:
            svc.transport.stop()
        files = sorted(os.listdir(self._out_dir()))
        self.assertEqual(len(files), 2, files)
        self.assertIn("cmd6000C0", files[0])
        self.assertIn("uni_127.0.0.1", files[0])
        for name in files:
            with open(os.path.join(self._out_dir(), name), "rb") as fh:
                raw = fh.read()
            self.assertTrue(raw.startswith(b"1:"), raw[:8])
        # 序号单调：文件名前缀就是发送顺序
        self.assertLess(files[0][:5], files[1][:5])

    def test_switch_off_writes_nothing(self) -> None:
        os.environ["LINX_CAPTURE_OUT"] = "0"
        svc = LinxService("PC", port=0)
        svc.transport.start()
        try:
            svc._send_to("127.0.0.1", b"1:1:PC:HOST:6291648:abc")  # noqa: SLF001
        finally:
            svc.transport.stop()
        self.assertFalse(os.path.isdir(self._out_dir()))


class TestReportTool(unittest.TestCase):
    """离线复盘工具要能从原件里读出"缺块 / 尾部字节 / LZW 自检"三件事。"""

    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="linx_capout_rep_")
        self._env = dict(os.environ)
        os.environ["LINX_HOME"] = self.home
        self.dir = os.path.join(self.home, "data", "unknown_cmd", "out")
        os.makedirs(self.dir, exist_ok=True)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)

    def _write(self, seq: int, target: str, cmd: int, raw: bytes) -> None:
        name = (
            f"{seq:05d}_232614123_uni_{target}_2425_cmd{cmd:04X}_{len(raw)}B.bin"
        )
        with open(os.path.join(self.dir, name), "wb") as fh:
            fh.write(raw)

    def _chunks(self) -> list[bytes]:
        """造一张真能过 LZW 自检的小图，切成原版形状的分块报文。"""
        w = h = 40
        stride = (w * 3 + 3) & ~3
        pixels = bytes((i * 37) & 0xFF for i in range(stride * h))
        dib = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(pixels), 0, 0, 0, 0)
        dib += pixels
        img = lzw_image.compress(dib)
        self.assertTrue(lzw_image.verify(img))
        tid = "adf37a01"
        parts = inline_image.split_group_image(img, tid, "872271e5")
        out = []
        for (h_text, blob) in parts:
            out.append(
                b"1:1:PC:HOST:6291648:" + h_text.encode() + b"\x00" + blob + b"\x00"
            )
        return out

    def test_report_finds_missing_chunk_and_extra_tail(self) -> None:
        dgs = self._chunks()
        self.assertGreaterEqual(len(dgs), 1)
        self._write(1, "172.26.50.37", 0x6000C0, dgs[0])
        if len(dgs) > 1:
            self._write(2, "172.26.50.37", 0x6000C0, dgs[-1])   # 故意漏中间块
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"
        ))
        import _grpimg_out_report as report

        read = report.load(self.dir)
        self.assertEqual(len(read), len(os.listdir(self.dir)))
        text = "\n".join(report.section_images(read))
        self.assertIn("172.26.50.37", text)
        self.assertIn("尾部字节", text)
        self.assertIn("00", text)            # 我们发出去的分块确实多带一个 0x00
        if len(dgs) > 1:
            self.assertIn("缺块", text)
        else:
            self.assertIn("拼回 LZW!", text)


if __name__ == "__main__":
    unittest.main()
