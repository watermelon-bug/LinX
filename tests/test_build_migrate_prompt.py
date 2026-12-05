# -*- coding: utf-8 -*-
"""打包不再迁移上一版数据（用户 2026-12-05 要求）。

原先的「60 秒不回答默认迁移」提示、`--migrate` / `--no-data` 参数、
`_carry_over_data()` 全部删除；新包只写一份默认中文的 `settings.json`。

跑法::

    python -m unittest tests.test_build_migrate_prompt -q
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"
))

import build as build_mod  # noqa: E402


class TestNoMigration(unittest.TestCase):
    def test_migration_code_is_gone(self) -> None:
        src = inspect.getsource(build_mod)
        for name in (
            "_carry_over_data", "_ask_migrate", "_read_key",
            "_clear_download_dir", "--migrate", "--no-data", "no_data",
        ):
            self.assertNotIn(name, src, f"打包脚本还留着迁移痕迹：{name}")

    def test_default_settings_are_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            app = os.path.join(root, "LinX")
            os.makedirs(app)
            build_mod._write_default_settings(root, False)  # noqa: SLF001
            path = os.path.join(app, "settings.json")
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data, {"language": "zh"})
            self.assertFalse(os.path.exists(os.path.join(app, "linx.db")))

    def test_onefile_settings_land_next_to_exe(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            build_mod._write_default_settings(root, True)  # noqa: SLF001
            path = os.path.join(root, "settings.json")
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["language"], "zh")


if __name__ == "__main__":
    unittest.main()
