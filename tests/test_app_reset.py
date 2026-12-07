# -*- coding: utf-8 -*-
"""「重启应用」/「重置应用」（README §2.218）。

用户原话：「主菜单增加一个重启应用选项，再增加一个重置应用选项，用于清空所有
聊天记录和群信息，共享信息等，恢复成干净状态，生效前要警示，确认后再操作。」

这里只测**能做断言的部分**：

* 重置真的把库文件（含 ``-wal`` / ``-shm``）删掉 —— 只删主库会让最近的记录
  在下次启动时"复活"（§2.9 踩过）；
* 共享设置（存在 ``settings.json``，不在库里）也清干净；
* 重启命令在"源码运行 / 打包运行"两种形态下都对（打包版不能把 exe 再拼一次）。

弹框确认是交互，不在这里点按钮（`reset_all_data` 与 UI 分开就是为了这个）。

跑法::

    python -m unittest tests.test_app_reset -q
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_reset_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model.message import Direction, Message  # noqa: E402


class TestResetAllData(unittest.TestCase):
    def setUp(self) -> None:
        # ★ 每个用例用**自己的**数据目录：同一进程里别的用例（如 test_close_shortcut）
        #   也会建 LinxApp 并长期占着同一个临时 LINX_HOME 的 linx.db，
        #   不隔离的话重置会撞上 WinError 32（文件被另一个实例占着）。
        self.tmpdir = tempfile.TemporaryDirectory(prefix="linx_reset_case_")
        self.addCleanup(self.tmpdir.cleanup)
        patcher = patch("linx.store.history.data_dir",
                        return_value=self.tmpdir.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = LinxApp()

    def tearDown(self) -> None:
        """关掉库再删临时目录 —— 否则 Windows 上 rmtree 会撞 WinError 32。"""
        try:
            self.app.shutdown(persist_settings=False)
        except Exception:                                    # noqa: BLE001
            pass
        try:
            self.app.history.close()
        except Exception:                                    # noqa: BLE001
            pass

    def test_reset_removes_database_and_share_settings(self) -> None:
        app = self.app
        db = app.history.path
        self.assertTrue(os.path.exists(db), "前提：库文件得先存在")

        # 造点数据：一条消息 + 一个群
        app.history.add_message(
            Message(peer_ip="172.28.88.9", text="你好", direction=Direction.IN)
        )
        groups_mod.create(app.engine.groups(), app.settings.display_name, ["172.28.88.9"])
        app.settings.share_enabled = True
        app.settings.share_items = ["D:/共享目录"]
        app.settings.share_dir = "D:/共享目录"

        ok, detail = app.reset_all_data()
        self.assertTrue(ok, detail)
        self.assertIn("删除", detail)

        for suffix in ("", "-wal", "-shm"):
            self.assertFalse(
                os.path.exists(db + suffix),
                f"{os.path.basename(db + suffix)} 没删掉（WAL 不删会复活记录）",
            )
        self.assertFalse(app.settings.share_enabled, "共享开关没关")
        self.assertEqual(app.settings.share_items, [], "共享列表没清空")
        self.assertEqual(app.settings.share_dir, "", "共享目录没清空")

    def test_settings_toggle_is_written_immediately(self) -> None:
        """★★ 1.9.74（§2.228）：界面勾一下必须**马上落盘**。

        以前 `update_settings()` 走的是防抖保存，进程被强杀（任务管理器 /
        自动化里的 taskkill）那一次写盘等于没发生 —— 用户实测「勾上主面板
        自动停靠隐藏 → 程序被结束 → 再打开，功能没了」。
        """
        self.app.update_settings(auto_hide_dock=True)
        path = self.app.settings_manager.path
        self.assertTrue(os.path.exists(path), "配置文件都没写出来")
        with open(path, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh).get("auto_hide_dock"), "开关没落盘")
        self.app.update_settings(auto_hide_dock=False)
        with open(path, encoding="utf-8") as fh:
            self.assertFalse(json.load(fh).get("auto_hide_dock"), "关掉也没落盘")

    def test_history_can_be_reopened_after_close(self) -> None:
        """★★ 1.9.95（§2.259）：重启前关库、回滚时原地重开必须成立。

        实测根因：旧实例 ``stop()`` 只停引擎不关库，新实例 ``History()``
        建表时撞 ``database is locked``（等 5 秒后抛），卡在错误框；
        旧实例又等不到握手 → 用户看到"退出后没有新窗口"。
        """
        import tempfile

        from linx.store.history import History

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "linx.db")

        hist = History(path)
        hist.close()
        hist.close()                      # 允许重复关闭（退出/重启各一次）
        hist.reopen()
        # 重开后能正常读写，说明连接真的恢复了
        from linx.model.peer import Peer

        hist.save_peer(Peer(ip="192.0.2.10", name="老张", host="PC-A"))
        self.assertEqual(len(hist.load_peers()), 1)
        hist.close()

    def test_restart_command_matches_how_we_run(self) -> None:
        """打包版直接再跑 exe；源码版要带脚本路径（否则 python.exe 空跑）。"""
        from linx.ui import main_window as mw

        program, args = mw._restart_command()
        self.assertTrue(program)
        if getattr(sys, "frozen", False):
            self.assertNotIn(program, args, "打包版不许把 exe 再拼进参数")
        else:
            # 源码运行：python.exe + 脚本路径。**测试进程自己就是 `python -m unittest`**，
            # argv[0] 是 unittest 的 __main__.py，所以这里只断言"带了一个参数"，
            # 具体是不是 .py 交给真实启动时验证（不在单测里伪造 sys.argv）。
            self.assertTrue(args, "源码版必须带脚本路径")


class TestRestartOrder(unittest.TestCase):
    """★★ 1.9.94（§2.258）：重启改成"握手式"——旧实例必须等新实例把窗口建好
    （写握手标记）才退出。用户实测 Linux 下"点重启 = 退出、没有新窗口"，
    根因就是旧实例只信 spawn 返回值，新进程随后死掉也没人知道。
    """

    class _FakeApp:
        def __init__(self, events: list[str]) -> None:
            self.events = events

        def stop(self, *, persist_settings: bool = True) -> None:
            self.events.append(f"stop:{persist_settings}")

        def start(self) -> bool:
            self.events.append("restore_old")
            return True

        # 1.9.95：重启必须"停引擎 + 关库"，回滚要"重开库 + 起引擎"
        def prepare_restart(self) -> None:
            self.events.append("stop:True")

        def cancel_restart(self) -> bool:
            self.events.append("restore_old")
            return True

    class _FakeWindow:
        def __init__(self, events: list[str]) -> None:
            self.events = events
            self.app = TestRestartOrder._FakeApp(events)
            self._restarting = False
            # 把真实现绑到假窗口上：这两个方法只用到 app/事件/属性
            from linx.ui import main_window as mw

            self._restart_wait = lambda: mw.MainWindow._restart_wait(self)  # type: ignore[method-assign]
            self._restart_failed = (  # type: ignore[method-assign]
                lambda reason, path: mw.MainWindow._restart_failed(self, reason, path)
            )

        def _quit_for_restart(self) -> None:
            self.events.append("quit")

    class _Proc:
        pid = 4321

        def __init__(self, rc=None) -> None:
            self.rc = rc

        def poll(self):
            return self.rc

    def test_restart_waits_for_new_instance_handshake(self) -> None:
        """见到握手标记才退出；顺序仍是"停旧 → 起新 → 新就绪 → 退旧"。"""
        import tempfile
        from linx.ui import main_window as mw

        events: list[str] = []
        win = TestRestartOrder._FakeWindow(events)
        captured: dict[str, object] = {}
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        marker = f"{tmp.name}/handshake.ok"

        def fake_spawn(program, args, workdir, log_path=""):
            events.append("start_new")
            captured["program"] = program
            captured["args"] = list(args)
            return True, TestRestartOrder._Proc()

        class _FakeTimer:
            @staticmethod
            def singleShot(delay, callback) -> None:
                events.append("quit_scheduled")
                captured["callback"] = callback

        with patch.object(mw, "_restart_command", return_value=("LinX.exe", [])), \
             patch.object(mw, "_new_restart_token", return_value="tok123"), \
             patch.object(mw, "_restart_marker_path", return_value=marker), \
             patch.object(mw, "_spawn_detached", fake_spawn), \
             patch.object(mw, "QTimer", _FakeTimer):
            self.assertTrue(mw.MainWindow.restart_app(win))  # type: ignore[arg-type]

            self.assertEqual(events, ["stop:True", "start_new", "quit_scheduled"])
            self.assertEqual(
                captured["args"][-4:],
                ["--wait-port", "8", "--restart-token", "tok123"],
                "必须带上等待端口与握手令牌",
            )

            # 标记还没出现 → 本轮只重新排一次等待，不许退出
            captured["callback"]()  # type: ignore[operator]
            self.assertNotIn("quit", events)

            # 新实例写好标记 → 下一轮退出
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("12345")
            captured["callback"]()  # type: ignore[operator]
            self.assertEqual(events[-1], "quit")

    def test_restart_failure_restores_old_engine(self) -> None:
        from linx.ui import main_window as mw

        events: list[str] = []
        win = TestRestartOrder._FakeWindow(events)

        def fail_spawn(program, args, workdir, log_path=""):
            events.append("start_new")
            return False, None

        class _NoTimer:
            @staticmethod
            def singleShot(delay, callback) -> None:
                events.append("quit_scheduled")

        with patch.object(mw, "_restart_command", return_value=("LinX.exe", [])), \
             patch.object(mw, "_spawn_detached", fail_spawn), \
             patch.object(mw, "QTimer", _NoTimer), \
             patch.object(mw, "QMessageBox") as message_box:
            self.assertFalse(mw.MainWindow.restart_app(win))  # type: ignore[arg-type]

        # 新进程拉不起来：旧引擎必须恢复，且绝不能安排退出
        self.assertEqual(events, ["stop:True", "start_new", "restore_old"])
        self.assertFalse(win._restarting)
        message_box.warning.assert_called_once()

    def test_restart_detects_a_new_process_that_dies_immediately(self) -> None:
        """新进程起来又死 → 不能退旧实例，要恢复引擎并提示。

        这正是用户 2026-12-07 的现象：旧实例退了、新窗口一直没出现。
        现在旧实例会在 20 秒内盯着子进程，死了就自己继续服务。
        """
        from linx.ui import main_window as mw

        events: list[str] = []
        win = TestRestartOrder._FakeWindow(events)
        captured: dict[str, object] = {}

        def spawn_dead(program, args, workdir, log_path=""):
            events.append("start_new")
            return True, TestRestartOrder._Proc(rc=1)

        class _FakeTimer:
            @staticmethod
            def singleShot(delay, callback) -> None:
                events.append("quit_scheduled")
                captured["callback"] = callback

        with patch.object(mw, "_restart_command", return_value=("LinX.exe", [])), \
             patch.object(mw, "_new_restart_token", return_value="tok"), \
             patch.object(mw, "_spawn_detached", spawn_dead), \
             patch.object(mw, "QTimer", _FakeTimer), \
             patch.object(mw, "QMessageBox") as message_box:
            self.assertTrue(mw.MainWindow.restart_app(win))  # type: ignore[arg-type]
            captured["callback"]()  # type: ignore[operator]

        self.assertIn("restore_old", events, "新进程死了必须恢复旧引擎")
        self.assertNotIn("quit", events, "绝不能安排旧实例退出")
        self.assertFalse(win._restarting)
        message_box.warning.assert_called_once()

    def test_restart_times_out_when_new_instance_never_reports(self) -> None:
        """20 秒没握手也算失败（进程还活着但界面没起来）。"""
        from linx.ui import main_window as mw

        events: list[str] = []
        win = TestRestartOrder._FakeWindow(events)
        captured: dict[str, object] = {}

        def spawn(program, args, workdir, log_path=""):
            events.append("start_new")
            return True, TestRestartOrder._Proc()

        class _FakeTimer:
            @staticmethod
            def singleShot(delay, callback) -> None:
                captured["callback"] = callback

        with patch.object(mw, "_restart_command", return_value=("LinX.exe", [])), \
             patch.object(mw, "_new_restart_token", return_value="tok"), \
             patch.object(mw, "_spawn_detached", spawn), \
             patch.object(mw, "QTimer", _FakeTimer), \
             patch.object(mw, "QMessageBox") as message_box:
            self.assertTrue(mw.MainWindow.restart_app(win))  # type: ignore[arg-type]
            win._restart_deadline = 0.0          # 模拟已经等满 20 秒
            captured["callback"]()  # type: ignore[operator]

        self.assertIn("restore_old", events)
        self.assertNotIn("quit", events)
        message_box.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
