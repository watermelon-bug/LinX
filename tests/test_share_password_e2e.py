"""端到端：**两台真的「LinX」**在 127.0.0.1 上走一遍共享密码（§2.85 ⑬）。

为什么要有这一组：单测只证明"我 encode 的我自己 decode 得出来"，而用户报的是
**跨进程**的行为 ——「我输对了密码还报密码不对」。这条链路要经过：
``0x92`` 打包 → UDP → 对端按命令分流 → 附加段切分 → 逐段比密码 → 回清单 →
这边的 ``0x7C/0x94/0x90`` 三条应答归并。任何一环错，这里都会红。

跑法::

    python -m unittest tests.test_share_password_e2e -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _ports import free_udp_port  # noqa: E402
from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model import share_proto as fs  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol.constants import Command  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

PASSWORD = "123456"


def wait_for(predicate, timeout: float = 6.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class SharePasswordPair:
    """A 共享一个目录（默认设了密码）；B 是去访问的那一方。"""

    def __init__(self, *, share: bool = True, password: str = PASSWORD) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.shared = os.path.join(self.tmp.name, "soft")
        os.makedirs(os.path.join(self.shared, "sub"))
        with open(os.path.join(self.shared, "a.txt"), "w", encoding="utf-8") as fp:
            fp.write("hello")

        self.port_a = free_udp_port()
        self.port_b = free_udp_port()

        settings_a = Settings(user_name="Alice", port=self.port_a)
        settings_a.share_enabled = share
        settings_a.share_items = [self.shared] if share else []
        settings_a.share_password = password
        settings_b = Settings(user_name="Bob", port=self.port_b)

        self.logs: list[str] = []
        self.b_errors: list[tuple[str, str]] = []
        self.b_lists: list[tuple[str, list]] = []
        self.a_errors: list[tuple[str, str]] = []

        self.a = LinxEngine(
            settings_a,
            history=History(os.path.join(self.tmp.name, "a.db")),
            host_name="host-a",
            callbacks=EngineCallbacks(
                log=self.logs.append,
                share_error=lambda ip, code: self.a_errors.append((ip, code)),
            ),
        )
        self.b = LinxEngine(
            settings_b,
            history=History(os.path.join(self.tmp.name, "b.db")),
            host_name="host-b",
            callbacks=EngineCallbacks(
                log=self.logs.append,
                share_error=lambda ip, code: self.b_errors.append((ip, code)),
                share_list=lambda ip, entries: self.b_lists.append((ip, entries)),
            ),
        )
        self.a.start()
        self.b.start()
        self.handshake()

    # ---- 夹具 ----

    def handshake(self) -> None:
        """A 单播 ``BR_ENTRY`` 给 B，双方进入对方的在线表（拿到对方的**源端口**）。"""
        entry = pkt.build(
            Command.BR_ENTRY,
            sender_name=self.a.service.user_name,
            sender_host=self.a.service.host_name,
            extra=self.a.service._build_entry_extra(0),   # noqa: SLF001
        )
        self.a.service.transport.send(entry.to_bytes(), "127.0.0.1", self.port_b)
        if not wait_for(
            lambda: "127.0.0.1" in self.a.service.peers
            and "127.0.0.1" in self.b.service.peers
        ):
            raise AssertionError("BR_ENTRY / ANSENTRY 握手未完成")

    def close(self) -> None:
        for engine in (self.a, self.b):
            try:
                engine.stop()
            except Exception:                       # noqa: BLE001 - 清理不掩盖断言
                pass
        self.tmp.cleanup()


class TestSharePasswordRoundTrip(unittest.TestCase):
    def setUp(self) -> None:
        self.pair = SharePasswordPair()
        self.addCleanup(self.pair.close)

    def names_of_last_list(self) -> list[str]:
        return [str(e.get("name")) for e in (self.pair.b_lists[-1][1] if self.pair.b_lists else [])]

    def test_correct_password_gets_the_list(self) -> None:
        """用户场景：对面共享设了密码，我输**对的**密码 → 必须拿到清单。

        回归：这条挂掉就说明"输对了还报错"，正是用户投诉的那句。
        """
        pair = self.pair
        self.assertTrue(pair.b.request_share_list("127.0.0.1", need_password=True))
        self.assertTrue(
            wait_for(lambda: pair.b_errors),
            "对端设了密码，这边应该收到『要密码』",
        )
        self.assertIn(fs.ERR_INPUT_PASSWORD, [code for _ip, code in pair.b_errors])

        pair.b_errors.clear()
        self.assertTrue(pair.b.submit_share_password("127.0.0.1", PASSWORD))
        self.assertTrue(wait_for(lambda: pair.b_lists), "交完密码没有回清单")
        self.assertIn("soft", self.names_of_last_list())
        # ★ 只认「密码不对」这一种：同一批请求的尾巴里还可能飞来两条
        #   "要密码"（用户输密码时它们已经在路上），那不是错误，界面会忽略。
        wrong = [
            code for _ip, code in pair.b_errors
            if code.startswith(fs.ERR_PASSWORD_WRONG)
        ]
        self.assertEqual(wrong, [], f"密码是对的，不该说「密码不对」；实际 {pair.b_errors}")

    def test_no_public_share_is_visible_without_the_password(self) -> None:
        pair = self.pair
        pair.b.request_share_list("127.0.0.1", need_password=True)
        time.sleep(0.6)
        self.assertEqual(pair.b.share_list_of("127.0.0.1"), [], "没验证就不许有内容")

    def test_wrong_password_is_reported_as_wrong(self) -> None:
        pair = self.pair
        pair.b.request_share_list("127.0.0.1", need_password=True)
        wait_for(lambda: pair.b_errors)
        pair.b_errors.clear()
        pair.b.submit_share_password("127.0.0.1", "000000")
        self.assertTrue(
            wait_for(lambda: any(c.startswith(fs.ERR_PASSWORD_WRONG) for _i, c in pair.b_errors)),
            f"错密码应该报『密码不对』；实际 {pair.b_errors}",
        )
        self.assertEqual(pair.b.share_list_of("127.0.0.1"), [], "错密码不能拿到内容")

    def test_password_never_written_to_logs(self) -> None:
        """密码（含加扰后的可逆字节）不能进日志。"""
        pair = self.pair
        peer = pair.a.service.peers.get("127.0.0.1")
        self.assertIsNotNone(peer)
        with self.assertLogs("linx.service", level="INFO") as cap:
            pair.a.service.send_share_password(peer, PASSWORD)
        joined = "\n".join(cap.output)
        self.assertNotIn(PASSWORD, joined)
        self.assertNotIn(fs.mask_password(PASSWORD).hex(), joined)
        self.assertNotIn(PASSWORD, "\n".join(pair.logs))

    def test_password_may_arrive_in_the_second_segment(self) -> None:
        """对端把密码放在附加段第 2 段也要认（§2.85 ②的真实形态）。"""
        pair = self.pair
        pair.b.request_share_list("127.0.0.1", need_password=True)
        wait_for(lambda: pair.b_errors)

        # 直接按报文发一次：``额外段 = "\\0密码\\0"``，绕过我们的发送方法
        peer = pair.b.service.peers["127.0.0.1"]
        raw = pkt.build(
            Command.SHARE_PWD,
            sender_name=pair.b.service.user_name,
            sender_host=pair.b.service.host_name,
            extra="\x00" + PASSWORD + "\x00",
        )
        pair.b.service.transport.send(
            raw.to_bytes(), "127.0.0.1", pair.b.service.peer_port(peer.ip)
        )
        self.assertTrue(
            wait_for(lambda: pair.b_lists),
            "密码在第 2 段时对端没认出 —— 这正是用户报的那个 bug",
        )

    def test_private_channel_is_gated_too(self) -> None:
        """本版私有 ``0x7E`` 也要密码（以前完全不校验）。"""
        pair = self.pair
        pair.a.service.peers["127.0.0.1"] = pair.a.service.peers["127.0.0.1"]
        pair.b.request_share_list("127.0.0.1")      # 只问私有通道 + 公开通道
        time.sleep(0.5)
        self.assertEqual(pair.b.share_list_of("127.0.0.1"), [])


class TestNoShareStillAnswers(unittest.TestCase):
    """★ 1.6.9：我**没有**共享时，对端来问也必须有应答。

    不回的话原版是**等应答超时**，弹出
    ``请求共享文件信息失败！可能用户已下线,或网络原因!``（用户 2026-10-27 实测）。
    """

    def test_peer_without_share_answers_with_an_empty_list(self) -> None:
        pair = SharePasswordPair(share=False, password="")
        self.addCleanup(pair.close)
        pair.b.request_share_list("127.0.0.1", need_password=True)
        self.assertTrue(
            wait_for(lambda: any("回空清单" in line for line in pair.logs)),
            f"对端没收到应答：{pair.logs}",
        )
        self.assertEqual(pair.b_errors, [], "空清单不是错误")
        self.assertEqual(pair.b.share_list_of("127.0.0.1"), [], "表里应该什么都没有")

    def test_nothing_to_share_answers_empty_even_with_a_password(self) -> None:
        """没东西可看时**别让人去输密码** —— 输完还是一片空，比直说更糟。"""
        pair = SharePasswordPair(share=False, password=PASSWORD)
        self.addCleanup(pair.close)
        pair.b.request_share_list("127.0.0.1", need_password=True)
        self.assertTrue(
            wait_for(lambda: any("回空清单" in line for line in pair.logs)),
            f"应该是空清单；日志 {pair.logs}",
        )
        self.assertEqual(pair.b_errors, [], "没有内容可看，就不该要密码")


if __name__ == "__main__":
    unittest.main()
