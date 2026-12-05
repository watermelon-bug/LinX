"""「自己看自己」该显示什么名字（§2.113，1.8.24）。

用户报的原话：

    > 我设置了用户名，我自己看到自己还是登录名，应该和原版一样显示用户名，
    > 除非用户名是空的。

根因是三层叠在一起，缺一条都复现不出这个现象：

1. ``Settings.load()`` 把系统登录名**兜底写进 ``user_name``** 并落盘 ——
   于是"用户没设昵称"和"用户设了昵称"在数据层再也分不开；
2. ``user_name`` 同时被当成"登录名"用（``LinxEngine`` 给 service 的两个
   入参填的是同一个值），协议层也分不清；
3. 设置页保存走 ``update_settings(user_name=…)``，那条路**只写配置文件**：
   不更新 ``service.user_name``（广播里还是老名字），也不发任何信号
   （界面不刷新）—— 所以磁盘上明明已经是新昵称，用户眼前还是登录名。

这里把三层各钉一条断言：数据层不再伪造昵称、改完名字协议层与界面同源、
清空昵称回落到登录名。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from linx.store.config import Settings, SettingsManager  # noqa: E402

try:
    import PySide6  # noqa: F401

    HAS_QT = True
except ImportError:  # pragma: no cover
    HAS_QT = False


# ======================================================================
# 一、数据层：user_name 是昵称，空就是"没设"
# ======================================================================


class TestNameFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")

    def _write(self, data: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def test_empty_nickname_falls_back_to_login(self) -> None:
        s = Settings()
        self.assertEqual(s.user_name, "", "新配置的昵称必须是空串，不许伪造")
        self.assertTrue(s.login_name, "系统登录名必须能取到")
        self.assertEqual(s.display_name, s.login_name)

    def test_nickname_wins_over_login(self) -> None:
        s = Settings(user_name="复刻秋")
        self.assertEqual(s.display_name, "复刻秋")

    def test_login_name_is_not_a_field(self) -> None:
        """登录名/显示名是派生属性：不序列化、不写进 settings.json。"""
        s = Settings(user_name="复刻秋")
        payload = s.to_dict()
        self.assertNotIn("login_name", payload)
        self.assertNotIn("display_name", payload)

    def test_load_missing_file_keeps_nickname_empty(self) -> None:
        """**首次启动不得把登录名当昵称落盘** —— 这是最原始的那个坑。"""
        s = Settings.load(self.path)
        self.assertEqual(s.user_name, "")
        self.assertTrue(s.display_name)

    def test_load_does_not_invent_nickname(self) -> None:
        self._write({"version": 4, "port": 2425})
        s = Settings.load(self.path)
        self.assertEqual(s.user_name, "", "老配置里没有 user_name 时不许补一个登录名")

    def test_load_reads_real_nickname(self) -> None:
        self._write({"version": 4, "user_name": "复刻秋"})
        self.assertEqual(Settings.load(self.path).display_name, "复刻秋")

    def test_roundtrip_keeps_empty_nickname(self) -> None:
        Settings.load(self.path).save(self.path)
        with open(self.path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self.assertEqual(raw.get("user_name", ""), "", "空昵称不要被写成登录名")
        self.assertNotIn("login_name", raw)
        self.assertEqual(Settings.load(self.path).display_name, Settings().login_name)

    def test_update_ignores_readonly_properties(self) -> None:
        """``SettingsManager.update`` 不能给只读属性赋值（会抛 AttributeError）。

        只读属性 ``hasattr`` 返回 True，老写法 ``if hasattr(...): setattr(...)``
        会在这里炸；一旦炸，整个"设置→确定"流程静默中断。
        """
        mgr = SettingsManager(self.path)
        self.addCleanup(lambda: getattr(mgr._timer, "cancel", lambda: None)())
        mgr.update(login_name="别人", display_name="别人")
        self.assertEqual(mgr.settings.user_name, "")
        self.assertEqual(mgr.settings.display_name, mgr.settings.login_name)

    def test_update_writes_nickname(self) -> None:
        mgr = SettingsManager(self.path)
        self.addCleanup(lambda: getattr(mgr._timer, "cancel", lambda: None)())
        mgr.update(user_name="复刻秋")
        mgr.flush()
        self.assertEqual(Settings.load(self.path).display_name, "复刻秋")


# ======================================================================
# 二、协议层 + 信号：改完名字，广播和界面同源
# ======================================================================


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过")
class TestSetUserName(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            os.makedirs(os.environ[key], exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])

        from linx.core.application import LinxApp

        self.app = LinxApp()
        # 不起网络：只验证"改名字 → 各处同步"。``set_absence`` 是改名广播的
        # 落点，这里换成一个记录器，既避开了未启动的传输层，也能断言"广播了"。
        self.broadcasts: list[int] = []
        self.app.engine.service.set_absence = (  # type: ignore[method-assign]
            lambda absence, signature=None: self.broadcasts.append(absence)
        )
        self.app.set_user_name("")
        self.broadcasts.clear()
        # 关掉 SQLite（否则测试结束会刷一串 ResourceWarning）
        self.addCleanup(self.app.shutdown, persist_settings=False)

    def test_change_syncs_service_settings_and_signal(self) -> None:
        got: list[str] = []
        self.app.selfNameChanged.connect(got.append)
        self.app.set_user_name("复刻秋")
        self.assertEqual(self.app.settings.user_name, "复刻秋")
        self.assertEqual(
            self.app.engine.service.user_name, "复刻秋",
            "广播里的 SenderName 必须立刻变成新昵称",
        )
        self.assertEqual(got, ["复刻秋"], "改完必须通知界面刷新")
        self.assertTrue(self.broadcasts, "改名要广播（BR_ABSENCE）")

    def test_login_name_matches_key(self) -> None:
        """``service.login_name`` 是系统账号，改昵称不该动它。"""
        login = self.app.settings.login_name
        self.assertEqual(self.app.engine.service.login_name, login)
        self.app.set_user_name("复刻秋")
        self.assertEqual(self.app.engine.service.login_name, login)

    def test_clear_falls_back_to_login(self) -> None:
        self.app.set_user_name("复刻秋")
        got: list[str] = []
        self.app.selfNameChanged.connect(got.append)
        self.app.set_user_name("")
        self.assertEqual(self.app.settings.user_name, "", "清空昵称要真的存下来")
        self.assertEqual(
            self.app.engine.service.user_name, self.app.settings.login_name,
            "昵称清空后广播里应是登录名，不是空串",
        )
        self.assertEqual(got, [self.app.settings.login_name])

    def test_same_name_does_not_rebroadcast(self) -> None:
        self.app.set_user_name("复刻秋")
        self.broadcasts.clear()
        self.app.set_user_name("复刻秋")
        self.assertEqual(self.broadcasts, [], "名字没变就不要重复广播/刷新")


# ======================================================================
# 三、界面：主窗「自己」那一行与资料区
# ======================================================================


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过")
class TestSelfPeerIdentity(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            os.makedirs(os.environ[key], exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])

        from linx.core.application import LinxApp

        # 直接读主窗的 ``self_peer()`` / ``_update_me_header()``，不需要真的
        # 建出窗口（也不需要起网络 —— 这两个方法只读配置与网卡列表）。
        self.app = LinxApp()
        self.login = self.app.settings.login_name
        self.addCleanup(self.app.shutdown, persist_settings=False)

    def _peer(self):
        """不建窗口，直接调 ``MainWindow.self_peer()``。

        那个方法只读 ``self.app``（配置 + 网卡列表），所以给一个只带 ``app``
        的壳就够了 —— 真的构造主窗要拉整棵控件树，对这条断言毫无必要。
        """
        from types import SimpleNamespace

        from linx.ui.main_window import MainWindow

        return MainWindow.self_peer(SimpleNamespace(app=self.app))

    def test_nickname_shows_up_for_itself(self) -> None:
        self.app.settings.user_name = "复刻秋"
        p = self._peer()
        self.assertEqual(p.name, "复刻秋")
        self.assertEqual(p.display_name, "复刻秋", "自己看自己也该是用户名")

    def test_empty_nickname_shows_login_name(self) -> None:
        self.app.settings.user_name = ""
        p = self._peer()
        self.assertEqual(p.name, "", "昵称空就是空，不要拿登录名顶替")
        self.assertEqual(p.login_name, self.login)
        self.assertEqual(
            p.display_name, self.login,
            "昵称留空时原版显示登录名，不是空白也不是 IP",
        )

    def test_peer_display_name_order(self) -> None:
        """对端同一套判据：备注名 > 用户名 > 登录名 > IP（§2.106）。"""
        from linx.model.peer import Peer

        p = Peer(ip="1.2.3.4", name="", login_name="zhangsan")
        self.assertEqual(p.display_name, "zhangsan")
        p.name = "张三"
        self.assertEqual(p.display_name, "张三")
        p.note = "老王"
        self.assertEqual(p.display_name, "老王")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TestEngineLogReachesTheFile(unittest.TestCase):
    """引擎的"日志"回调必须**同时**写进 ``linx.log``（1.8.30）。

    ★ 真实事故：``EngineCallbacks.log`` 被接成 ``lambda text: logged.emit(text)``，
      只丢给状态栏。打包版没有控制台、状态栏那行只闪 6 秒，于是用户按我说的
      去翻 ``linx.log`` 时看到的是**空的**（文件里只有 ``linx.service`` 自己
      那几行），整轮排查全落空。网络层的 ``Service.log()`` 一直是双写，
      唯独引擎这一路漏了。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        if not HAS_QT:      # pragma: no cover
            self.skipTest("没有 PySide6")
        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])

        from linx.core.application import LinxApp

        self.app = LinxApp()
        self.addCleanup(self.app.shutdown, persist_settings=False)

    def test_network_layer_log_is_not_written_twice(self) -> None:
        """网络层/传输层自己已经双写了，不许再经引擎回调写第二遍。

        ★ 实测过一遍：``Service.log`` 先 ``log.info``，再 ``on_log``；如果那条
          回调也负责写文件，``linx.log`` 里每条网线日志都出现两遍
          （0x9A 那几行就是这样），看着像在刷屏。
        """
        with self.assertLogs(level="INFO") as captured:
            self.app.engine.service.log("群共享报文【发】0x9A 明文 去重自测")
        hits = [line for line in captured.output if "去重自测" in line]
        self.assertEqual(len(hits), 1, hits)

    def test_engine_log_is_written_to_the_logger(self) -> None:
        seen: list[str] = []
        self.app.logged.connect(seen.append)
        with self.assertLogs("linx.app", level="INFO") as captured:
            self.app._emit_log("群共享：收到 172.24.28.89 的 2 条清单")  # noqa: SLF001
        self.assertIn("群共享：收到 172.24.28.89 的 2 条清单",
                      "\n".join(captured.output), "必须落到日志文件")
        self.assertEqual(seen, ["群共享：收到 172.24.28.89 的 2 条清单"],
                         "状态栏那一路也不能丢")
