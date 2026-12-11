# -*- coding: utf-8 -*-
"""已知但不需要处理的命令不进 `unknown_cmd/`（README §2.220）。

用户 2026-12-04 问「这收到的究竟是干啥的」，查清后把两条加进白名单：

* ``0x00CD``：群号通知（附加段 = 群号十进制，实测 ``2267181541`` = ``0x872271E5``）；
* ``0x00D8``：原版对上线广播的应答（附加段恒 ``0``）。

这两条在原版正常运行时**每条群消息/每次上线都来**，以前每包一行日志 + 前 10 份
落盘，会把 ``unknown_cmd/`` 刷满，真正的新命令反而看不见。

跑法::

    python -m unittest tests.test_known_ignored_cmd -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_ign_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.net.service import KNOWN_IGNORED_COMMANDS, LinxService  # noqa: E402
from linx.store.config import data_dir  # noqa: E402


class TestKnownIgnoredCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = LinxService("Tester")
        self.folder = os.path.join(data_dir(), "unknown_cmd")

    def _files(self) -> list[str]:
        if not os.path.isdir(self.folder):
            return []
        return sorted(os.listdir(self.folder))

    def test_whitelist_contains_the_two_commands(self) -> None:
        self.assertIn(0x00CD, KNOWN_IGNORED_COMMANDS, "0xCD 群号通知")
        self.assertIn(0x00D8, KNOWN_IGNORED_COMMANDS, "0xD8 上线应答")

    def test_whitelisted_command_is_not_dumped(self) -> None:
        before = self._files()
        for _ in range(3):
            self.svc._dump_unknown(0x00CD, b"1_lbt6_0#...#9:ts:haha:PC:205:2267181541\x00", "1.2.3.4")
            self.svc._dump_unknown(0x00D8, b"1_lbt6_0#...#9:ts:haha:PC:472:0\x00", "1.2.3.4")
        self.assertEqual(self._files(), before, "白名单命令不该落盘")

    def test_getpubkey_is_answered_with_anspubkey(self) -> None:
        """★★ 1.9.96（§2.261）：``0x72`` 必须回一条 ``0x73``，否则对端判我们下线。

        用户实测（飞秋 3.0.0.2，两台物理机）：发消息后对端每 1500ms 重发一次
        ``0x72``，持续 15 分钟、30+ 包，界面一直报"发送失败，可能用户已下线"。
        原版的重发定时器只在**收到应答**后才撤（``RETRYMSEC_STR=1500``）。

        报文直接用日志里那一包，一字不改 —— 这样封套解析也一起被验到。
        """
        raw = (
            b"1_lbt6_0#128#98FA9B44B546#0#0#0#4001#9:1796821356:"
            b"User:DESKTOP-5UIOQIQ:114:21003\x00"
        )
        sent: list[tuple[str, int]] = []
        built: list[int] = []
        self.svc._wire = lambda pkt, _ip: built.append(int(pkt.command)) or b""  # type: ignore[method-assign]
        self.svc._send_to = lambda ip, data: sent.append((ip, 2425)) or True  # type: ignore[method-assign]

        before = self._files()
        self.svc._on_datagram(raw, ("181.101.8.54", 2425))  # noqa: SLF001

        self.assertTrue(built, "收到 0x72 必须回包，否则对端会一直重发")
        self.assertEqual(built[0] & 0xFF, 0x73, f"应答命令号应为 0x73，实际 {built[0]:#x}")
        self.assertEqual(sent, [("181.101.8.54", 2425)], "应答要发回原来源 IP")
        self.assertEqual(self._files(), before, "已应答的 0x72 不该再落盘搅乱取证")

    def test_anspubkey_itself_is_not_answered(self) -> None:
        """回包不能再触发回包 —— 否则两个实现会互相打乒乓。"""
        raw = (
            b"1_lbt6_0#128#98FA9B44B546#0#0#0#4001#9:7:User:DESKTOP-5UIOQIQ:115:0\x00"
        )
        built: list[int] = []
        self.svc._wire = lambda pkt, _ip: built.append(int(pkt.command)) or b""  # type: ignore[method-assign]
        self.svc._send_to = lambda ip, data: True  # type: ignore[method-assign]
        self.svc._on_datagram(raw, ("181.101.8.54", 2425))  # noqa: SLF001
        self.assertEqual(built, [], "0x73 是应答，不能再回一条 0x73")

    def test_open_you_pops_chat_window(self) -> None:
        """★★ 1.9.97（§2.262）：飞秋双击联系人发 ``0x77``，我们要把聊天窗弹出来。

        实测（虚机 3.0.0.2）：双击联系人后收到 ``0x77 OPEN_YOU``，以前落在
        "暂未处理的命令"里，用户体验是"我双击了，对面没反应"。
        """
        raw = (
            b"1_lbt6_0#262272#00155D011101#0#0#0#4001#9:1796855795:"
            b"haha:DESKTOP-SG7APHV:119:0\x00"
        )
        calls: list[tuple[str, str]] = []
        self.svc.on_open_chat = lambda ip, name: calls.append((ip, name))
        self.svc._on_datagram(raw, ("172.28.13.28", 2425))  # noqa: SLF001
        self.assertEqual(calls, [("172.28.13.28", "haha")], "0x77 要唤起打开聊天窗")


    def test_nooperation_is_quiet(self) -> None:
        """``0x00``（NOOPERATION）是启动/重扫时的噪音，不进 unknown_cmd、不刷日志。"""
        raw = (
            b"1_lbt6_0#262272#00155D011101#0#0#0#4001#9:1796855766:"
            b"haha:DESKTOP-SG7APHV:0:\x00"
        )
        before = self._files()
        logs: list[str] = []
        self.svc.log = lambda text, *a, **k: logs.append(text)
        for _ in range(4):
            self.svc._on_datagram(raw, ("172.28.13.28", 2425))  # noqa: SLF001
        self.assertEqual(self._files(), before, "0x00 不该落盘")
        self.assertLessEqual(len(logs), 1, "0x00 最多记一次，不能每包刷屏")

    def test_unknown_command_still_dumps(self) -> None:
        """白名单只放行这两条 —— 别的新命令必须照旧留证据。"""
        self.svc._dump_unknown(0x00AB, b"whatever", "1.2.3.4")
        self.assertTrue(
            any(name.startswith("0x00AB") for name in self._files()),
            f"0xAB 应该落盘，实际目录：{self._files()}",
        )


if __name__ == "__main__":
    unittest.main()
