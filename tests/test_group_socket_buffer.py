# -*- coding: utf-8 -*-
"""UDP 接收缓冲：群通道必须设，而且跨平台要设得上、设不上要留痕（§2.167 / §2.169）。

## 为什么这条值得单独立个文件

Windows 会把发往**具体网卡 IP** 的单播，投给绑在该 IP 上的套接字，而不是绑
``("", 2425)`` 的主套接字（实测主套接字 0 包、群套接字 97 包）。所以对端发来的
图片分块其实**全是群通道套接字收的**。

它以前不设 ``SO_RCVBUF`` ⇒ 默认 64KB。而原版发一张 393 块的截图是在 **5 毫秒**
内喷完（7.5 万包/秒），64KB 只装得下约 97 块，其余被内核**静默丢弃**，
``netstat -s`` 还不计入"接收错误" —— 表现就是「随机收不全 / 第一张不显示」。

实测对照（``tools/_rcvbuf_lab.py``）：64KB → 97/393；4MB → 393/393。

## 1.9.29 之后这里还管什么

Windows 没有 ``net.core.rmem_max``，``SO_RCVBUF`` 想给多少给多少；**Linux 有上限
（默认 212992 字节），超了会被静默截断** —— 同一份代码在 Windows 上收得齐、
在 Linux 上照样丢块。所以缓冲设置现在走 :func:`linx.net.transport.apply_recv_buffer`：
先试 ``SO_RCVBUFFORCE``（可越过上限，需 CAP_NET_ADMIN），再退 ``SO_RCVBUF``，
**把内核回读值打进启动日志**，并用 ``LINX_UDP_RCVBUF`` 给用户一个旋钮。

跑法::

    python -m unittest tests.test_group_socket_buffer -q
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_gsock_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.net import transport as tr  # noqa: E402

#: "接收缓冲"这个设置在不同平台上的候选函数名。
#: Linux 有 ``SO_RCVBUFFORCE``（优先），Windows / macOS 只有 ``SO_RCVBUF``。
_BUFFER_OPTS = {
    getattr(socket, name)
    for name in ("SO_RCVBUF", "SO_RCVBUFFORCE")
    if hasattr(socket, name)
}


class FakeSock:
    """只记 setsockopt 调用，不碰真端口。

    ``getsockopt`` 必须实现：:func:`tr.apply_recv_buffer` 会回读并写日志，
    没有它会抛 AttributeError（实测：漏了这条，四条用例全挂在 setUp 之后）。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[int, int, object]] = []
        self.bound: list[tuple[str, int]] = []
        self.closed = False
        self.readback = 4242424

    def setsockopt(self, level: int, opt: int, value: object) -> None:
        self.calls.append((level, opt, value))

    def getsockopt(self, level: int, opt: int, buflen: int = 0) -> int:
        return self.readback

    def bind(self, addr: tuple[str, int]) -> None:
        self.bound.append(addr)

    def close(self) -> None:
        self.closed = True


