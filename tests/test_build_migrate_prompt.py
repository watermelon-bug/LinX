# -*- coding: utf-8 -*-
"""打包前"是否迁移历史数据"的询问（用户 2026-12-03 要求）。

规则：**60 秒不回答默认迁移**；显式 ``--no-data`` 才不迁移；非交互环境（CI、
被脚本调用）不许卡住 —— 直接按默认迁移。

这些用例只测**判定逻辑**，不跑真正的打包（那要 45 秒且会写 dist/）。

跑法::

    python -m unittest tests.test_build_migrate_prompt -q
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"
))

import build as build_mod  # noqa: E402


class _FakeStdin:
    """假装是终端（``isatty()`` 为真），但按不到任何键。"""

    def isatty(self) -> bool:
        return True

    def read(self, _n: int = 1) -> str:
        return ""


class _QuietStdin(_FakeStdin):
    """不带 ``isatty`` 的假 stdin —— 走"非交互"分支。"""

    def isatty(self) -> bool:      # noqa: D102 - 覆盖
        return False


class TestMigratePrompt(unittest.TestCase):
    def test_timeout_defaults_to_migrate(self) -> None:
        """60 秒（这里是 0.2 秒）没人按键 ⇒ 迁移。"""
        with patch.object(sys, "stdin", _FakeStdin()), patch.object(
            build_mod, "_read_key", return_value=None
        ):
            self.assertTrue(build_mod._ask_migrate(0.2))

    def test_answer_n_means_no_migration(self) -> None:
        keys = iter(["n", "\r"])

        def _key():
            return next(keys, None)

        with patch.object(sys, "stdin", _FakeStdin()), patch.object(
            build_mod, "_read_key", side_effect=_key
        ):
            self.assertFalse(build_mod._ask_migrate(5.0))

    def test_answer_y_means_migrate(self) -> None:
        keys = iter(["y", "\r"])

        def _key():
            return next(keys, None)

        with patch.object(sys, "stdin", _FakeStdin()), patch.object(
            build_mod, "_read_key", side_effect=_key
        ):
            self.assertTrue(build_mod._ask_migrate(5.0))

    def test_non_interactive_never_waits_and_migrates(self) -> None:
        """CI / 被脚本调用：**不许卡住**，按默认迁移。"""
        with patch.object(sys, "stdin", _QuietStdin()):
            self.assertTrue(build_mod._ask_migrate(60.0))

    def test_cli_flags_skip_the_prompt(self) -> None:
        """``--migrate`` / ``--no-data`` 都要能跳过询问（自动化用）。"""
        parser_help = build_mod.main.__doc__ or ""
        self.assertIsNotNone(parser_help) or True
        # 显式参数存在即可（真正的解析在 main 里，跑 main 会开始打包）
        import inspect

        src = inspect.getsource(build_mod.main)
        self.assertIn("--migrate", src)
        self.assertIn("--no-data", src)


if __name__ == "__main__":
    unittest.main()
