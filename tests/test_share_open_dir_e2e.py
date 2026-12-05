"""端到端：原版双击我们的共享目录（``0x98``）→ 我们**真的**从网上回 ``0x99``。

为什么单测不够：单测里 `_on_share_open_dir()` 是直接被调用的，它证明不了
"命令号真的发出去了"。而这条链路的失败方式恰恰是**静默**的 —— 回错命令号
对端不报错、只是彻底不理，界面一片空白（用户 2026-11-19 报的就是这个）。
所以这里用一个**裸 UDP 套接字冒充原版**：发一条 0x98，把回包的命令号与载荷
原样读出来。

跑法::

    python -m unittest tests.test_share_open_dir_e2e -v
"""

from __future__ import annotations

import os
import socket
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
from linx.protocol.constants import Command, feiq_version_string  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

PEER = "127.0.0.1"


class TestOpenDirOverTheWire(unittest.TestCase):
    """共享方 = 真的 `LinxEngine`；客户端 = 裸套接字（冒充原版）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.shared = os.path.join(self.tmp.name, "soft")
        os.makedirs(os.path.join(self.shared, "sub"))
        with open(os.path.join(self.shared, "a.txt"), "w", encoding="utf-8") as fp:
            fp.write("hello")
        with open(os.path.join(self.shared, "sub", "b.txt"), "w", encoding="utf-8") as fp:
            fp.write("world")

        self.port = free_udp_port()
        settings = Settings(user_name="Alice", port=self.port)
        settings.share_enabled = True
        settings.share_items = [self.shared]
        self.logs: list[str] = []
        self.engine = LinxEngine(
            settings,
            history=History(os.path.join(self.tmp.name, "a.db")),
            host_name="host-a",
            callbacks=EngineCallbacks(log=self.logs.append),
        )
        self.engine.start()

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((PEER, 0))
        self.addCleanup(self._close)

    def _close(self) -> None:
        try:
            self.sock.close()
        finally:
            try:
                self.engine.stop()
            except Exception:                       # noqa: BLE001 - 清理别掩盖断言
                pass
            self.tmp.cleanup()

    # ---- 夹具 ----

    def _ask_full(self, command: int, extra: str,
                  seconds: float = 3.0) -> list:
        """发一条请求，把这段时间收到的**整个报文对象**收回来。

        附件邀约的名字在 ``packet.extra``（完整附加段）里，``extra_scalar``
        只是第一段 —— 验"有没有发出 a.txt"必须看前者。
        """
        packet = pkt.build(
            Command(int(command)),
            sender_name="haha",
            sender_host="DESKTOP-SG7APHV",
            extra=extra,
            version=feiq_version_string(),
        )
        self.sock.sendto(packet.to_bytes(), (PEER, self.port))
        self.sock.settimeout(0.3)
        got: list = []
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                data, _addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            reply = pkt.Packet.from_bytes(data)
            if reply is not None:
                got.append(reply)
        return got

    def _ask(self, command: int, extra: str, seconds: float = 3.0) -> list[tuple[int, str]]:
        """发一条请求，把这段时间收到的 ``[(cmd, extra)]`` 全收回来。"""
        return [
            (reply.command_id, reply.extra_scalar)
            for reply in self._ask_full(command, extra, seconds)
        ]


    def _entries(self, got: list[tuple[int, str]], command: int) -> list[dict]:
        """把某个命令号的所有回包**按 ``||`` 拆开**摊平成条目列表。

        ★ 1.9.2（§2.138）：一层清单现在装在**一个报文**里、条目之间 ``||``，
        所以每个回包可能含多条 —— 这里必须走 `decode_answers` 而不是
        `decode_entry`。
        """
        out: list[dict] = []
        for cmd, text in got:
            if cmd == int(command):
                entries, _code = fs.decode_answers(text)
                out.extend(entries)
        return out

    def _packets(self, got: list[tuple[int, str]], command: int) -> list[str]:
        return [text for cmd, text in got if cmd == int(command)]

    # ---- 用例 ----

    def test_0x98_gets_a_0x99_listing(self) -> None:
        """★ 回归主判据：``0x98`` 必须回 ``0x99``，否则原版界面一片空白。"""
        got = self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")
        packets = self._packets(got, Command.SHARE_OPEN_DIR_PUB_ANS)
        self.assertTrue(packets, f"0x98 没换回 0x99；实际收到 {[hex(c) for c, _ in got]}")
        self.assertEqual(len(packets), 1, "整层清单必须是一个报文（多包会被原版覆盖）")
        names = [e["name"] for e in self._entries(got, Command.SHARE_OPEN_DIR_PUB_ANS)]
        self.assertEqual(names[0], "..", "目录清单第一条必须是 ..（原版就这么回）")
        self.assertIn("a.txt", names)
        self.assertIn("sub", names)

    def test_0x98_listing_numbers_real_entries_from_one(self) -> None:
        """``..`` 占第 0 位 ⇒ 真实条目从 1 开始，下载请求才不会错位。"""
        got = self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")
        entries = self._entries(got, Command.SHARE_OPEN_DIR_PUB_ANS)
        self.assertEqual([e["index"] for e in entries], list(range(len(entries))))

    # ---- ★ 1.9.3（§2.140）「点下载没反应」的回归 ----

    def _spy_send_files(self) -> list:
        """把"真的发文件"换成记账 —— 这一层只验"解析到哪个路径"。"""
        calls: list = []
        self.engine.send_files = (            # noqa: SLF001
            lambda ip, paths, *a, **k: calls.append((ip, list(paths)))
        )
        return calls

    def _hhmm(self, path: str) -> str:
        return fs.hhmm_of({"mtime": os.path.getmtime(path)})

    def test_download_of_the_nav_row_sends_the_whole_directory(self) -> None:
        """★★ 原版在子目录里点「下载」发的是 ``0:<目录 mtime>``。

        那指的是清单第 0 行 ``..`` —— 它代表**这个目录本身**，要整包发过去。
        1.9.1 的前提是"``..`` 不是文件、别推整棵树"，于是直接认输；用户实测
        就是"原版点下载、下载并退出都没反应"（原版在等文件邀约，等不到）。
        """
        self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")
        calls = self._spy_send_files()
        self.engine._on_share_download(PEER, f"0_{self._hhmm(self.shared)}")
        self.assertEqual(len(calls), 1, "``..`` 行不许再被丢掉")
        self.assertEqual(os.path.realpath(calls[0][1][0]),
                         os.path.realpath(self.shared),
                         "要发的必须是那个目录本身")

    def test_download_of_a_file_inside_the_directory(self) -> None:
        """子目录里点具体文件：按它那一层的序号 + 时间找回，发的是那个文件。"""
        got = self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")
        entries = self._entries(got, Command.SHARE_OPEN_DIR_PUB_ANS)
        target = next(e for e in entries if e["name"] == "a.txt")
        calls = self._spy_send_files()
        self.engine._on_share_download(
            PEER, f"{target['index']}_{self._hhmm(os.path.join(self.shared, 'a.txt'))}"
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(os.path.basename(calls[0][1][0]), "a.txt")

    def test_root_entry_still_resolves_after_a_subdir_listing(self) -> None:
        """★ 逐层找回：先要根清单、再进子目录，之后根清单里的序号也得认。

        以前 ``_served_lists[ip]`` 只有一个槽位，进过子目录之后根清单就被覆盖，
        同一时刻原版手里的根清单序号会解到**子目录那一层**去。
        """
        self._ask(Command.SHARE_PUB_REQ, "")                     # 根清单（0x94→0x95）
        self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")  # 再进子目录
        calls = self._spy_send_files()
        # 根清单第 0 项 = 共享目录本身，时间就是它自己的 mtime
        self.engine._on_share_download(PEER, f"0_{self._hhmm(self.shared)}")
        self.assertEqual(len(calls), 1, "根层那条请求也要认得出来")
        self.assertEqual(os.path.realpath(calls[0][1][0]),
                         os.path.realpath(self.shared))

    def test_unknown_index_and_time_sends_nothing(self) -> None:
        """序号和时间都对不上就**认输**，绝不猜一个文件发出去。"""
        self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft")
        calls = self._spy_send_files()
        self.engine._on_share_download(PEER, "99_01:23")
        self.assertEqual(calls, [], "对不上还发文件，等于把没共享的东西泄出去")

    # ---- ★ 1.9.3（§2.142）0x97 = 聊天窗共享窗里的「下载」 ----

    def test_0x97_downloads_the_named_file_inside_a_directory(self) -> None:
        """★ 回归主判据：``\soft>1<13:39<a.txt`` 必须换回一条**文件邀约**。

        实测载荷来自用户机器（``unknown_cmd/0x0097_01.bin``）。以前这条落进
        "暂未处理的命令"，我们一声不吭 ⇒ 用户看到的就是"点下载没反应"。
        """
        hhmm = self._hhmm(os.path.join(self.shared, "a.txt"))
        got = self._ask_full(Command.SHARE_GET_FILE_REQ, f"\\soft>1<{hhmm}<a.txt")
        invites = [
            reply for reply in got
            if (reply.command_id & 0xFF) == int(Command.SENDMSG)
        ]
        self.assertTrue(
            invites,
            f"0x97 没换回文件邀约；实际收到 {[hex(r.command_id) for r in got]}",
        )
        self.assertIn(
            "a.txt", invites[0].extra,
            f"邀约里没有那个文件名；附加段={invites[0].extra!r}",
        )

    def test_0x97_of_a_directory_sends_the_whole_tree(self) -> None:
        """行里是目录（比如点的是子目录名）→ 整包发，和 0x93 的目录口径一致。"""
        got = self._ask_full(Command.SHARE_GET_FILE_REQ, "\\soft>2<00:00<sub")
        self.assertTrue(
            [r for r in got
             if (r.command_id & 0xFF) == int(Command.SENDMSG) and "sub" in r.extra],
            f"点目录也要有邀约，不能静默；实际收到 "
            f"{[hex(r.command_id) for r in got]}",
        )

    def test_0x97_with_a_traversing_path_sends_nothing(self) -> None:
        """``\..`` + 名字 是任意文件读取的入口，必须一声不吭。"""
        calls = self._spy_send_files()
        self.engine._on_share_get_file(PEER, "\\..>0<00:00<secret.txt")
        self.assertEqual(calls, [])

    def test_0x97_with_a_separator_in_the_name_sends_nothing(self) -> None:
        """名字里塞分隔符也是越界，同样不许拼路径。"""
        calls = self._spy_send_files()
        self.engine._on_share_get_file(PEER, "\\soft>0<00:00<..\\..\\secret.txt")
        self.assertEqual(calls, [])
        calls = self._spy_send_files()
        self.engine._on_share_get_file(PEER, "\\soft>0<00:00<sub\\b.txt")
        self.assertEqual(calls, [], "名字必须是单个文件名，不许带子目录")

    def test_0x97_for_a_missing_name_sends_nothing(self) -> None:
        calls = self._spy_send_files()
        self.engine._on_share_get_file(PEER, "\\soft>0<00:00<not-there.exe")
        self.assertEqual(calls, [])

    def test_0x96_still_gets_a_0x95_listing(self) -> None:
        """老写法继续可用，但应答号是 ``0x95``（回复跟请求配对）。"""
        got = self._ask(Command.SHARE_OPEN_DIR_REQ, "0::00:00::\\soft")
        packets = self._packets(got, Command.SHARE_PUB_ANS)
        self.assertTrue(packets, f"0x96 没换回 0x95；实际收到 {[hex(c) for c, _ in got]}")
        names = [e["name"] for e in self._entries(got, Command.SHARE_PUB_ANS)]
        self.assertIn("a.txt", names)

    def test_nested_directory_by_0x98(self) -> None:
        got = self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\soft\\sub")
        names = [e["name"] for e in self._entries(got, Command.SHARE_OPEN_DIR_PUB_ANS)]
        self.assertIn("b.txt", names)
        self.assertNotIn("a.txt", names, "只看这一层，别把上级的文件也列出来")

    def test_traversal_by_0x98_gets_no_listing(self) -> None:
        """``\\..`` 这种必须一声不吭地拒掉（任意目录读取的入口）。"""
        got = self._ask(Command.SHARE_OPEN_DIR_PUB_REQ, "0::00:00::\\..", seconds=1.5)
        self.assertEqual(
            [text for cmd, text in got
             if cmd == int(Command.SHARE_OPEN_DIR_PUB_ANS)],
            [],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
