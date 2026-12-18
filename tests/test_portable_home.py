"""工作目录（绿色版）行为回归（README §2.77）。

用户要求：**"工作目录默认设置为执行文件所在的目录，包括聊天记录，配置文件
保存目录。"** —— 所以 ``settings.json``、``linx.db``、日志、表情、皮肤默认都
落在 exe 旁边，拷走整个文件夹就是完整迁移。

这里钉住四条判定顺序与一条数据安全要求：

1. 打包运行（``sys.frozen``）且 exe 目录可写 ⇒ 就用 exe 目录；
2. exe 目录**不可写**（装在 ``Program Files``、UAC 虚拟化、只读盘）⇒ 回落平台用户目录，
   不能因为写不进去就起不来；
3. ``LINX_HOME`` 显式指定时压过一切（测试/脚本靠它重定向，
   否则一个测试就能把数据写进用户的真实聊天记录目录）；
4. 源码运行默认**不**往工程里写数据（否则跑一次测试就在仓库里留下
   ``settings.json`` / ``linx.db``），除非工程根放了 ``linx.portable`` 标记；
5. 从老版本升级上来时，老目录里的 ``settings.json`` 与 ``linx.db`` 要**复制**
   到新工作目录 —— 用户视角的"聊天记录全没了"是绝对不能出现的。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        # exe 所在的"程序目录"（用户双击的那个文件夹）
        self.app = os.path.join(self.root, "LinX")
        os.makedirs(self.app, exist_ok=True)
        self.exe = os.path.join(self.app, "LinX.exe")
        # 平台兜底目录也全都指到临时目录，绝不能落到真实用户目录
        self.roaming = os.path.join(self.root, "Roaming")
        self.local = os.path.join(self.root, "Local")
        self.env = {
            "APPDATA": self.roaming,
            "LOCALAPPDATA": self.local,
            "XDG_CONFIG_HOME": os.path.join(self.root, "xdg-cfg"),
            "XDG_DATA_HOME": os.path.join(self.root, "xdg-data"),
        }
        patches = mock.patch.dict(os.environ, self.env)
        patches.start()
        self.addCleanup(patches.stop)
        os.environ.pop("LINX_HOME", None)

        from linx.store import config as cfg

        cfg._reset_home_cache()  # noqa: SLF001
        self.addCleanup(cfg._reset_home_cache)  # noqa: SLF001
        # 迁移记录是模块级的（供 main.py 写日志后清空），用例之间要自己清
        cfg.MIGRATED_FILES.clear()
        self.cfg = cfg

    def as_frozen(self):
        """进入"打包运行"状态，退出时自动复原并清缓存。"""
        frozen_patch = mock.patch.multiple(sys, frozen=True, create=True)
        exe_patch = mock.patch.object(sys, "executable", self.exe)
        frozen_patch.start()
        exe_patch.start()
        self.addCleanup(frozen_patch.stop)
        self.addCleanup(exe_patch.stop)
        self.addCleanup(self.cfg._reset_home_cache)  # noqa: SLF001
        self.cfg._reset_home_cache()  # noqa: SLF001
        return self


class TestPortableResolution(_Base):
    def test_frozen_uses_executable_dir(self) -> None:
        """1.9.98 起：settings.json 在 exe 旁，运行期数据统一收进 exe/data。"""
        self.as_frozen()
        self.assertEqual(os.path.normpath(self.cfg.app_dir()), os.path.normpath(self.app))
        self.assertEqual(os.path.normpath(self.cfg.config_dir()), os.path.normpath(self.app))
        self.assertEqual(
            os.path.normpath(self.cfg.data_dir()),
            os.path.normpath(os.path.join(self.app, "data")),
        )

    def test_data_lives_under_data_subdir(self) -> None:
        """1.9.98（用户要求发版目录整洁）：数据在 <exe>/data，配置仍留在 exe 旁。"""
        self.as_frozen()
        self.assertEqual(self.cfg.config_dir(), self.app)
        self.assertEqual(self.cfg.data_dir(), os.path.join(self.app, "data"))

    def test_readonly_exe_dir_falls_back_to_user_dirs(self) -> None:
        """exe 装在 Program Files 这种不可写位置 ⇒ 回落平台目录，且不抛异常。"""
        self.as_frozen()
        with mock.patch.object(self.cfg, "_is_writable", lambda p: False):
            self.cfg._reset_home_cache()  # noqa: SLF001
            with mock.patch.object(sys, "platform", "win32"):
                self.assertEqual(
                    os.path.normpath(self.cfg.config_dir()),
                    os.path.normpath(os.path.join(self.roaming, "LinX")),
                )
                self.assertEqual(
                    os.path.normpath(self.cfg.data_dir()),
                    os.path.normpath(os.path.join(self.local, "LinX")),
                )

    def test_env_override_wins_even_in_source_run(self) -> None:
        """``LINX_HOME`` 是最高优先级 —— 测试/脚本靠它把数据挪到临时目录。"""
        target = os.path.join(self.root, "custom-home")
        with mock.patch.dict(os.environ, {"LINX_HOME": target}):
            self.cfg._reset_home_cache()  # noqa: SLF001
            self.assertEqual(os.path.normpath(self.cfg.config_dir()), os.path.normpath(target))
            self.assertEqual(
                os.path.normpath(self.cfg.data_dir()),
                os.path.normpath(os.path.join(target, "data")),
            )
            self.assertTrue(os.path.isdir(target), "目录不存在时要自动创建")

    def test_source_run_does_not_write_into_repo(self) -> None:
        """源码运行默认走平台目录：否则跑一次测试就在仓库里留下 settings.json。"""
        self.cfg._reset_home_cache()  # noqa: SLF001
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(
                os.path.normpath(self.cfg.config_dir()),
                os.path.normpath(os.path.join(self.roaming, "LinX")),
            )
            self.assertNotEqual(
                os.path.normpath(self.cfg.config_dir()),
                os.path.normpath(self.cfg.app_dir()),
            )

    def test_portable_marker_enables_source_run(self) -> None:
        """工程根放了 ``linx.portable`` 就按绿色版跑（开发时验证用）。"""
        marker = os.path.join(self.cfg.app_dir(), self.cfg.PORTABLE_MARKER)
        created = not os.path.exists(marker)
        if created:
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("")
        self.addCleanup(lambda: created and os.path.exists(marker) and os.remove(marker))
        self.cfg._reset_home_cache()  # noqa: SLF001
        self.assertEqual(
            os.path.normpath(self.cfg.data_dir()),
            os.path.normpath(os.path.join(self.cfg.app_dir(), "data")),
        )


class TestNoLegacyMigration(_Base):
    """2026-12-05 起：平台目录里的旧配置/聊天记录**一概不搬**。"""

    def _write(self, path: str, content: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_legacy_settings_and_db_are_not_copied(self) -> None:
        legacy_settings = os.path.join(self.roaming, "LinX", "settings.json")
        legacy_db = os.path.join(self.local, "LinX", "linx.db")
        self._write(legacy_settings, '{"user_name": "haha"}')
        self._write(legacy_db, "SQLite format 3\x00fake")

        self.as_frozen()
        with mock.patch.object(sys, "platform", "win32"):
            self.cfg.config_dir()
            self.cfg.data_dir()

        self.assertFalse(os.path.exists(os.path.join(self.app, "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.app, "linx.db")))
        self.assertEqual(self.cfg.MIGRATED_FILES, [])
        self.assertTrue(os.path.exists(legacy_settings))
        self.assertTrue(os.path.exists(legacy_db))

    def test_existing_new_settings_are_untouched(self) -> None:
        self._write(os.path.join(self.app, "settings.json"), '{"user_name": "new"}')
        self._write(
            os.path.join(self.roaming, "LinX", "settings.json"),
            '{"user_name": "old"}',
        )

        self.as_frozen()
        with mock.patch.object(sys, "platform", "win32"):
            self.cfg.config_dir()

        with open(os.path.join(self.app, "settings.json"), encoding="utf-8") as fh:
            self.assertIn("new", fh.read())

    def test_wal_sidecar_is_not_copied(self) -> None:
        legacy_db = os.path.join(self.local, "LinX", "linx.db")
        self._write(legacy_db, "SQLite format 3\x00main")
        self._write(legacy_db + "-wal", "几个月前的旧消息")

        self.as_frozen()
        with mock.patch.object(sys, "platform", "win32"):
            self.cfg.data_dir()

        self.assertFalse(os.path.exists(os.path.join(self.app, "linx.db-wal")))

    def test_no_legacy_files_is_silent(self) -> None:
        self.as_frozen()
        with mock.patch.object(sys, "platform", "win32"):
            self.cfg.config_dir()
        self.assertFalse(os.path.exists(os.path.join(self.app, "settings.json")))
        self.assertEqual(self.cfg.MIGRATED_FILES, [])


class TestStoresFollowWorkDir(_Base):
    """真正落盘的模块（Settings / History）要跟着工作目录走。"""

    def test_settings_json_next_to_exe(self) -> None:
        self.as_frozen()
        from linx.store import SettingsManager

        mgr = SettingsManager(autosave_delay=0.01)
        try:
            self.assertEqual(
                os.path.normpath(mgr.path),
                os.path.normpath(os.path.join(self.app, "settings.json")),
            )
            mgr.settings.user_name = "haha"
            mgr.flush()
        finally:
            mgr._timer and mgr._timer.cancel()  # noqa: SLF001
        self.assertTrue(os.path.exists(os.path.join(self.app, "settings.json")))

    def test_history_db_next_to_exe(self) -> None:
        self.as_frozen()
        from linx.store import History

        db = History()
        try:
            self.assertEqual(
                os.path.normpath(db.path),
                os.path.normpath(os.path.join(self.app, "data", "linx.db")),
            )
        finally:
            db.close()

    def test_log_file_next_to_exe(self) -> None:
        self.as_frozen()
        from linx.ui.log_viewer import log_file_path

        self.assertEqual(
            os.path.normpath(log_file_path()),
            os.path.normpath(os.path.join(self.app, "data", "linx.log")),
        )


if __name__ == "__main__":
    unittest.main()
