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

    def test_unknown_command_still_dumps(self) -> None:
        """白名单只放行这两条 —— 别的新命令必须照旧留证据。"""
        self.svc._dump_unknown(0x00AB, b"whatever", "1.2.3.4")
        self.assertTrue(
            any(name.startswith("0x00AB") for name in self._files()),
            f"0xAB 应该落盘，实际目录：{self._files()}",
        )


if __name__ == "__main__":
    unittest.main()
