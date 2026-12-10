# -*- coding: utf-8 -*-
"""打包不再迁移上一版数据（用户 2026-12-05 要求）。

★ 1.10.0（用户 2026-12-10）：连"默认 settings.json"也不再写了 ——
`Settings.language` 的默认值本来就是 ``"zh"``，那份文件没有任何效果，只会让
人误以为发布包里带着"用户配置"。现在产物只有 ``_internal`` + 可执行文件。

跑法::

    python -m unittest tests.test_build_migrate_prompt -q
"""

from __future__ import annotations

import inspect
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"
))

import build as build_mod  # noqa: E402
from linx.store.config import Settings  # noqa: E402


class TestNoMigration(unittest.TestCase):
    def test_migration_code_is_gone(self) -> None:
        src = inspect.getsource(build_mod)
        for name in (
            "_carry_over_data", "_ask_migrate", "_read_key",
            "_clear_download_dir", "--migrate", "--no-data", "no_data",
        ):
            self.assertNotIn(name, src, f"打包脚本还留着迁移痕迹：{name}")

    def test_packaging_does_not_ship_settings(self) -> None:
        """产物里不该有 settings.json —— 它由程序首次运行自己生成。"""
        src = inspect.getsource(build_mod)
        self.assertNotIn("_write_default_settings", src)
        self.assertNotIn("settings.json", src)

    def test_default_language_is_chinese_without_any_file(self) -> None:
        """没有 settings.json 时，程序默认就是中文（这才是不写它的底气）。"""
        with tempfile.TemporaryDirectory() as root:
            inst = Settings.load(os.path.join(root, "settings.json"))
            self.assertEqual(inst.language, "zh")
            self.assertFalse(os.path.exists(os.path.join(root, "settings.json")),
                             "只读配置不该凭空创建文件")


if __name__ == "__main__":
    unittest.main()
