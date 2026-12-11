"""TCP 文件传输测试：真实建立连接、真实落盘。

覆盖：
  * FileServer 登记 -> enqueue -> 接受连接 -> 推完数据
  * FileReceiver 下载 -> .part 临时文件 -> 原子改名
  * 长度校验失败时的清理（不留半个文件）
  * 文件名安全化（路径穿越 / Windows 非法字符 / 保留设备名）
  * 同名文件自动追加 (1)
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.model.message import Direction, TransferState, TransferTask  # noqa: E402
from linx.net.transfer import (  # noqa: E402
    LIMIT_RANGE,
    FileReceiver,
    FileServer,
    _Throttle,
    _parse_offset,
    limit_to_delay,
    safe_local_name,
    safe_relative_path,
    unique_path,
    unique_relative_path,
)
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.protocol.constants import TRANSFER_CHUNK_BYTES  # noqa: E402


def free_tcp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def wait_for(predicate, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestFileTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.port = free_tcp_port()
        self.server = FileServer(port=self.port)
        self.done: list = []
        self.server.on_done = self.done.append
        self.server.start()
        self.addCleanup(self.server.stop)

    def _make_source(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as fh:
            fh.write(os.urandom(size))
        return path

    def test_send_and_receive(self) -> None:
        src = self._make_source("payload.bin", 300 * 1024)
        size = os.path.getsize(src)
        att = Attachment(file_id=0x11, name="payload.bin", size=size)

        # 发送侧登记，并模拟收到对方的 GETFILEDATA
        self.server.register("127.0.0.1", att, src)
        self.assertTrue(self.server.enqueue_request("127.0.0.1", 0x11))

        # 接收侧主动拉取
        receiver = FileReceiver()
        target = os.path.join(self.tmp.name, "received.bin")
        task = receiver.download("127.0.0.1", att, target, peer_port=self.port)

        self.assertEqual(task.state, TransferState.DONE, task.error)
        self.assertEqual(task.transferred, size)
        self.assertTrue(os.path.exists(target))
        with open(src, "rb") as f1, open(target, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())
        # 临时文件必须已经被清掉
        self.assertFalse(os.path.exists(target + ".part"))
        self.assertTrue(wait_for(lambda: len(self.done) >= 1), "on_done 未触发")

    @staticmethod
    def _request_wire(file_id: int, packet_no: int = 0x2A, offset: int = 0) -> bytes:
        """照参考实现构造一条 TCP 请求报文（三个值都是十六进制 + 尾随 NUL）。"""
        from linx.protocol import packet as pkt
        from linx.protocol.constants import Command

        p = pkt.Packet(
            packet_no=packet_no,
            command=int(Command.GETFILEDATA),
            sender_name="tester",
            sender_host="host",
            extra=f"{packet_no:x}:{file_id:x}:{offset:x}",
        )
        return p.to_bytes() + b"\x00"

    def test_tcp_request_only_client_gets_file(self) -> None:
        """只发 TCP 请求、**不发** UDP GETFILEDATA —— 也必须能取到文件。

        这正是飞秋取文件的方式：它的发送侧 ``accept`` 之后第一件事就是
        ``recv`` 这条请求报文，靠它才知道该推哪个文件。我们此前在 TCP 上
        什么都不发，于是两边互等至超时 —— 现象就是"文件邀约收得到
        （UDP 阶段正常），文件却永远传不完（TCP 阶段死等）"。
        """
        src = self._make_source("tcp-only.bin", 64 * 1024)
        size = os.path.getsize(src)
        att = Attachment(file_id=0x77, name="tcp-only.bin", size=size)
        # 只 register，**刻意不 enqueue** —— 模拟"对端不发 UDP 请求"
        self.server.register("127.0.0.1", att, src)

        receiver = FileReceiver()
        target = os.path.join(self.tmp.name, "tcp-only-out.bin")
        task = receiver.download(
            "127.0.0.1",
            att,
            target,
            peer_port=self.port,
            request_wire=self._request_wire(0x77),
        )

        self.assertEqual(task.state, TransferState.DONE, task.error)
        self.assertEqual(task.transferred, size)
        with open(src, "rb") as f1, open(target, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_tcp_request_hex_file_id_is_understood(self) -> None:
        """文件号按十六进制写在请求里，发送侧必须解得出来。

        回归点：参考实现用粘性的 ``std::hex`` 输出三个值，如果我们按
        十进制读，文件号 ``0x77`` 会被当成 77 而查不到登记表。
        """
        src = self._make_source("hexid.bin", 4096)
        att = Attachment(file_id=0x77, name="hexid.bin", size=4096)
        self.server.register("127.0.0.1", att, src)

        receiver = FileReceiver()
        target = os.path.join(self.tmp.name, "hexid-out.bin")
        # extra 里写的是 "77"（十六进制）而不是 "119"（十进制）
        task = receiver.download(
            "127.0.0.1",
            att,
            target,
            peer_port=self.port,
            request_wire=self._request_wire(0x77),
        )
        self.assertEqual(task.state, TransferState.DONE, task.error)

    def test_size_mismatch_cleans_up(self) -> None:
        """对方声称 1MB 但只发了 100 字节 —— 不能留下半个文件当成品。"""
        src = self._make_source("short.bin", 100)
        att_offer = Attachment(file_id=0x22, name="short.bin", size=1024 * 1024)

        self.server.register("127.0.0.1", att_offer, src)
        self.server.enqueue_request("127.0.0.1", 0x22)

        receiver = FileReceiver()
        target = os.path.join(self.tmp.name, "out.bin")
        task = receiver.download("127.0.0.1", att_offer, target, peer_port=self.port)

        self.assertEqual(task.state, TransferState.FAILED)
        self.assertFalse(os.path.exists(target), "不该产出成品文件")
        self.assertFalse(os.path.exists(target + ".part"), "临时文件应被清理")

    def test_unknown_file_id_refused(self) -> None:
        att = Attachment(file_id=0x99, name="nope.txt", size=1)
        # 没有 register 就 enqueue，应当失败
        self.assertFalse(self.server.enqueue_request("127.0.0.1", 0x99))
        _ = att

    def test_release_removes_registration(self) -> None:
        src = self._make_source("r.bin", 10)
        att = Attachment(file_id=0x33, name="r.bin", size=10)
        self.server.register("127.0.0.1", att, src)
        self.server.release("127.0.0.1", 0x33)
        self.assertFalse(self.server.enqueue_request("127.0.0.1", 0x33))

    def test_connection_without_request_is_closed(self) -> None:
        """没有任何待发请求时的裸连接不应把服务搞崩。"""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        try:
            time.sleep(0.2)
            # 服务端应立即关闭；这里读不到数据即可
            s.settimeout(1.0)
            self.assertEqual(s.recv(16), b"")
        finally:
            s.close()
        # 服务仍然可用
        src = self._make_source("after.bin", 64)
        att = Attachment(file_id=0x44, name="after.bin", size=64)
        self.server.register("127.0.0.1", att, src)
        self.assertTrue(self.server.enqueue_request("127.0.0.1", 0x44))

    def test_progress_callback_fires(self) -> None:
        src = self._make_source("big.bin", 2 * 1024 * 1024)
        size = os.path.getsize(src)
        att = Attachment(file_id=0x55, name="big.bin", size=size)
        self.server.register("127.0.0.1", att, src)
        self.server.enqueue_request("127.0.0.1", 0x55)

        seen: list[int] = []
        receiver = FileReceiver()
        receiver.on_progress = lambda t: seen.append(t.transferred)
        target = os.path.join(self.tmp.name, "big_out.bin")
        task = receiver.download("127.0.0.1", att, target, peer_port=self.port)

        self.assertEqual(task.state, TransferState.DONE, task.error)
        self.assertTrue(seen, "没有进度回调")
        self.assertEqual(seen, sorted(seen), "进度必须单调递增")


class TestNameSafety(unittest.TestCase):
    def test_path_traversal_stripped(self) -> None:
        self.assertEqual(safe_local_name("../../etc/passwd"), "passwd")
        self.assertEqual(safe_local_name(r"..\..\Windows\System32\cmd.exe"), "cmd.exe")
        self.assertEqual(safe_local_name("/absolute/path/x.txt"), "x.txt")

    def test_windows_illegal_chars(self) -> None:
        name = safe_local_name('a<b>c:d"e|f?g*h.txt')
        for ch in '<>:"|?*':
            self.assertNotIn(ch, name)
        self.assertTrue(name.endswith(".txt"))

    def test_reserved_device_names(self) -> None:
        self.assertTrue(safe_local_name("CON").startswith("_"))
        self.assertTrue(safe_local_name("com1.txt").startswith("_"))
        self.assertFalse(safe_local_name("console.txt").startswith("_"))

    def test_control_chars_removed(self) -> None:
        self.assertEqual(safe_local_name("a\x00b\x1fc.txt"), "abc.txt")

    def test_empty_becomes_unnamed(self) -> None:
        self.assertEqual(safe_local_name(""), "unnamed")
        self.assertEqual(safe_local_name("///"), "unnamed")

    def test_long_name_truncated(self) -> None:
        long_name = "x" * 400 + ".txt"
        out = safe_local_name(long_name)
        self.assertLessEqual(len(out), 200)
        self.assertTrue(out.endswith(".txt"))


class TestUniquePath(unittest.TestCase):
    def test_appends_counter(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            first = unique_path(d, "a.txt")
            self.assertEqual(os.path.basename(first), "a.txt")
            open(first, "w").close()

            second = unique_path(d, "a.txt")
            self.assertEqual(os.path.basename(second), "a (1).txt")
            open(second, "w").close()

            third = unique_path(d, "a.txt")
            self.assertEqual(os.path.basename(third), "a (2).txt")


class TestRelativePath(unittest.TestCase):
    """目录传输必须保留子目录层级 —— 压平会导致重名互相覆盖、结构全丢。"""

    def test_structure_preserved(self) -> None:
        self.assertEqual(safe_relative_path("资料包/a.txt"), "资料包/a.txt")
        self.assertEqual(
            safe_relative_path("包/子目录/更深/x.txt"), "包/子目录/更深/x.txt"
        )

    def test_backslashes_normalized(self) -> None:
        self.assertEqual(safe_relative_path(r"包\子\a.txt"), "包/子/a.txt")

    def test_traversal_segments_dropped(self) -> None:
        self.assertEqual(safe_relative_path("../../etc/passwd"), "etc/passwd")
        self.assertEqual(safe_relative_path("./a/./b.txt"), "a/b.txt")
        self.assertEqual(safe_relative_path("包/../../逃逸.txt"), "包/逃逸.txt")

    def test_absolute_like_path_made_relative(self) -> None:
        self.assertEqual(safe_relative_path("/etc/hosts"), "etc/hosts")

    def test_each_segment_sanitized(self) -> None:
        out = safe_relative_path("包/con/*非法?.txt")
        segments = out.split("/")
        self.assertEqual(len(segments), 3, "层级不能被改变")
        self.assertEqual(segments[0], "包")
        self.assertEqual(segments[1], "_con", "保留设备名要加前缀")
        self.assertNotIn("?", out)
        self.assertNotIn("*", out)

    def test_empty_falls_back(self) -> None:
        self.assertEqual(safe_relative_path(""), "")

    def test_unique_relative_path_creates_distinct_targets(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p1 = unique_relative_path(d, "包/a.txt")
            self.assertEqual(
                os.path.relpath(p1, d).replace(os.sep, "/"), "包/a.txt"
            )
            os.makedirs(os.path.dirname(p1), exist_ok=True)
            open(p1, "w").close()

            p2 = unique_relative_path(d, "包/a.txt")
            self.assertEqual(
                os.path.relpath(p2, d).replace(os.sep, "/"), "包/a (1).txt"
            )

    def test_unique_relative_path_single_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = unique_relative_path(d, "a.txt")
            self.assertEqual(p, os.path.join(d, "a.txt"))


class TestSpeedLimit(unittest.TestCase):
    """发送限速（对应原版「文件传送监视」窗的「限速值 / 应用限速值」）。

    原版那个控件的提示是 ``发送文件网速限制(0-10000,0不限制,值越大速度越小)``
    —— 它是**延迟参数**不是字节速率，所以这里测的核心是两条：
      ① 参数越大延迟越大（方向不能反）；
      ② 限速真的作用在**发送循环**里（不是只改了个变量没人读）。
    """

    def test_zero_means_no_delay(self) -> None:
        self.assertEqual(limit_to_delay(0), 0.0)
        self.assertEqual(limit_to_delay(-100), 0.0)

    def test_delay_grows_with_value(self) -> None:
        values = [0, 1, 100, 2500, 5000, 7500, 10000]
        delays = [limit_to_delay(v) for v in values]
        self.assertEqual(delays, sorted(delays), "值越大延迟必须越大（值越大速度越小）")
        self.assertGreater(delays[-1], delays[-2])

    def test_out_of_range_and_garbage(self) -> None:
        # 超过上界按上界算（原版编辑框就是 0~10000）
        self.assertEqual(limit_to_delay(999999), limit_to_delay(LIMIT_RANGE))
        # 非数字不能炸，退化成"不限速"
        self.assertEqual(limit_to_delay("abc"), 0.0)
        self.assertEqual(limit_to_delay(None), 0.0)

    def test_throttle_interval_is_steady(self) -> None:
        """稳态下每块间隔 ≈ delay（4 次等待 → 4×delay）。"""
        throttle = _Throttle(LIMIT_RANGE)
        self.assertTrue(throttle.active)
        start = time.monotonic()
        for _ in range(5):
            throttle.wait()
        elapsed = time.monotonic() - start
        expected = 4 * throttle.delay
        self.assertGreaterEqual(elapsed, expected * 0.9)
        self.assertLess(elapsed, expected + 0.25)

    def test_throttle_disabled_is_free(self) -> None:
        throttle = _Throttle(0)
        self.assertFalse(throttle.active)
        start = time.monotonic()
        for _ in range(200):
            throttle.wait()
        self.assertLess(time.monotonic() - start, 0.05, "不限速时不许有任何等待")

    def test_throttle_reads_provider_every_chunk(self) -> None:
        """§2.31 回归：**正在传输**时改限速必须生效。

        曾经 ``_Throttle(self._limit)`` 在连接建立那一刻快照限速值，
        循环里不再读 —— 用户实测"开始传输后再调整限速没用了"，
        而 ``set_rate_limit`` 的 docstring 一直声称"正在传输立即生效"
        （注释与行为不符）。现在 provider 每块重读。
        """
        current = 0
        throttle = _Throttle(0, lambda: current)
        self.assertFalse(throttle.active, "初始 0 = 不限速")

        current = LIMIT_RANGE          # 用户中途把限速调到最大
        throttle.wait()
        self.assertTrue(throttle.active, "provider 的最新值下一块就要生效")

        current = 0                    # 中途改回 0 = 不限，也要立即生效
        throttle.wait()
        self.assertFalse(throttle.active, "改回 0 后不许再等")

    def test_throttle_without_provider_keeps_snapshot(self) -> None:
        """不给 provider 就保持旧行为（快照），已有调用点不受影响。"""
        throttle = _Throttle(LIMIT_RANGE)
        throttle.set_limit(0)
        self.assertFalse(throttle.active)

    def test_throttle_does_not_accumulate_debt(self) -> None:
        """★ 回归：卡顿一次之后不许把后面几十块的等待全部免掉。

        如果 wait() 写成 ``next += delay`` 的无条件累加，一次 2 秒的系统卡顿
        会留下 2 秒"欠债"，后面 8 块的等待全被吞掉 —— 限速形同虚设。
        """
        throttle = _Throttle(LIMIT_RANGE)   # delay = 0.25
        throttle.wait()
        time.sleep(0.7)                     # 假装这一块传输本身很慢
        start = time.monotonic()
        throttle.wait()
        throttle.wait()
        self.assertGreaterEqual(
            time.monotonic() - start, 0.2, "欠债必须丢掉，后面照常等"
        )

    def test_server_clamps_limit(self) -> None:
        server = FileServer(port=free_tcp_port())
        self.assertEqual(server.rate_limit, 0)
        server.set_rate_limit(12345)
        self.assertEqual(server.rate_limit, LIMIT_RANGE)
        server.set_rate_limit(-5)
        self.assertEqual(server.rate_limit, 0)
        server.set_rate_limit("nonsense")
        self.assertEqual(server.rate_limit, 0)

    def test_send_loop_actually_slows_down(self) -> None:
        """★ 真测一次：限速打开后，发送确实变慢，且数据一字节不少。

        只改一个没人读的变量是很容易犯的错（"界面能调但没效果"），
        所以这里量的是**墙钟时间**。
        """
        with tempfile.TemporaryDirectory() as tmp:
            payload = os.urandom(TRANSFER_CHUNK_BYTES * 3 + 1234)  # 4 块
            src = os.path.join(tmp, "big.bin")
            with open(src, "wb") as fh:
                fh.write(payload)

            port = free_tcp_port()
            server = FileServer(port=port)
            server.set_rate_limit(LIMIT_RANGE)      # 每块 0.25s → 3 次等待
            server.start()
            self.addCleanup(server.stop)

            att = Attachment(file_id=0x11, name="big.bin", size=len(payload))
            server.register("127.0.0.1", att, src)
            self.assertTrue(server.enqueue_request("127.0.0.1", 0x11))

            start = time.monotonic()
            got = _pull(port, len(payload))
            elapsed = time.monotonic() - start

            self.assertEqual(len(got), len(payload), "限速不能丢数据")
            self.assertEqual(got, payload)
            self.assertGreaterEqual(
                elapsed, 0.45, f"限速值 {LIMIT_RANGE} 下 4 块至少该等 0.75s*0.6，实测 {elapsed:.3f}s"
            )

    def test_unlimited_send_is_fast(self) -> None:
        """对照组：不限速时同一个文件必须明显更快 —— 否则上面那条测的不是限速。"""
        with tempfile.TemporaryDirectory() as tmp:
            payload = os.urandom(TRANSFER_CHUNK_BYTES * 3 + 1234)
            src = os.path.join(tmp, "big.bin")
            with open(src, "wb") as fh:
                fh.write(payload)

            port = free_tcp_port()
            server = FileServer(port=port)          # 默认 0 = 不限速
            server.start()
            self.addCleanup(server.stop)

            att = Attachment(file_id=0x12, name="big.bin", size=len(payload))
            server.register("127.0.0.1", att, src)
            self.assertTrue(server.enqueue_request("127.0.0.1", 0x12))

            start = time.monotonic()
            got = _pull(port, len(payload))
            elapsed = time.monotonic() - start
            self.assertEqual(got, payload)
            self.assertLess(elapsed, 0.5, "本机回环传 200KB 不该慢到这个地步")


class TestEta(unittest.TestCase):
    """剩余时间（官网 2012-07-16 版列的"传输剩余时间"）。"""

    def _task(self, size: int, transferred: int, elapsed: float, state=TransferState.ACTIVE):
        att = Attachment(file_id=1, name="a.bin", size=size)
        task = TransferTask(
            peer_ip="127.0.0.1",
            attachment=att,
            direction=Direction.OUT,
            state=state,
            started_at=time.time() - elapsed,
        )
        task.transferred = transferred
        return task

    def test_eta_from_average_speed(self) -> None:
        # 2 秒传了 500KB（250KB/s），还剩 500KB → 约 2 秒
        task = self._task(1_000_000, 500_000, 2.0)
        self.assertAlmostEqual(task.eta_seconds, 2.0, delta=0.3)
        self.assertEqual(task.describe_eta(), "2 秒")

    def test_done_has_no_eta(self) -> None:
        task = self._task(1000, 1000, 1.0, state=TransferState.DONE)
        self.assertEqual(task.eta_seconds, 0.0)
        self.assertEqual(task.describe_eta(), "-")

    def test_not_started_has_no_eta(self) -> None:
        task = self._task(1000, 0, 0.0)
        self.assertEqual(task.describe_eta(), "-")

    def test_unknown_size_has_no_eta(self) -> None:
        task = self._task(0, 100, 1.0)
        self.assertEqual(task.describe_eta(), "-")

    def test_minutes_and_hours_format(self) -> None:
        # 100 秒 → 分秒
        task = self._task(200, 100, 1.0)     # 100 B/s 剩 100 B → 1s
        self.assertEqual(task.describe_eta(), "1 秒")
        task = self._task(10_000, 1_000, 1.0)   # 9000 B / 1000 B/s = 9s
        self.assertEqual(task.describe_eta(), "9 秒")
        task = self._task(1_000_000, 1_000, 1.0)  # 999s ≈ 16 分 39 秒
        self.assertEqual(task.describe_eta(), "16 分 39 秒")
        task = self._task(100_000_000, 1_000, 1.0)  # 99999s ≈ 27 时 46 分
        self.assertEqual(task.describe_eta(), "27 时 46 分")


class TestResumeOffset(unittest.TestCase):
    """断点续传里的**起始偏移**（TCP 请求报文第三个值）。

    ★ 这一位以前是被**整个忽略**的 —— 发送侧只读 ``fields[1]`` 当文件号。
    当时没有任何代码路径会让 offset > 0，所以这个 bug 一直不可见；
    一旦接上"接收侧从 ``.part`` 续传"，后果是**文件悄悄坏掉**：
    对端把整个文件从第 0 字节重发一遍，接收侧却按"从中间接着写"追加，
    长度校验还照样通过（因为总数对得上）。
    """

    def test_parse_offset_hex_first(self) -> None:
        self.assertEqual(_parse_offset("1000", 1024 * 1024), 0x1000)
        self.assertEqual(_parse_offset("0", 100), 0)
        self.assertEqual(_parse_offset("", 100), 0)
        self.assertEqual(_parse_offset("\x00", 100), 0)

    def test_parse_offset_decimal_when_hex_out_of_range(self) -> None:
        """十六进制读越界时退回十进制 —— 判据是"起点必须落在 [0, size) 内"。"""
        # "1048576" 按十六进制读 = 16.7 MB，对 2 MB 的文件越界；按十进制读 = 1 MB 合法
        self.assertEqual(_parse_offset("1048576", 2 * 1024 * 1024), 1_048_576)

    def test_parse_offset_rejects_out_of_range(self) -> None:
        # 两个进制都越界 ⇒ 当成"没有续传"，绝不能返回一个越界的起点
        self.assertEqual(_parse_offset("ffffffff", 1024), 0)
        self.assertEqual(_parse_offset("-1", 1024), 0)
        self.assertEqual(_parse_offset("abc", 1024), 0)
        # size 未知（0）时也不猜
        self.assertEqual(_parse_offset("100", 0), 0)

    def test_sender_honours_offset(self) -> None:
        """对端要求"从第 N 字节开始发"，发出来的就必须**只有后半段**。"""
        with tempfile.TemporaryDirectory() as tmp:
            payload = bytes(range(256)) * 64          # 16 KB，内容可定位
            src = os.path.join(tmp, "resume.bin")
            with open(src, "wb") as fh:
                fh.write(payload)

            port = free_tcp_port()
            server = FileServer(port=port)
            server.start()
            self.addCleanup(server.stop)

            att = Attachment(file_id=0x55, name="resume.bin", size=len(payload))
            server.register("127.0.0.1", att, src)
            self.assertTrue(server.enqueue_request("127.0.0.1", 0x55))

            offset = 5000
            got = _pull_request(
                port,
                TestFileTransfer._request_wire(0x55, offset=offset),
                expect=len(payload) - offset,
            )
            self.assertEqual(got, payload[offset:], "必须只发后半段，且从正确位置开始")

    def test_offset_beyond_size_sends_whole_file(self) -> None:
        """越界的起点要退化成"从头传"，而不是发 0 字节。"""
        with tempfile.TemporaryDirectory() as tmp:
            payload = os.urandom(4096)
            src = os.path.join(tmp, "whole.bin")
            with open(src, "wb") as fh:
                fh.write(payload)

            port = free_tcp_port()
            server = FileServer(port=port)
            server.start()
            self.addCleanup(server.stop)

            att = Attachment(file_id=0x56, name="whole.bin", size=len(payload))
            server.register("127.0.0.1", att, src)
            self.assertTrue(server.enqueue_request("127.0.0.1", 0x56))

            got = _pull_request(
                port,
                TestFileTransfer._request_wire(0x56, offset=999999),
                expect=len(payload),
            )
            self.assertEqual(got, payload)

    def test_receiver_keeps_part_on_failure_above_threshold(self) -> None:
        """★ 失败也留 ``.part``（仅当文件大于阈值）—— 断点续传真正的用武之地
        是"网络中断"，而那走的是 FAILED 不是用户取消。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "short.bin")
            with open(src, "wb") as fh:
                fh.write(b"x" * 100)

            port = free_tcp_port()
            server = FileServer(port=port)
            server.start()
            self.addCleanup(server.stop)

            # 声称 4 MB、实际只有 100 字节 ⇒ 必然长度不符 ⇒ FAILED
            att = Attachment(file_id=0x57, name="short.bin", size=4 * 1024 * 1024)
            server.register("127.0.0.1", att, src)
            server.enqueue_request("127.0.0.1", 0x57)

            receiver = FileReceiver()
            receiver.resume_min_bytes = 1024 * 1024      # 阈值 1M
            target = os.path.join(tmp, "out.bin")
            task = receiver.download("127.0.0.1", att, target, peer_port=port)

            self.assertEqual(task.state, TransferState.FAILED)
            self.assertFalse(os.path.exists(target), "不该产出成品文件")
            self.assertTrue(
                os.path.exists(target + ".part"),
                "大于阈值且已收到数据 ⇒ 必须保留断点",
            )
            self.assertEqual(os.path.getsize(target + ".part"), 100)

    def test_receiver_drops_part_on_failure_below_threshold(self) -> None:
        """小文件失败不留断点（与老行为一致）—— 重传一次比维护断点划算。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "tiny.bin")
            with open(src, "wb") as fh:
                fh.write(b"y" * 100)

            port = free_tcp_port()
            server = FileServer(port=port)
            server.start()
            self.addCleanup(server.stop)

            att = Attachment(file_id=0x58, name="tiny.bin", size=2 * 1024 * 1024)
            server.register("127.0.0.1", att, src)
            server.enqueue_request("127.0.0.1", 0x58)

            receiver = FileReceiver()
            receiver.resume_min_bytes = 4 * 1024 * 1024      # 阈值比文件大
            target = os.path.join(tmp, "tiny-out.bin")
            receiver.download("127.0.0.1", att, target, peer_port=port)

            self.assertFalse(os.path.exists(target + ".part"))


def _pull(port: int, expect: int, timeout: float = 20.0) -> bytes:
    """裸连上去把数据收干净（本测试只关心"慢不慢、全不全"）。"""
    conn = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        conn.settimeout(timeout)
        buf = bytearray()
        while len(buf) < expect:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)
    finally:
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()


def _pull_request(
    port: int, request: bytes, expect: int, timeout: float = 20.0
) -> bytes:
    """裸连接 + **先发请求报文**再收数据（发送侧 accept 后第一件事就是 recv）。"""
    conn = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        conn.settimeout(timeout)
        conn.sendall(request)
        buf = bytearray()
        while len(buf) < expect:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)
    finally:
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()



class TestPrimaryMacSelection(unittest.TestCase):
    """★★ 1.9.97（§2.263）：身份 MAC 的选择顺序必须是 有线 → 无线 → 虚拟。

    用户现场实测：同一台机器先后报过三个 MAC，飞秋缓存里同一 IP 挂着
    三条不同身份，于是要求公钥验证（0x72）并拒绝投递消息。
    """

    def _pick(self, ifaces, egress=""):
        """ifaces: [(名字, [IPv4...], MAC, up)]，返回选中的 MAC。"""
        from types import SimpleNamespace
        from unittest.mock import patch

        from linx.net import transport as tp

        addrs, stats = {}, {}
        for name, ips, mac, up in ifaces:
            addrs[name] = [
                SimpleNamespace(family=socket.AF_INET, address=ip) for ip in ips
            ] + [SimpleNamespace(family=17, address=mac)]
            stats[name] = SimpleNamespace(isup=up)
        fake_psutil = SimpleNamespace(
            AF_LINK=17,
            net_if_addrs=lambda: addrs,
            net_if_stats=lambda: stats,
        )
        with patch.object(tp, "_HAS_PSUTIL", True), \
             patch.object(tp, "psutil", fake_psutil), \
             patch.object(tp, "_egress_ip", lambda: egress):
            return tp.primary_mac()

    def test_wired_wins_over_wifi_and_virtual(self) -> None:
        mac = self._pick([
            ("eth0", ["192.168.1.10"], "AAAAAAAAAAAA", True),
            ("wlan0", ["192.168.1.11"], "BBBBBBBBBBBB", True),
            ("vethernet (default switch)", ["172.28.0.1"], "CCCCCCCCCCCC", True),
        ])
        self.assertEqual(mac, "AAAAAAAAAAAA")

    def test_unplugged_wired_falls_back_to_wifi(self) -> None:
        """网线没插 ⇒ 有线只剩 169.254 链路本地地址 ⇒ 必须用无线。"""
        mac = self._pick([
            ("eth0", ["169.254.59.22"], "AAAAAAAAAAAA", True),
            ("wlan0", ["192.168.1.11"], "BBBBBBBBBBBB", True),
        ])
        self.assertEqual(mac, "BBBBBBBBBBBB")

    def test_down_interface_is_skipped(self) -> None:
        mac = self._pick([
            ("eth0", ["192.168.1.10"], "AAAAAAAAAAAA", False),
            ("wlan0", ["192.168.1.11"], "BBBBBBBBBBBB", True),
        ])
        self.assertEqual(mac, "BBBBBBBBBBBB")

    def test_virtual_is_last_resort(self) -> None:
        mac = self._pick([
            ("vethernet (default switch)", ["172.28.0.1"], "CCCCCCCCCCCC", True),
        ])
        self.assertEqual(mac, "CCCCCCCCCCCC")

    def test_prefers_egress_interface_within_same_kind(self) -> None:
        mac = self._pick([
            ("eth0", ["192.168.1.10"], "AAAAAAAAAAAA", True),
            ("eth1", ["10.0.0.5"], "DDDDDDDDDDDD", True),
        ], egress="10.0.0.5")
        self.assertEqual(mac, "DDDDDDDDDDDD", "同是有线时优先默认出口那块")

    def test_nothing_connected_falls_back_to_uuid(self) -> None:
        from unittest.mock import patch

        from linx.net import transport as tp

        with patch.object(tp, "mac_candidates", lambda: []), \
             patch("uuid.getnode", return_value=0x1234567890AB):
            self.assertEqual(tp.primary_mac(), "1234567890AB")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestReceiverAcceptsGrowingFile(unittest.TestCase):
    """★★ 1.10.11（用户 2026-12-11 真机）：deepin 虚机发 linx.log 到本机收不下来。

    报错原文：``接收长度不符：期望 10544 字节，实际 11284 字节``。
    原因是发送侧读的是一个**正在增长的日志**：邀约里写的是点发送那一刻的大小，
    真正读盘时它又长了 740 字节。旧逻辑"多一个字节就判失败"，直接把 .part 删掉。

    新语义：**多收按邀约长度截断**，只有少收才算失败（少收那条由
    ``test_size_mismatch_cleans_up`` 守着）。
    """

    def test_extra_bytes_are_truncated_not_failed(self) -> None:
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        payload = b"A" * 11284          # 对端实际发了 11284
        declared = 10544                # 邀约里声明 10544

        def serve() -> None:
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.sendall(payload)
            finally:
                srv.close()

        threading.Thread(target=serve, daemon=True).start()

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "grow.log")
            att = Attachment(file_id=0x33, name="grow.log", size=declared)
            task = FileReceiver().download(
                "127.0.0.1", att, target, peer_port=port, timeout=10.0
            )
            self.assertEqual(task.state, TransferState.DONE, task.error)
            self.assertTrue(os.path.exists(target))
            self.assertEqual(os.path.getsize(target), declared,
                             "多收的部分必须按邀约长度截掉")
            self.assertFalse(os.path.exists(target + ".part"))