class TestGroupSocketBuffer(unittest.TestCase):
    def setUp(self) -> None:
        self.made: list[FakeSock] = []
        self._orig = tr.socket.socket

        def factory(*_a, **_k):
            s = FakeSock()
            self.made.append(s)
            return s

        tr.socket.socket = factory  # type: ignore[assignment]

    def tearDown(self) -> None:
        tr.socket.socket = self._orig  # type: ignore[assignment]

    def _open(self) -> tr.UdpTransport:
        t = tr.UdpTransport(port=2425, group_channels=["226.81.9.8"])
        t._interfaces = [tr.Interface("eth", "172.19.112.1")]  # noqa: SLF001
        t._open_group_sockets()  # noqa: SLF001
        return t

    def test_group_socket_sets_a_big_receive_buffer(self) -> None:
        self._open()
        self.assertTrue(self.made, "一个群通道套接字都没创建")
        for s in self.made:
            rcv = [v for (_lvl, opt, v) in s.calls if opt in _BUFFER_OPTS]
            self.assertTrue(
                rcv, "群通道套接字没设接收缓冲 ⇒ 默认 64KB，大图必丢（§2.167）"
            )
            self.assertGreaterEqual(
                int(min(rcv)), 1 << 20,
                f"接收缓冲只有 {rcv}，装不下一张 260KB 的截图突发",
            )

    def test_group_socket_keeps_reuseaddr(self) -> None:
        """同机跑原版时要能和它共存，这个不能丢。"""
        self._open()
        for s in self.made:
            opts = [opt for (_lvl, opt, _v) in s.calls]
            self.assertIn(socket.SO_REUSEADDR, opts)

    def test_buffer_is_set_before_bind(self) -> None:
        """接收缓冲必须在 bind 之前设，之后设不生效。"""
        order: list[str] = []
        orig = tr.socket.socket

        class Ordered(FakeSock):
            def setsockopt(self, level, opt, value):  # noqa: ANN001
                if opt in _BUFFER_OPTS:
                    order.append("rcvbuf")
                super().setsockopt(level, opt, value)

            def bind(self, addr):  # noqa: ANN001
                order.append("bind")
                super().bind(addr)

        tr.socket.socket = lambda *a, **k: Ordered()  # type: ignore[assignment]
        try:
            self._open()
        finally:
            tr.socket.socket = orig  # type: ignore[assignment]
        self.assertIn("rcvbuf", order)
        self.assertLess(order.index("rcvbuf"), order.index("bind"),
                        "缓冲是在 bind 之后设的，等于没设")

    def test_main_socket_uses_the_same_path(self) -> None:
        """主套接字（单聊全靠它）也必须是"够大 + 走同一套跨平台设置"。"""
        with open(tr.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("DEFAULT_RCVBUF = 4 << 20", src)
        self.assertIn("apply_recv_buffer(sock, want", src,
                      "主套接字没走 apply_recv_buffer（跨平台截断就没人管了）")
        self.assertNotIn("SO_RCVBUF, 1 << 20", src,
                         "主套接字还是 1MB —— 1000+ 块的大图会把 1MB 也塞爆")


class TestCrossPlatformBuffer(unittest.TestCase):
    """跨平台那四条：能调、能越过上限、设不上要说话。"""

    def test_parse_size_accepts_units(self) -> None:
        cases = {
            "4M": 4 << 20,
            "4mb": 4 << 20,
            "512K": 512 << 10,
            "1G": 1 << 30,
            "1048576": 1 << 20,
            "": 0,
            "abc": 0,
        }
        for text, want in cases.items():
            self.assertEqual(tr.parse_size(text), want, f"parse_size({text!r})")

    def test_env_var_overrides_default(self) -> None:
        with patch.dict(os.environ, {"LINX_UDP_RCVBUF": "512K"}):
            self.assertEqual(tr.want_recv_buffer(), 512 << 10)
        with patch.dict(os.environ, {"LINX_UDP_RCVBUF": ""}):
            self.assertEqual(tr.want_recv_buffer(), tr.DEFAULT_RCVBUF)

    def test_env_var_garbage_falls_back(self) -> None:
        """写错了不能把缓冲弄成 0（那比默认 64KB 还糟）。"""
        with patch.dict(os.environ, {"LINX_UDP_RCVBUF": "多少合适"}):
            self.assertEqual(tr.want_recv_buffer(), tr.DEFAULT_RCVBUF)

    def test_real_socket_reads_back_at_least_the_default_floor(self) -> None:
        """真套接字上跑一遍：至少要到 64KB 以上（默认值的 1/64 都不到就是没设）。"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            got = tr.apply_recv_buffer(sock, 1 << 20, "test")
        finally:
            sock.close()
        self.assertGreater(got, 64 * 1024, f"回读只有 {got}")

    def test_linux_truncation_is_reported(self) -> None:
        """Linux 常见失败：申请 4MB、内核只给 208KB。这条必须写进日志。"""
        with patch.object(tr, "linux_rmem_max", return_value=212992):
            text = tr.describe_recv_buffer(4 << 20, 212992, "群通道")
        self.assertIn("rmem_max", text)
        self.assertIn("sysctl", text)
        self.assertIn("208KB", text)

    def test_healthy_buffer_says_nothing_alarming(self) -> None:
        with patch.object(tr, "linux_rmem_max", return_value=0):
            text = tr.describe_recv_buffer(4 << 20, 4 << 20, "主套接字")
        self.assertNotIn("⚠", text)
        self.assertIn("主套接字", text)


if __name__ == "__main__":
    unittest.main()
