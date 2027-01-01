"""界面层冒烟测试（离屏）。

用 ``QT_QPA_PLATFORM=offscreen`` 在没有显示器的环境里把界面真的构造出来，
验证的不是像素，而是"点得到、不炸"：

  * 主窗口能装配（好友树 / 详情面板 / 传输面板 / 菜单 / 状态栏）
  * 引擎能在同一进程里启动
  * 聊天窗口能打开、能渲染消息、能加载历史
  * 设置、聊天记录、接收确认这些对话框能构造
  * 8 套皮肤切换不抛异常

配置与数据目录被重定向到临时目录，因此不会污染真实用户数据。

注意：offscreen 平台下 Qt 的某些能力（系统托盘、真实渲染）不可用，
所以这里**不**断言托盘存在、也不断言窗口尺寸，只断言不崩。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 必须在导入 PySide6 之前设置
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401

    HAS_QT = True
except ImportError:  # pragma: no cover
    HAS_QT = False

if HAS_QT:  # 截图遮罩那组用例直接构造鼠标/键盘事件，这两个模块要用到
    from PySide6.QtCore import QEvent, QPoint, QRect, Qt


#: 端口取号挪到 ``tests/_ports.py``（两个测试模块共用一份）。
#:
#: ⚠️ 这里原来有个**降级分支**："严格模式（UDP+TCP 都验）挑不出来就只验 UDP"。
#: 那个分支是错的 —— 引擎在**同一个端口号**上要同时绑 UDP 和 TCP，返回一个
#: TCP 绑不上的号，只会让 setUp 报一句更难懂的错。真正的病因是
#: ``bind(0)`` 连号 + 排除区间宽 100，已按"从区间外挑号"解决，见该模块注释。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ports import free_udp_port  # noqa: E402


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过界面测试")
class TestUISmoke(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        # 把配置与数据目录重定向到临时目录
        os.environ["APPDATA"] = os.path.join(cls.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(cls.tmp.name, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(cls.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            os.makedirs(os.environ[key], exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    # ------------------------------------------------------------------

    def setUp(self) -> None:
        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])

        from linx.core.application import LinxApp

        self.app = LinxApp()
        self.app.settings.user_name = "测试机"
        self.app.settings.start_minimized = False
        self.app.settings.auto_accept_files = False
        self.app.settings.notify_peer_online = False
        self.app.settings.sound_enabled = False

        # 取一个空闲端口再启动；**失败就换端口重试**。
        #
        # 为什么必须重试：本机常跑着原版飞秋/飞鸽，它们会占住一批 49xxx 端口
        # （实测 netsh 的排除区间之外也会出现 WinError 10013/10048）。
        # 而"先探测拿到号、再关掉、再让引擎去绑"之间永远存在一个窗口 ——
        # 完整套件连跑时偶发命中，表现为本用例"引擎起不来"。
        # 这个测试要验证的是**界面能装配**，不是操作系统的端口分配策略，
        # 所以遇到端口不可用就换一个，而不是把环境噪声算成产品缺陷。
        errors: list[str] = []
        self.app.errorOccurred.connect(errors.append)

        started = False
        for _ in range(8):
            self.app.settings.port = free_udp_port()
            errors.clear()
            if self.app.start():
                started = True
                break
            # 起不来也要**收干净**：失败的 start() 可能已经把 UDP/TCP
            # 其中一个占住了，不收的话下一次重试会和上一次打架，
            # 8 次重试就变成"8 次都撞自己"。
            #
            # 只 ``stop()`` 不 ``shutdown()`` —— shutdown 会把 SQLite 关掉
            # （试过：立刻变成 "Cannot operate on a closed database"，
            # 后面的用例全炸）。
            try:
                self.app.stop()
            except Exception:  # noqa: BLE001 - 只是清理，不该掩盖真正的断言
                pass
        self.assertTrue(
            started,
            f"引擎连续 8 次都起不来，最后端口 {self.app.settings.port}"
            + (f"；上报错误：{errors}" if errors else ""),
        )

        from linx.ui.main_window import MainWindow

        self.window = MainWindow(self.app)
        self.window.aboutToQuit.connect(self.app.shutdown)

    def tearDown(self) -> None:
        try:
            self.window._force_quit = True  # noqa: SLF001 - 测试用，绕开"最小化到托盘"确认
            self.window.close()
        finally:
            try:
                self.app.shutdown()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------

    def test_me_name_is_elided_not_clipped(self) -> None:
        """★★ 1.10.14（用户 2026-12-12，Linux）：昵称在 205px 面板里显示不全。

        根因：昵称标签用的是 RichText，sizeHint 等于整串文字宽度；面板放不下时
        Qt 只能把标签右边裁掉，看起来就是"名字被切一半"。
        现在改成纯文本 + 允许压缩 + 按宽度加省略号。
        """
        win = self.window
        win.resize(205, 605)
        self.app.settings.user_name = "deepos-very-long-user-name"
        win._me_header_key = None          # noqa: SLF001 - 强制重新渲染
        win._update_me_header()            # noqa: SLF001
        win.show()
        self.qapp.processEvents()
        win.resize(205, 605)
        self.qapp.processEvents()

        shown = win.me_name.text()
        self.assertTrue(shown, "昵称不该是空的")
        self.assertTrue(shown.endswith("…"), f"长昵称应以省略号结尾，实际 {shown!r}")
        # 关键：文字宽度不得超过标签可用宽度（否则就是被裁而不是省略）
        self.assertLessEqual(
            win.me_name.fontMetrics().horizontalAdvance(shown),
            win.me_name.width() + 1,
            "昵称被裁掉了：省略后的文字仍比标签宽",
        )

        # 短名字必须原样显示（不能被误省略）
        self.app.settings.user_name = "deepos"
        win._me_header_key = None      # noqa: SLF001
        win._update_me_header()        # noqa: SLF001
        self.qapp.processEvents()
        self.assertEqual(win.me_name.text(), "deepos")

    def test_dock_snaps_window_top_to_screen_top(self) -> None:
        """★★ 1.10.2：贴顶收起/展开后，窗口上沿必须**正好**贴着工作区顶边。

        用户报障：收起时窗口"伸进屏幕上边里面"，展开后标题栏还被顶在屏幕外。
        """
        win = self.window
        win.resize(205, 605)
        top = win._screen_top()          # noqa: SLF001
        win.move(320, top - 12)          # 故意让它探进屏幕上方

        win._apply_dock_size(True)       # noqa: SLF001
        self.assertEqual(win.y(), top, "收起后没有吸附到屏幕顶")
        self.assertEqual(win.height(), win._DOCK_EDGE)  # noqa: SLF001

        win._apply_dock_size(False)      # noqa: SLF001
        self.assertEqual(win.y(), top, "展开后上沿也没对齐屏幕顶")
        self.assertGreaterEqual(win.height(), win.minimumHeight())

    def test_dock_edge_hit_is_limited_to_panel_width(self) -> None:
        """★★ 1.10.2：收起后**只有面板上方那一段顶边**能触发展开。

        用户报障：贴顶收起后，鼠标到屏幕顶部**任何位置**都会把面板滑出来。
        根因是旧实现只判 y、不判 x，整条顶边都成了热区。
        """
        win = self.window
        win.resize(205, 605)
        win.move(300, 0)          # 贴顶，横向 300..505
        win._docked = True        # noqa: SLF001 - 直接置位，避免真的收边条

        self.assertTrue(win._is_on_dock_edge(350, 1), "面板正上方应触发展开")   # noqa: SLF001
        self.assertTrue(win._is_on_dock_edge(300, 2), "左边缘应触发")            # noqa: SLF001
        self.assertFalse(win._is_on_dock_edge(900, 1), "右侧远处不该触发")        # noqa: SLF001
        self.assertFalse(win._is_on_dock_edge(50, 1), "左侧远处不该触发")         # noqa: SLF001
        self.assertFalse(win._is_on_dock_edge(350, 200), "不在顶部不该触发")      # noqa: SLF001

    def test_edge_resize_cursor_is_cleared_inside_window(self) -> None:
        """★★ 1.10.2：边缘光标必须能可靠还原，且不依赖子控件是否吃到 MouseMove。

        用户报障（三连）：横向/纵向边缘滑过、拖动释放后进入窗口内部，都会残留
        双箭头。旧实现把光标设在子控件上 —— 子控件没开 mouseTracking 就再也
        收不到事件，永远清不掉。现在改成应用级覆盖 + 定时校正。
        """
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        win = self.window.open_chat("192.168.1.61", focus=False, show=False)  # noqa: SLF001
        try:
            win._set_edge_cursor(Qt.Edge.LeftEdge)  # noqa: SLF001
            self.assertTrue(win._edge_override, "边缘应进入覆盖光标状态")  # noqa: SLF001
            self.assertEqual(QApplication.overrideCursor().shape(), Qt.SizeHorCursor)

            win._set_edge_cursor(Qt.Edge(0))  # noqa: SLF001
            self.assertFalse(win._edge_override, "回到内部必须退出覆盖状态")  # noqa: SLF001
            self.assertIsNone(QApplication.overrideCursor())
        finally:
            win._set_edge_cursor(Qt.Edge(0))  # noqa: SLF001
            win.close()

    def test_chat_title_bar_has_no_hand_cursor(self) -> None:
        """1.10.2（用户要求）：聊天窗标题栏不显示手掌光标。"""
        from PySide6.QtCore import Qt

        win = self.window.open_chat("192.168.1.62", focus=False, show=False)  # noqa: SLF001
        self.assertNotEqual(win.title_bar.cursor().shape(), Qt.OpenHandCursor)
        self.assertNotEqual(win.title_bar.cursor().shape(), Qt.ClosedHandCursor)

    def test_knock_message_shakes_chat_window(self) -> None:
        """收到窗口抖动必须**真的抖窗**，并自动把聊天窗开出来。

        README §3.1 声称"收发两侧都实现（接收侧真实抖窗）"，但此前没有
        任何测试盯住这条路径 —— 只测过"把 KNOCK 气泡塞进已开的聊天窗"。
        抖窗是这条功能唯一的外部可见效果，漏测就等于没测。
        """
        from linx.model.message import Direction, Message, MessageKind

        peer_ip = "192.168.1.60"
        shaken: list[str] = []
        original = self.window._shake_chat_window  # noqa: SLF001
        # 换掉真正的动画（420ms 位移），只记录"被叫过"—— 动画本身没法断言，
        # 但"收到 KNOCK 是否走到抖窗这一步"完全可以，而那才是会出错的环节。
        self.window._shake_chat_window = shaken.append  # type: ignore[method-assign]  # noqa: SLF001
        try:
            self.window._on_message(  # noqa: SLF001
                Message(
                    peer_ip=peer_ip,
                    direction=Direction.IN,
                    kind=MessageKind.KNOCK,
                    peer_name="李四",
                )
            )
        finally:
            self.window._shake_chat_window = original  # type: ignore[method-assign]  # noqa: SLF001

        self.assertEqual(shaken, [peer_ip], "收到 KNOCK 没有触发抖窗")

        # 对方还没开过聊天窗时，也应被自动开出来（否则"抖"无可抖）
        win = self.window.chat_windows.get(peer_ip)
        self.assertIsNotNone(win, "收到 KNOCK 后应自动打开聊天窗口")

        # KNOCK 不应被算成未读消息，也不该走"新消息"那条分支
        self.assertNotIn(peer_ip, self.window._unread)  # noqa: SLF001

    def test_knock_shake_duration_and_wayland_target(self) -> None:
        """抖动时长 2s（2027-01-01 用户要求）；Wayland 下抖内容而非窗口。

        Wayland 合成器忽略窗口 move()，动 pos 属性抖不起来（Ubuntu 实测
        只弹提示不抖）——改为抖 centralWidget（窗口内子控件移动不受限）。
        """
        win = self.window
        peer_ip = "192.168.1.61"
        old_wayland = win._wayland
        try:
            win._wayland = False
            chat = win.open_chat(peer_ip, focus=False)
            win._shake_chat_window(peer_ip)  # noqa: SLF001
            anim = win._shake_animation  # noqa: SLF001
            self.assertIsNotNone(anim)
            self.assertEqual(anim.duration(), 2000, "抖动时长应为 2 秒")
            self.assertIs(anim.targetObject(), chat, "非 Wayland 抖窗口本身")
            anim.stop()

            win._wayland = True
            chat = win.open_chat(peer_ip, focus=False)
            win._shake_chat_window(peer_ip)  # noqa: SLF001
            anim = win._shake_animation  # noqa: SLF001
            self.assertIs(anim.targetObject(), chat.centralWidget(),
                          "Wayland 下应抖 centralWidget（内容），窗口 pos 被合成器忽略")
            self.assertEqual(anim.duration(), 2000)
            anim.stop()
        finally:
            win._wayland = old_wayland
            win._shake_animation = None  # noqa: SLF001

    def test_knock_is_ignored_when_disabled_in_settings(self) -> None:
        """设置里关掉"允许窗口抖动"后，主动抖对方必须变成空操作。"""
        sent: list[str] = []
        original = self.app.send_knock
        # 替身要返回"发出去了"的东西 —— 返回 None 现在表示"被 15 秒限流"（§2.184），
        # 主窗会据此去开聊天窗写那句「您不能频繁地发送闪屏振动。」
        self.app.send_knock = lambda ip: sent.append(ip) or object()  # type: ignore[method-assign]

        old = self.app.settings.knock_enabled
        try:
            self.app.settings.knock_enabled = False
            self.window._knock("192.168.1.61")  # noqa: SLF001
            self.assertEqual(sent, [], "关掉开关后不应发出抖动")

            self.app.settings.knock_enabled = True
            self.window._knock("192.168.1.61")  # noqa: SLF001
            self.assertEqual(sent, ["192.168.1.61"], "开关打开后应当发出抖动")
        finally:
            self.app.send_knock = original  # type: ignore[method-assign]
            self.app.settings.knock_enabled = old

    def test_knock_is_throttled_with_a_message_area_hint(self) -> None:
        """§2.184：15 秒内重复抖动 → **不发送**，只在消息区留原版那句蓝字。"""
        peer_ip = "192.168.1.62"
        sent: list[str] = []
        original = self.app.send_knock
        self.window.open_chat(peer_ip, focus=False)
        try:
            self.app.send_knock = lambda ip: sent.append(ip) or object()  # type: ignore[method-assign]
            self.window._knock(peer_ip)      # noqa: SLF001
            self.assertEqual(sent, [peer_ip])

            # 引擎限流时返回 None —— 主窗必须把它翻译成那句提示，而不是静默
            self.app.send_knock = lambda ip: None  # type: ignore[method-assign]
            self.window._knock(peer_ip)      # noqa: SLF001
            self.assertEqual(sent, [peer_ip], "被限流后仍在发送")
            body = self.window.chat_windows[peer_ip].message_view.toPlainText()
            self.assertIn("您不能频繁地发送闪屏振动。", body)
        finally:
            self.app.send_knock = original  # type: ignore[method-assign]  # noqa: SLF001

    def test_rich_text_marker_is_rendered_in_message_stream(self) -> None:
        """飞秋的 ``{/font;...;}`` 标记要变成样式，不能出现在消息区的文字里。

        回归点：真机测试时消息区直接把整条标记显示出来了 ——
        ``你是谁 {/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}``。

        （消息区从气泡改成原版那种连续文本流后，这条断言从"气泡正文控件"
        挪到了 MessageView 上，验的还是同一件事。）
        """
        from linx.model.message import Direction, Message, MessageKind
        from linx.ui.message_view import MessageView
        from linx.ui.theme import get_palette

        raw = "你是谁\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}"
        msg = Message(
            peer_ip="192.168.1.61",
            text="你是谁",
            direction=Direction.IN,
            kind=MessageKind.TEXT,
            rich_source=raw,
        )
        view = MessageView(get_palette(self.app.settings.skin))
        self.addCleanup(view.deleteLater)
        view.append_message(msg, "张三")

        text = view.plain_text()
        self.assertNotIn("{/font", text)
        self.assertNotIn("8404992", text)
        self.assertIn("你是谁", text)
        self.assertIn("#004080", view.toHtml(), "颜色应来自标记里的 COLORREF")

    def test_port_set_before_start_actually_takes_effect(self) -> None:
        """回归：``LinxApp`` 在 __init__ 里就把引擎建好了，而引擎把端口
        固化在构造期；因此"先构造、再改 settings.port、最后 start()"这条
        最常见的用法曾静默失效 —— 引擎仍旧去抢 2425，本机一开着飞秋就
        必然 WinError 10013。这里显式盯住"端口确实被换掉了"。
        """
        from linx.core.application import LinxApp

        # setUp 已构造并 start() 了一个 LinxApp，它正占着临时目录里的 linx.db。
        # 本例要验证的恰恰是"再构造一个 → 改端口 → start"，所以第二个实例必须
        # 用独立数据目录：否则两个 History() 同开一个库，阶段迁移的 UPDATE
        # 会撞 sqlite 锁（夹具问题，不是产品缺陷）。
        isolated_data = os.path.join(self.tmp.name, "port_rebind_data")
        isolated_config = os.path.join(self.tmp.name, "port_rebind_config")
        os.makedirs(isolated_data, exist_ok=True)
        os.makedirs(isolated_config, exist_ok=True)
        isolated_env = {
            "APPDATA": isolated_config,
            "LOCALAPPDATA": isolated_data,
            "XDG_CONFIG_HOME": isolated_config,
            "XDG_DATA_HOME": isolated_data,
        }
        with patch.dict(os.environ, isolated_env):
            app = LinxApp()
            target = free_udp_port()
            app.settings.port = target
            try:
                self.assertTrue(app.start(), "改过端口后应能启动")
                self.assertEqual(app.engine.port, target)
            finally:
                app.shutdown()

    def test_main_window_shows_product_name_and_version(self) -> None:
        """★ 1.9.0 用户要求：主界面显示 **英文名 + 版本号**（``LinX 1.9.0``）。

        三处都必须带版本：自绘标题栏那行文字、窗口标题、托盘提示。
        某处手拼 ``APP_DISPLAY_NAME + __version__`` 就会变成"邻讯 1.9.0"，
        和别处不一致（§2.135 收尾时真漏过一处，是搜出来的）。
        """
        from linx import APP_TITLE, __version__

        # ★ 判据不写死版本号：写死一个数字，每次发版这条就假失败（1.9.42 又踩一次）
        self.assertEqual(APP_TITLE, f"LinX {__version__}")
        self.assertEqual(self.window.title_bar.title_label.text(), APP_TITLE)
        self.assertTrue(self.window.windowTitle().startswith(APP_TITLE),
                        self.window.windowTitle())

    def test_main_window_constructed(self) -> None:
        self.assertIsNotNone(self.window.peer_tree)
        self.assertIsNotNone(self.window.detail)
        self.assertTrue(self.window.windowTitle())
        # 状态栏应有"在线 x / 共 y"这类信息
        self.assertTrue(self.window.status_right.text())

    def test_main_window_matches_original_layout(self) -> None:
        """主界面照原版分层：资料区 / 提示条 / 搜索 / 图标行 / 列表 / 底排。

        最要紧的四条：

          1. **没有菜单栏** —— 原版主窗口没有，入口收在右上角那个气泡按钮里；
          2. 气泡菜单是**原版那 5 项**（§2.17 从虚机原版抄的），不是自己编的四级子菜单；
          3. 签名栏是可编辑的 ``QLineEdit``，不是只读标签；
          4. 三处图标全都真的画出来了（自绘矢量图坐标写错只出空图，不报错）。
        """
        from PySide6.QtWidgets import QLineEdit, QMenu, QToolButton

        win = self.window

        # 1) 菜单挂在右上角按钮上，而不是 menuBar
        self.assertIsInstance(win.menu_btn.menu(), QMenu)

        # 2) 气泡菜单：原版前三项开关保留；两处错标签都改成「关于…」；
        #    「新增功能和在线教程」按用户要求删除（协议说明移到 docs/）。
        titles = [a.text() for a in win.menu_btn.menu().actions() if not a.isSeparator()]
        self.assertEqual(
            titles[:4],
            [
                "主窗口始终保存在其他窗口前端",
                "主面板自动停靠隐藏",
                "开机自动运行此程序",
                "关于…",
            ],
        )
        self.assertNotIn("新增功能和在线教程", titles)
        self.assertEqual(
            titles[4:],
            ["查看运行日志", "设置…", "聊天记录", "重启应用", "重置应用…", "退出"],
        )
        for act in win.menu_btn.menu().actions()[:3]:
            self.assertTrue(act.isCheckable(), "前三项原版就是勾选开关")

        # 3) 签名可编辑
        self.assertIsInstance(win.signature_edit, QLineEdit)
        self.assertFalse(win.signature_edit.isReadOnly())

        # 4) 两处图标入口：图标行 4 个 + 底排 12 个（1 大圆钮 + 原版 5+6 两行）= 16。
        #    （"文件传输面板"那两颗删掉了 —— 原版没有，进度只看聊天窗，§2.14。
        #     早期版本还多算过一颗"我的资料"：那颗按钮现在不存在，资料区是
        #     `InitialsAvatar` 头像（点头像 = 打开设置，照原版 §2.15），
        #     §2.18 逐颗点开原版也只在图标行点到 4 颗、底排点到 11 颗 + 大圆钮。
        #     所以 16 是照着原版数的，17 是当年那颗多余按钮留下的旧账。）
        self.assertEqual(len(win._main_icons), 16)  # noqa: SLF001
        for btn, name, _muted in win._main_icons:  # noqa: SLF001
            self.assertIsInstance(btn, QToolButton)
            self.assertFalse(btn.icon().isNull(), f"图标 {name} 没画出来")

    def test_icon_bar_has_the_original_four_icons(self) -> None:
        """图标行照原版只有 4 颗，而且是**切换主窗视图**（§2.18 点开实测）。

        原版 4 颗点开后的实测结果：①联系人（好友树）②群 ③最近联系人 ④飞秋空间。
        第一版把它们当成"菜单"，第 3 颗还挂了个 14 项菜单 —— 那是错的。
        """
        win = self.window
        bar_icons = [name for _btn, name, _muted in win._main_icons[:4]]  # noqa: SLF001
        self.assertEqual(bar_icons, ["message", "chat-group", "recent", "globe"])
        # ★ 1.7.8 更正：第 2 颗「群」**带小箭头菜单** —— 官方说明方式一就是
        #   "点击主界面群栏目的小箭头，在弹出菜单里选择「新建群」"
        #   （`docs/feiq18-official/30.txt`）。旧断言"4 颗都没菜单"是 1.6 时代
        #   没看出那颗箭头留下的，按原版改正；其余 3 颗仍然只有"切视图"。
        from PySide6.QtWidgets import QToolButton

        for index, btn in enumerate(win.icon_tabs):
            if index == 1:
                self.assertIsNotNone(btn.menu(), "群那颗的小箭头菜单不能丢")
                self.assertEqual(btn.popupMode(), QToolButton.MenuButtonPopup)
            else:
                self.assertIsNone(btn.menu())
        # 主窗内容区是一个 4 页的堆栈，默认显示"联系人"
        self.assertEqual(win.body.count(), 4)
        self.assertEqual(win.body.currentIndex(), 0)
        for index in range(4):
            win._switch_view(index)  # noqa: SLF001
            self.assertEqual(win.body.currentIndex(), index)
        win._switch_view(0)  # noqa: SLF001

    def test_group_view_starts_with_create_or_search_row(self) -> None:
        """★ 1.7.8：「群」视图第一行是原版那句「创建或搜索群(双击)」。

        官方说明（`docs/feiq18-official/30.txt`）方式二就是"双击列表中的
        「创建或搜索群」"。第一行的 ``UserRole`` 必须是**空串**（哨兵行）——
        双击它弹「新建群 / 搜索群」菜单，双击真正的群行才开群。
        """
        from linx.ui.main_window import GROUP_CREATE_ROW

        win = self.window
        self.assertGreaterEqual(win.group_list.count(), 1)
        head = win.group_list.item(0)
        self.assertEqual(head.text(), GROUP_CREATE_ROW)
        self.assertEqual(str(head.data(Qt.UserRole) or ""), "", "哨兵行不带群号")

    def test_group_tab_has_the_arrow_menu(self) -> None:
        """★ 1.7.8：图标行第 2 颗「群」带**小箭头菜单**（官方说明方式一）。

        "点击主界面群栏目的小箭头，在弹出菜单里选择新建群"。用
        ``MenuButtonPopup`` 而不是 ``InstantPopup``：点图标主体要**仍然切视图**，
        只有右边那条小箭头弹菜单。
        """
        from PySide6.QtWidgets import QToolButton

        btn = self.window.icon_tabs[1]
        self.assertEqual(btn.popupMode(), QToolButton.MenuButtonPopup)
        menu = btn.menu()
        self.assertIsNotNone(menu, "群那颗必须有菜单，否则没有「新建群」入口")
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]
        # ★ 1.7.9：原版是**四项**（§2.85 实机截图：菜单 120x100、四行、行高 24），
        #   官方说明那页只提了建群和搜索群，导入/导出是点开才看到的。
        self.assertEqual(
            texts, ["新建群", "搜索群", "导出群信息", "导入群信息"]
        )

    def test_new_group_from_main_does_not_open_the_group_window(self) -> None:
        """★ 1.7.12：主界面点「新建群」**只弹对话框**，不许顺带开群聊窗。

        1.7.11 及以前，`_new_group_from_main()` 为了调到窗口上的 ``new_group()``，
        先 ``open_group_chat()`` —— 于是点一次「新建群」，背后先冒出一个空荡荡的
        群聊窗口（用户截图问"这个窗口弹出来的意义是什么"）。原版实测
        （README §2.85 ⑥）是：点确定后对话框关掉、主窗群列表多一行，**不打开**
        群窗口。

        判据不用看界面：``open_group_chat`` 是否被调过 + ``_group_window`` 是否
        留了下来。两者都能在不亮屏的环境里断言。
        """
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog

        from linx.model import groups as groups_mod
        from linx.ui.group_panels import NewGroupDialog
        from linx.ui.main_window import MainWindow

        win = self.window
        before = [dict(g) for g in (self.app.settings.chat_groups or [])]

        opened: list[int] = []
        real_open = MainWindow.open_group_chat

        def spy(inner_self, *a, **kw):
            opened.append(1)
            return real_open(inner_self, *a, **kw)

        def fake_exec(dlg):
            dlg.name_edit.setText("开机不弹窗")
            dlg.table.set_all(True)
            return QDialog.Accepted

        with patch.object(MainWindow, "open_group_chat", spy), patch.object(
            NewGroupDialog, "exec", fake_exec
        ):
            win._new_group_from_main()  # noqa: SLF001

        # 收尾：把群从引擎缓存和配置里都摘掉，免得影响同进程里后面的用例
        made = [
            g for g in (self.app.settings.chat_groups or [])
            if g.get("name") == "开机不弹窗"
        ]
        self.addCleanup(
            lambda: (
                [groups_mod.remove(self.app.engine.groups(), g["id"]) for g in made],
                self.app.update_settings(chat_groups=before),
                win._reload_group_view(),  # noqa: SLF001
            )
        )

        self.assertEqual(opened, [], "建群不该打开群聊窗口")
        self.assertIsNone(
            getattr(win, "_group_window", None), "群窗口对象不该被建出来"
        )
        self.assertTrue(made, "群没建进 chat_groups")
        # 群列表里要立刻多这一行（哨兵行之外）。行文本带成员数后缀，
        # 所以按**群号**对位，不按名字前缀匹配。
        shown = {
            str(win.group_list.item(i).data(Qt.UserRole) or "")
            for i in range(win.group_list.count())
        }
        self.assertIn(made[0]["id"], shown, "主窗群列表没刷新出新群")

    def test_bottom_bar_matches_original_five_plus_six(self) -> None:
        """底排 = 左下大圆钮（主菜单）+ 右侧 **5+6 两行**共 11 颗。

        行1-2 那颗是**协议内的文件共享**（`0x90~0x95`，§2.84），1.6.1 按用户
        要求「按钮位置和弹窗全面对标」恢复。★ 它**不是** 1.5.16 删掉的那颗
        「查看用户Windows共享文件」（那个走 SMB，只有 Windows 有）。
        """
        win = self.window
        bottom = [name for _btn, name, _muted in win._main_icons[4:]]  # noqa: SLF001
        # ★ 第 9 颗是 `wrench` 不是 `settings`：§2.186 起设置改用**自绘扳手**，
        #   22px 下齿轮会和"太阳"糊成一团。判据当时没跟着改。
        self.assertEqual(
            bottom,
            ["menu",
             "calendar", "share", "log", "globe", "apps",
             "refresh", "users", "wrench", "file", "search", "help"],
        )
        # 行1 第 2 颗 = 文件共享，点开就是那个聚合窗口
        # （_main_icons 顺序：4 颗图标行 → 大圆钮 → 行1 ×5 → 行2 ×6）
        self.assertEqual(
            win._main_icons[6][1], "share",  # noqa: SLF001
            "底排行1-2 必须是「文件共享」（原版那颗橙色文件夹）",
        )
        # 大圆钮 = 主菜单（原版 18 项，复写版按能力对齐）
        self.assertIsNotNone(win.me_button.menu())

    def test_main_button_tooltip_and_no_disabled_items(self) -> None:
        """★ 1.9.81：☰ 悬浮显示“主菜单”，菜单里不许有点不动的项。"""
        win = self.window
        self.assertEqual(win.me_button.toolTip(), "主菜单")
        disabled = [
            act.text() for act in win.me_button.menu().actions()
            if not act.isSeparator() and not act.isEnabled()
        ]
        self.assertEqual(disabled, [], f"主菜单还留着点不动的项：{disabled}")

    def test_fake_refresh_and_log_menus_are_gone(self) -> None:
        """★ 1.9.81：两个 5 项菜单每项都跑同一段代码，删掉改成一步到位。"""
        win = self.window
        buttons = {name: btn for btn, name, _muted in win._main_icons}  # noqa: SLF001

        refresh = buttons["refresh"]
        self.assertIsNone(refresh.menu(), "刷新按钮不该再弹假菜单")
        with patch.object(win.app, "refresh") as mocked:
            refresh.click()
            mocked.assert_called_once_with()

        log = buttons["log"]
        self.assertIsNone(log.menu(), "日志按钮不该再弹假菜单")
        with patch.object(win, "_open_history") as mocked:
            log.click()
            mocked.assert_called_once_with(None)

    def test_empty_hint_names_the_port_when_it_is_not_2425(self) -> None:
        """一个用户都没发现时，提示要能点出"端口不对"这个最常见的原因。

        为什么值得一条用例：端口被改成非 2425 之后，飞秋既收不到我们的广播、
        我们也收不到它的 —— 界面上只有"在线数 0"，原来的提示让人去查防火墙，
        完全指不到点上。真实踩过一次（`--port 32999` 被写进了正式配置）。
        """
        tree = self.window.peer_tree

        tree.set_listen_port(2425)
        self.assertIn("防火墙", tree.empty_hint.text())
        self.assertNotIn("当前监听端口", tree.empty_hint.text())

        tree.set_listen_port(32999)
        self.assertIn("当前监听端口 32999", tree.empty_hint.text())
        self.assertIn("2425", tree.empty_hint.text())

    def test_peer_tree_has_three_fixed_top_nodes(self) -> None:
        """好友树：3 个固定顶层节点，未分组好友挂在「对方未分组好友」下（§2.18）。

        §2.18 的**判决实验**：点「我的好友」的 ▼ 折叠时，「对方未分组好友」
        连同里面的好友一起消失 ⇒ 它是「我的好友」的**子分组**，不是直挂的好友。
        它的文字色也是**青色 #007aa2**，与其余分组的纯蓝 #0000ff 不同。
        """
        from linx.model.peer import Peer

        tree = self.window.peer_tree
        peers = [
            Peer(ip="192.168.1.10", name="甲", host="PC-A", group="PC"),
            Peer(ip="192.168.1.11", name="乙", host="PC-B", group=""),
        ]
        tree.populate(
            [("我的好友", [peers[1]]), ("PC", [peers[0]])],
            {"192.168.1.10", "192.168.1.11"},
            self_peer=self.window.self_peer(),
        )
        self.qapp.processEvents()

        top = [tree.tree.topLevelItem(i) for i in range(tree.tree.topLevelItemCount())]
        # 标题格式是「组名 (数量)」—— **单空格**（§2.19 放大对比原版，
        # 两个空格时"友"和"("之间会明显拉开）。
        self.assertEqual([t.text(0).rsplit(" (", 1)[0] for t in top],
                         ["我的好友", "自己", "黑名单"])
        # 我的好友 = 2 个子分组（对方未分组好友 + PC）
        self.assertEqual(top[0].text(0), "我的好友 (2)")
        self.assertEqual(top[0].childCount(), 2)
        ungrouped = top[0].child(0)
        self.assertEqual(ungrouped.text(0), "对方未分组好友 (1)")
        if tree.palette.is_apple:
            # Apple 格局：分组标题统一是"小节标题"次要灰
            self.assertEqual(
                ungrouped.foreground(0).color().name().lower(),
                tree.palette.text_muted.lower(),
            )
        else:
            self.assertEqual(ungrouped.foreground(0).color().name(), "#007aa2")
        # 好友行是自绘 widget（不是纯文本），所以只验数量
        self.assertEqual(ungrouped.childCount(), 1)
        sub = top[0].child(1)
        self.assertEqual(sub.text(0), "PC (1)")
        self.assertEqual(sub.childCount(), 1)
        # 自己那一支有且只有一行
        self.assertEqual(top[1].childCount(), 1)
        self.assertEqual(top[2].childCount(), 0)

        # 原版格局（钢蓝）下的颜色不能被 Apple 改动带跑：未分组仍是青色 #007aa2
        from linx.ui.theme import get_palette

        try:
            tree.apply_palette(get_palette("steel"))
            tree.populate(
                [("我的好友", [peers[1]]), ("PC", [peers[0]])],
                {"192.168.1.10", "192.168.1.11"},
                self_peer=self.window.self_peer(),
            )
            self.qapp.processEvents()
            top0 = tree.tree.topLevelItem(0)
            self.assertEqual(
                top0.child(0).foreground(0).color().name(), "#007aa2"
            )
        finally:
            tree.apply_palette(self.window.theme.palette)


    def test_peer_context_menu_keeps_every_item(self) -> None:
        """右键菜单的条目必须真的**留在菜单里**。

        这条是个真 bug 的回归：PySide6 的 ``QMenu.addAction(QAction)`` 对
        **没有 parent** 的 QAction 不接管所有权 —— 临时对象被 GC 之后动作就
        被销毁、从菜单里静默消失。实测那时的右键菜单只剩一个「排序方式」
        子菜单，其余全空。修法是把菜单当 parent 传进去。
        """
        import gc

        from PySide6.QtGui import QAction
        from linx.model.peer import Peer

        tree = self.window.peer_tree
        tree.populate(
            [("PC", [Peer(ip="192.168.1.10", name="甲", host="PC-A", group="PC")])],
            {"192.168.1.10"},
        )
        self.qapp.processEvents()
        peer_item = tree.tree.topLevelItem(0).child(0).child(0)

        menu = tree.build_context_menu(peer_item)
        gc.collect()  # ★ 不给 parent 的动作会在这一步消失
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]

        for want in ("发送消息", "发送文件", "发送文件夹", "查看更改用户名及用户资料",
                     "诊断对方在线状态", "把好友移动到组…", "我的好友分组下成员自动分组",
                     "对方在线时自动发送信息", "新建组", "修改组名", "排序",
                     "增加其他网络好友…", "好友列表中暂时显示对方版本号",
                     "个人及系统设置…", "外观设置…", "显示清爽资料", "最近联系人",
                     "其它功能", "刷新"):
            self.assertIn(want, texts, f"原版右键菜单里的「{want}」丢了")

        # 截图实证（§2.32）：联系人行上「组织权限设置」「修改组名」是灰的
        by_text = {a.text(): a for a in menu.actions()}
        self.assertFalse(by_text["组织权限设置"].isEnabled(),
                         "组织权限设置对联系人行应是灰的")
        self.assertFalse(by_text["修改组名"].isEnabled(),
                         "修改组名对联系人行应是灰的")

        # 每个动作都得挂在菜单上（parent 是菜单才不会被 GC 掉）
        for act in menu.actions():
            if act.menu() is None:
                self.assertIsInstance(act, QAction)
                self.assertIsNotNone(act.parent(), "没有 parent 的动作会被静默回收")

    def test_blank_context_menu_matches_original(self) -> None:
        """§2.32：**空白处**右键是独立菜单（原版截图 16 项，无分隔线）。"""
        tree = self.window.peer_tree
        menu = tree.build_context_menu(None)
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(texts, [
            "新建组…", "管理组…", "风格设置", "皮肤颜色设置", "界面设置",
            "图标显示设置…", "显示清爽资料…", "收拢全部组成员", "打开全部组成员",
            "查看所有备注用户信息资料",
            "发送消息/文件(自动检测对方在线时发送)", "对方在线发送信息查看管理",
            "增加其他网络好友…", "好友列表中暂时显示对方版本号", "刷新",
        ], f"空白菜单与原版截图不符：{texts}")
        # 风格设置子菜单列出内置皮肤；换肤信号带出 skin key
        style = next(a for a in menu.actions() if a.text() == "风格设置").menu()
        from linx.ui.theme import SKINS
        self.assertEqual(len(style.actions()), len(SKINS), "内置皮肤要全部列出")

    def test_four_kept_skins_registered(self) -> None:
        """2026-12-19：按用户要求皮肤菜单只保留 Apple 浅色 / Apple 深色 / 钢蓝 / 陶土。"""
        from linx.ui.theme import SKINS, get_palette, skin_labels

        self.assertEqual(
            list(SKINS), ["apple_light", "apple_dark", "steel", "clay"],
            "皮肤菜单应只剩红框内四套",
        )
        for key, label in (
            ("apple_light", "Apple 浅色"),
            ("apple_dark", "Apple 深色"),
            ("steel", "钢蓝"),
            ("clay", "陶土"),
        ):
            self.assertIn(key, SKINS, f"缺少皮肤 {key}")
            palette = get_palette(key)
            self.assertEqual(palette.label, label)
            # 配色齐全（回退属性永远拿得到色值）
            for field in ("primary", "window_bg", "panel_bg", "border", "text"):
                self.assertTrue(getattr(palette, field), f"{key}.{field} 不能为空")
        labels = dict(skin_labels())
        self.assertIn("Apple 浅色", labels.values())
        # 深色标记正确（QSS/聊天窗回退逻辑依赖它）
        self.assertTrue(SKINS["apple_dark"].dark)
        self.assertFalse(SKINS["apple_light"].dark)
        self.assertFalse(SKINS["steel"].dark)
        self.assertFalse(SKINS["clay"].dark)
        # 已删皮肤必须回退到默认，不能残留脏 key
        for removed in ("fluent", "material3", "catppuccin", "nord", "purple"):
            self.assertEqual(get_palette(removed).key, "apple_light")

    def test_skin_contrast_is_readable(self) -> None:
        """§2.34：换肤后文字/图标必须看得清（用户点名"不要出现看不清字"）。

        两条硬规则，对所有内置皮肤逐一验证：
        1. 标题栏/主按钮上的文字色按底色亮度自动取黑或白（亮底不能配亮字）；
        2. 深色皮肤的消息方向色必须换成亮系（原来的深蓝/深绿在深底上看不见）。
        """
        from linx.model.message import Direction, Message
        from linx.ui import theme
        from linx.ui.message_view import head_color

        def lum(hex_color: str) -> float:
            r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
            return 0.299 * r + 0.587 * g + 0.114 * b

        for key, palette in theme.SKINS.items():
            for bg_name, fg in (
                ("title_a", palette.on_title_c),
                ("primary", palette.on_primary_c),
                ("chat_tool_c", palette.on_chat_tool_c),
            ):
                bg = getattr(palette, bg_name)
                self.assertGreater(
                    abs(lum(bg) - lum(fg)), 60,
                    f"{key}: {bg_name}={bg} 与文字色 {fg} 亮度差太小，换肤后看不清",
                )
            msg_in = Message(peer_ip="1.1.1.1", text="x", direction=Direction.IN)
            color = head_color(msg_in, palette)
            self.assertGreater(
                abs(lum(color) - lum(palette.chat_view_c)), 40,
                f"{key}: 对方消息头色 {color} 在消息区底色上对比不足",
            )

    def test_screenshot_goes_into_input_then_sends(self) -> None:
        """§2.36 用户要求：截图完成后图片进**聊天输入区**，点发送才发出去。

        以前是截完立刻调 send_image 直接发给对方，用户没机会确认/配文。
        这条钉住"进输入区、不自动发"的行为。
        """
        import os as _os

        from PySide6.QtGui import QColor, QImage

        from linx.ui.screenshot import save_image_to_temp

        img = QImage(60, 40, QImage.Format_RGB32)
        img.fill(QColor("#ff6600"))
        path = save_image_to_temp(img, folder=self.window._image_dir())  # noqa: SLF001
        win = self.window.open_chat("192.168.1.88", focus=False)
        self.assertEqual(win.pending_image_count(), 0)
        win.add_pending_image(path)
        self.assertEqual(win.pending_image_count(), 1)
        # 图片必须真的插进了输入框文档（用户能看见）
        self.assertIn("img", win.input.toHtml().lower())

        sent = []
        win.app.send_image = lambda ip, p: sent.append((ip, p))  # type: ignore[method-assign]
        win._on_send()  # noqa: SLF001
        self.assertEqual(len(sent), 1, "点发送后应发出一张内嵌图")
        self.assertEqual(sent[0][0], "192.168.1.88")
        self.assertEqual(win.pending_image_count(), 0, "发完要清空待发队列")
        win.close()

    def test_screenshot_only_send_does_not_emit_empty_text(self) -> None:
        """1.3.8 回归：只发截图（不配文）不能顺带发一条空文本消息。

        图片分支会先 ``self.input.clear()``，此时 ``toPlainText()`` 已空；
        旧实现无脑 ``sendText.emit(ip, text)``，对端会收到一条空消息。
        """
        from PySide6.QtGui import QColor, QImage

        from linx.ui.screenshot import save_image_to_temp

        img = QImage(40, 30, QImage.Format_RGB32)
        img.fill(QColor("#2255bb"))
        path = save_image_to_temp(img, folder=self.window._image_dir())  # noqa: SLF001
        win = self.window.open_chat("192.168.1.89", focus=False)
        win.add_pending_image(path)

        sent_text, sent_image = [], []
        win.sendText.connect(lambda ip, text: sent_text.append((ip, text)))
        win.app.send_image = lambda ip, p: sent_image.append((ip, p))  # type: ignore[method-assign]
        win._on_send()  # noqa: SLF001

        self.assertEqual(len(sent_image), 1, "截图必须发出去")
        self.assertEqual(sent_text, [], "只发截图时不应产生空文本消息")
        win.close()

    def test_screenshot_persist_path_works(self) -> None:
        """§2.35 回归：截图落盘路径必须真能跑通。

        实测日志：`NameError: name 'os' is not defined`（`_image_dir` 用了
        `os.path.join` 却没 import os）—— 用户点截图发送 100% 失败，界面上
        只表现为"没反应"，异常只在日志里留一行。这条直接走一遍
        「取目录 → 存图」，任何导入/权限问题都会当场失败。
        """
        import os as _os

        from PySide6.QtGui import QColor, QImage

        from linx.ui.screenshot import save_image_to_temp

        folder = self.window._image_dir()  # noqa: SLF001
        self.assertTrue(_os.path.isdir(folder), f"截图目录不可用：{folder}")
        img = QImage(40, 30, QImage.Format_RGB32)
        img.fill(QColor("#123456"))
        path = save_image_to_temp(img, folder=folder)
        self.assertTrue(path and _os.path.isfile(path), f"截图落盘失败：{path}")

    def test_log_viewer_exists_and_menu_entry(self) -> None:
        """§2.35 用户实测"日志区在哪"：必须有一个真正能看的日志窗口。

        以前日志只在状态栏闪 6 秒，无边框窗口上还常常看不见 —— 让用户
        "把日志发我"完全无从下手。
        """
        from linx.ui.log_viewer import LogViewer, log_file_path

        # 菜单里有入口
        titles = [a.text() for a in self.window.menu_btn.menu().actions()]
        self.assertIn("查看运行日志", titles)
        # 窗口能打开、能读到路径、内容控件是只读的
        viewer = LogViewer(self.window)
        try:
            self.assertIn("linx.log", viewer.path_label.text())
            self.assertTrue(viewer.view.isReadOnly())
        finally:
            viewer.close()
        self.assertTrue(log_file_path().endswith("linx.log"))

    def test_monitor_limit_spin_is_reachable(self) -> None:
        """§2.35/§2.50 用户实测"限速框没法录入/看不见数字"。

        三件事一起钉住：
          * 框必须**完整落在窗口内**（否则点击落在窗口外）；
          * 提示文字**不许被裁**（`发送文件网速限制(0-10000,0不限制,值越…`）；
          * 编辑区不许被样式表压窄（数字要看得见）。
        """
        from PySide6.QtCore import Qt as _Qt
        from PySide6.QtWidgets import QLabel

        from linx.ui.transfer_monitor import LIMIT_LABEL

        self.window._open_transfer_monitor()  # noqa: SLF001
        dlg = self.window._transfer_monitor  # noqa: SLF001
        try:
            spin = dlg.limit_spin
            geom = spin.geometry()
            self.assertLessEqual(
                geom.right(), dlg.width(),
                "限速框右边超出窗口 —— 底排又被挤爆了",
            )
            self.assertLessEqual(
                geom.bottom(), dlg.height(),
                "限速框底边超出窗口 —— 点击会落在窗口外（就是用户遇到的 bug）",
            )
            self.assertTrue(spin.isEnabled())
            self.assertNotEqual(spin.focusPolicy(), _Qt.NoFocus)
            # 提示文字必须完整（§2.50：两个 showEvent 互相覆盖导致从没放大过）
            label = next(
                w for w in dlg.findChildren(QLabel) if w.text() == LIMIT_LABEL
            )
            self.assertGreaterEqual(
                label.width(), label.sizeHint().width(),
                "限速提示文字被裁了 —— 窗口没按布局最小宽放大（§2.50）",
            )
            self.assertGreaterEqual(
                spin.lineEdit().width(), 60,
                "限速框编辑区被压窄 —— 数字看不见（§2.50）",
            )
        finally:
            dlg.close()

    def test_status_combo_popup_is_wide_enough(self) -> None:
        """§2.34 用户实测：状态下拉的选项全变成 "…"，一个都看不见。

        根因：status_combo 固定 26px 宽（只放"在线"两字，▾ 是独立标签），
        而 Qt 让 popup 跟控件同宽 → 列表里文字全被省略。修法是给 view
        单独一个最小宽度；这条钉住"列表别再缩回去"。
        """
        combo = self.window.status_combo
        self.assertLessEqual(combo.width(), 40, "combo 本身应该是窄的（原版排版）")
        self.assertGreaterEqual(
            combo.view().minimumWidth(), 100,
            "下拉列表的最小宽度必须单独撑开，否则选项文字全是省略号",
        )
        labels = [combo.itemText(i) for i in range(combo.count())]
        self.assertEqual(len(labels), 10, f"状态项数量不对：{labels}")
        self.assertTrue(all(labels), "状态项文字不能为空")

    def test_compact_profile_roundtrip(self) -> None:
        """§2.33 回归：「显示清爽资料」开了必须**能关回去**。
        用户实测：勾上之后资料区收起；菜单一重建勾选态又显示未勾选，
        再点一次想恢复，实际 toggled 又发 True —— 永远关不回去，
        主界面看起来就"变样了"。修法：PeerTree 记住真实值 + 切换后刷新树。
        """
        tree = self.window.peer_tree
        s = self.app.settings
        old = bool(s.compact_profile)
        try:
            # 开 → 菜单勾选态必须跟着是 True
            self.window._toggle_compact_profile(True)  # noqa: SLF001
            self.assertTrue(s.compact_profile)
            menu = tree.build_context_menu(None)
            compact = next(
                a for a in menu.actions() if a.text() == "界面设置"
            ).menu().actions()[0]
            self.assertTrue(compact.isChecked(), "菜单勾选态要回显真实值")

            # 关 → 配置回 False，资料区还原，菜单勾选态同步为 False
            self.window._toggle_compact_profile(False)  # noqa: SLF001
            self.assertFalse(s.compact_profile)
            menu2 = tree.build_context_menu(None)
            compact2 = next(
                a for a in menu2.actions() if a.text() == "界面设置"
            ).menu().actions()[0]
            self.assertFalse(compact2.isChecked())
            self.assertFalse(
                compact2.signalsBlocked(), "回读时不该处于信号阻断状态"
            )
        finally:
            if bool(s.compact_profile) != old:
                self.window._toggle_compact_profile(old)  # noqa: SLF001

    def test_blank_menu_refresh_rescans(self) -> None:
        """§2.32 用户视频回归：右键「刷新」必须**清空重扫**。

        原版点「刷新」列表会清空、联系人重新逐个出现（重新扫描网络）。
        以前走 ``app.refresh()``（不清空、静默重广播），对端回执后列表
        内容不变 —— 看起来就是"点了没反应"。
        """
        calls: list[bool] = []
        app = self.app
        orig = app.refresh
        app.refresh = lambda clear=False: calls.append(bool(clear))  # type: ignore[assignment]
        try:
            menu = self.window.peer_tree.build_context_menu(None)
            next(a for a in menu.actions() if a.text() == "刷新").trigger()
        finally:
            app.refresh = orig  # type: ignore[assignment]
        self.assertEqual(calls, [True], "「刷新」要走 clear=True 的清空重扫")

    def test_local_group_view_override(self) -> None:
        """「把好友移动到组 / 修改组名」只改本地视图，不动对端声明的组名。"""
        from linx.model.peer import Peer

        app = self.app
        self.assertEqual(app.settings.local_groups, {})

        app.set_peer_group("10.0.0.9", "同事")
        self.assertEqual(app.settings.local_groups, {"10.0.0.9": "同事"})
        # "我的好友" = 移出本地分组
        app.set_peer_group("10.0.0.9", "我的好友")
        self.assertEqual(app.settings.local_groups, {})

        app.set_peer_group("10.0.0.9", "同事")
        app.rename_local_group("同事", "同事组")
        self.assertEqual(app.settings.local_groups, {"10.0.0.9": "同事组"})

        # 对端自己声明的组名一点没动
        peer = Peer(ip="10.0.0.9", name="丁", group="技术部")
        self.assertEqual(peer.group, "技术部")

    def test_signature_edit_saves_and_broadcasts(self) -> None:
        """签名栏回车即保存（原版行为），空串表示清空。"""
        win = self.window
        win.signature_edit.setText("  我在会议室  ")
        win._save_signature()  # noqa: SLF001
        self.assertEqual(self.app.settings.signature, "我在会议室")

        win.signature_edit.setText("")
        win._save_signature()  # noqa: SLF001
        self.assertEqual(self.app.settings.signature, "")

        # 刷新列表不该把用户正在输入的内容冲掉。
        # （判据是"输入框内容还等于程序上次写进去的值"，不是 hasFocus() ——
        #  窗口不在前台时 hasFocus() 永远为 False，靠它判断在离屏环境里根本测不了。）
        self.app.settings.signature = "外部改的"
        win.signature_edit.setText("正在敲的")
        win._update_me_header()  # noqa: SLF001
        self.assertEqual(win.signature_edit.text(), "正在敲的")

        # 反过来：用户没动过输入框时，外部改了签名要同步过来
        win.signature_edit.setText("")
        win._save_signature()  # noqa: SLF001
        self.app.settings.signature = "外部改的"
        win._update_me_header()  # noqa: SLF001
        self.assertEqual(win.signature_edit.text(), "外部改的")

    def test_theme_change_repaints_hand_drawn_icons(self) -> None:
        """换肤必须重画自绘图标 —— 颜色是烧进位图的，不重画就留在旧皮肤色上。"""
        win = self.window

        before = [btn.icon().cacheKey() for btn, _n, _m in win._main_icons]  # noqa: SLF001
        self.app.settings.skin = "apple_dark" if self.app.settings.skin != "apple_dark" else "apple_light"
        win.apply_theme()
        after = [btn.icon().cacheKey() for btn, _n, _m in win._main_icons]  # noqa: SLF001

        self.assertNotEqual(before, after, "换肤后图标没有重画")
        self.assertFalse(
            any(btn.icon().isNull() for btn, _n, _m in win._main_icons),  # noqa: SLF001
            "换肤后出现了空图标",
        )

    def test_notice_bar_can_be_dismissed(self) -> None:
        win = self.window
        win.notice_bar.show()
        win._notice_close.click()  # noqa: SLF001
        self.assertFalse(win.notice_bar.isVisible())

    def test_offline_peers_are_hidden_from_list(self) -> None:
        """与飞秋一致：**离线好友不出现在列表里**。

        历史联系人仍然留在库里（聊天记录、备注都保留），只是不再展示 ——
        这就是原版"对方一下线就从列表消失"的行为。
        """
        from linx.model.peer import Peer

        offline = Peer(ip="10.99.99.99", name="离线的人", host="host-offline")
        self.app.engine._known_contacts[offline.ip] = offline  # noqa: SLF001
        self.window.refresh_peers()

        self.assertNotIn(
            offline.ip,
            self.window.peer_tree._rows,  # noqa: SLF001
            "离线好友不应出现在好友列表里",
        )

    def test_typing_hint_clears_on_incoming_message(self) -> None:
        """收到消息后「对方正在输入」必须熄灭。

        飞秋发完消息会补发一条 ``0x79`` 却**不发** ``0x7A``；只靠 ``0x7A``
        熄灭的话提示会一直挂着（用户实测：只有重启程序才消失）。
        """
        from linx.model.message import Direction, Message

        ip = "192.168.1.60"
        win = self.window.open_chat(ip, focus=False)
        self.window._on_typing(ip, True)  # noqa: SLF001
        self.assertTrue(win._peer_typing)  # noqa: SLF001

        self.window._on_message(  # noqa: SLF001
            Message(peer_ip=ip, text="在的", direction=Direction.IN)
        )
        self.assertFalse(win._peer_typing, "收到消息后「正在输入」应立刻熄灭")  # noqa: SLF001

    def test_typing_hint_has_timeout(self) -> None:
        """即使对方从不发 ``0x7A``，提示也要在超时后自动熄灭。"""
        ip = "192.168.1.61"
        win = self.window.open_chat(ip, focus=False)
        self.window._on_typing(ip, True)  # noqa: SLF001
        self.assertTrue(win._peer_typing)  # noqa: SLF001

        timer = self.window._typing_timers[ip]  # noqa: SLF001
        self.assertTrue(timer.isActive(), "收到 0x79 后应起一个熄灭定时器")
        self.assertEqual(timer.interval(), self.window.TYPING_TIMEOUT_MS)

        timer.timeout.emit()  # 手动触发，不真的等 5 秒
        self.assertFalse(win._peer_typing, "超时后应自动熄灭")  # noqa: SLF001

    def test_chat_window_has_close_button(self) -> None:
        """聊天窗右下角要有「关闭」「发送」两颗按钮（原版就是这个配置）。"""
        win = self.window.open_chat("192.168.1.62", focus=False)
        self.assertTrue(hasattr(win, "close_btn"))
        self.assertTrue(
            win.close_btn.text().startswith("关闭"),
            f"关闭按钮文案不对：{win.close_btn.text()}",
        )
        self.assertTrue(
            win.send_btn.text().startswith("发送"),
            f"发送按钮文案不对：{win.send_btn.text()}",
        )
        win.close_btn.click()
        self.assertFalse(win.isVisible())

    def test_chat_window_has_two_file_panes(self) -> None:
        """右侧文件区照原版分成「要接收的文件」「发送文件监视」两块，可折叠。"""
        from linx.model.message import Direction

        win = self.window.open_chat("192.168.1.64", focus=False)
        self.assertEqual(win.recv_panel.direction, Direction.IN)
        self.assertEqual(win.send_panel.direction, Direction.OUT)
        self.assertEqual(win.recv_panel.peer_ip, "192.168.1.64", "只显示本会话的文件")

        win.side_panel.setVisible(True)
        win.toggle_side_panel()
        self.assertFalse(win.side_panel.isVisible())
        win.toggle_side_panel()
        self.assertTrue(win.side_panel.isVisible())
        win.close()

    def test_offline_send_shows_failure_in_message_stream(self) -> None:
        """对端离线时发消息：消息区直接显示"发送失败"，不排队等补发。"""
        from linx.model.message import MessageState

        win = self.window.open_chat("192.168.1.63", focus=False)
        msg = self.app.send_text("192.168.1.63", "在吗")
        self.assertEqual(msg.state, MessageState.FAILED)
        win.append_message(msg)

        text = win.message_view.plain_text()
        self.assertIn("发送失败", text)
        self.assertIn("在吗", text)

    def test_failure_line_is_not_duplicated(self) -> None:
        """回执/失败可能被重复投递，状态行不能越补越多。"""
        from linx.model.message import Direction, Message, MessageState

        win = self.window.open_chat("192.168.1.65", focus=False)
        msg = Message(
            peer_ip="192.168.1.65",
            text="喂",
            direction=Direction.OUT,
            state=MessageState.FAILED,
            error="对方已离线",
        )
        win.append_message(msg)
        win.update_message(msg)
        win.update_message(msg)

        self.assertEqual(win.message_view.plain_text().count("发送失败"), 1)

    def test_chat_window_lifecycle(self) -> None:
        win = self.window.open_chat("192.168.1.50", focus=False)
        self.assertIsNotNone(win)
        self.assertIn("192.168.1.50", win.windowTitle())

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment

        win.append_message(Message(peer_ip="192.168.1.50", text="你好",
                                   direction=Direction.IN, peer_name="李四"))
        win.append_system("李四 已上线")
        win.append_message(Message(
            peer_ip="192.168.1.50", text="文件给你", direction=Direction.OUT,
            kind=MessageKind.FILE, state=MessageState.SENT,
            attachments=[Attachment(file_id=1, name="报表.xlsx", size=1024)],
        ))
        win.append_message(Message(
            peer_ip="192.168.1.50", direction=Direction.IN, kind=MessageKind.KNOCK,
        ))
        win.set_peer_typing(True)
        win.set_peer_typing(False)

        # 同一个 uid 重复投递不应重复渲染（回执会触发 update_message）
        msg = Message(peer_ip="192.168.1.50", text="重复投递",
                      direction=Direction.OUT)
        before = win.message_view.uid_count()
        win.append_message(msg)
        win.append_message(msg)
        self.assertEqual(win.message_view.uid_count(), before + 1)
        self.assertEqual(win.message_view.plain_text().count("重复投递"), 1)

        win.close()

    def test_chat_window_opens_only_once(self) -> None:
        a = self.window.open_chat("192.168.1.51", focus=False)
        b = self.window.open_chat("192.168.1.51", focus=False)
        self.assertIs(a, b)

    def test_transfer_panel_refreshes(self) -> None:
        """主窗口不再有传输面板，但面板组件本身要照常工作（它现在是聊天窗的
        左右两块队列）。这里直接造一个完整形态的面板来验证。"""
        from linx.model.message import Direction, TransferState, TransferTask
        from linx.protocol.attachment import Attachment
        from linx.ui.theme import get_palette
        from linx.ui.transfer_panel import TransferPanel

        panel = TransferPanel(self.app, palette=get_palette("steel"))
        panel.refresh()

        task = TransferTask(
            peer_ip="192.168.1.50",
            attachment=Attachment(file_id=1, name="大文件.iso", size=1024 * 1024),
            direction=Direction.IN,
            state=TransferState.ACTIVE,
            local_path=os.path.join(self.tmp.name, "大文件.iso"),
        )
        task.transferred = 512 * 1024
        task.started_at = 0.0
        self.app.engine._tasks[task.uid] = task  # noqa: SLF001
        panel.refresh()
        panel.update_task(task)
        self.assertGreater(panel.table.rowCount(), 0)
        self.assertIn("50%", panel.table.item(0, 4).text())
        panel.deleteLater()

    def test_send_panel_lists_only_the_queue_not_finished_transfers(self) -> None:
        """§2.64：点「发送」后文件从右下角**消失**，不许堆成一片"已完成"。

        原版那块「发送文件监视」只列**还没发出去的待发队列**；发出去了的
        传进进度去「文件传送监视」窗看。以前把传输任务也拼进这张表，
        发过的文件会一条条堆着不走。
        """
        from linx.model.message import Direction, TransferState, TransferTask
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.85", focus=False)
        panel = win.send_panel
        src = os.path.join(self.tmp.name, "要发的.txt")
        with open(src, "wb") as fh:
            fh.write(b"1")
        win.set_pending_files([src])
        self.assertEqual(panel.item_row_count, 1)

        # 造一个**已发出的**传输任务（发完之后引擎里就是这种记录）
        task = TransferTask(
            peer_ip="192.168.1.85",
            attachment=Attachment(file_id=3, name="要发的.txt", size=1),
            direction=Direction.OUT,
            state=TransferState.DONE,
            local_path=src,
        )
        self.app.engine._tasks[task.uid] = task  # noqa: SLF001
        try:
            # 点「发送」→ 队列清空（任务已经交给引擎）
            win.sendFiles.connect(lambda *a: None)
            win.input.clear()
            win.send_btn.click()
            self.assertEqual(win.pending_files(), [], "发完待发队列要清空")
            self.assertEqual(
                panel.item_row_count, 0,
                "发出去的文件不该继续堆在右下角面板里",
            )
            # 进度回调也不该把面板重建（否则一个大文件会重建成千上万次）
            panel.update_task(task)
            self.assertEqual(panel.item_row_count, 0)
        finally:
            self.app.engine._tasks.pop(task.uid, None)
        win.close()

    def test_title_bar_toggle_maximize_does_not_raise(self) -> None:
        """§2.66：双击标题栏最大化不许抛异常（1.5.6 冒烟日志实锤）。

        ``ChatTitleBar`` 是 ``QWidget``，里面写 ``self.palette`` 会解析成
        **``QWidget.palette()`` 这个内置方法**，不是皮肤对象 —— 取
        ``.on_title_c`` 直接 ``AttributeError``。而 PySide 的 slot 异常在
        windowed 版里**完全静默**，用户只看到"双击没反应"。
        """
        win = self.window.open_chat("192.168.1.87", focus=False)
        win.show()
        self.qapp.processEvents()
        bar = win.title_bar
        # 直接调 slot：真发鼠标事件在 offscreen 下不稳，异常路径是同一个
        bar._toggle_max()  # noqa: SLF001
        self.qapp.processEvents()
        self.assertTrue(win.isMaximized(), "第一次双击应最大化")
        bar._toggle_max()  # noqa: SLF001
        self.qapp.processEvents()
        self.assertFalse(win.isMaximized(), "第二次双击应还原")
        # 图标也得跟着换（顺带证明 palette 取到了真对象）
        icon = bar.max_btn.icon()
        self.assertFalse(icon.isNull())
        win.close()

    def test_title_bar_double_click_goes_through_mouse_event(self) -> None:
        """同一个坑的端到端版：真发一个双击事件，确认不会在 event 里炸。

        ``mouseDoubleClickEvent`` 是用户实际踩到的入口（日志 line 317）。
        """
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        win = self.window.open_chat("192.168.1.88", focus=False)
        win.show()
        self.qapp.processEvents()
        bar = win.title_bar
        pos = QPointF(bar.rect().center())
        ev = QMouseEvent(
            QEvent.MouseButtonDblClick, pos, bar.mapToGlobal(pos),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        )
        bar.mouseDoubleClickEvent(ev)  # 抛异常就失败
        self.qapp.processEvents()
        self.assertTrue(win.isMaximized(), "双击标题栏应最大化")
        win.close()

    def test_send_title_is_plain_text_and_scroll_arrows_have_images(self) -> None:
        """§2.66 两处"看着像坏了"的像素细节。

        ① 发送区标题行：原版**只有四颗按钮带框**，「发送文件」是无框纯文字、
           **不加粗**、与按钮同字号（把原版最大化截图放大 5 倍逐像素确认过）。
           1.5.5 给它 setBold(True) + 透明底内联样式 ⇒ 标题比右边按钮"大一圈"。
        ② 接收表那条 16px 青绿水平滚动条两端必须有 ◀▶：QSS 的
           ``::left-arrow`` / ``::right-arrow`` 只能靠 ``image:url()`` 出图形，
           而且 ``QScrollBar:horizontal`` 不写 ``margin`` 时两端按钮会被挤成 0 宽
           —— 两种情况都表现为"滚动条没有箭头"，只能靠断言锁住。
        """
        from linx.ui.transfer_panel import scroll_arrow_png

        before = self.window.app.settings.skin
        try:
            for skin in ("apple_light", "steel"):
                self.window.app.settings.skin = skin
                self.window.apply_theme()
                win = self.window.open_chat("192.168.1.86", focus=False)
                try:
                    title = win.send_panel.title_label
                    self.assertIsNotNone(title)
                    sheet = title.styleSheet()
                    self.assertNotIn("border:1px", sheet, "「发送文件」没有外框")
                    self.assertNotIn("background:#FFFFFF", sheet, "「发送文件」没有白底")
                    bar = win.recv_panel.table.horizontalScrollBar()
                    css = bar.styleSheet()
                    if win.palette.is_apple:
                        # Apple 格局：面板小标题是系统 UI 字体、半粗，滚动条是 8px 细胶囊
                        self.assertNotEqual(title.font().family(), "SimSun")
                        self.assertIn("border-radius:3px", css)
                        self.assertNotIn("margin:0px 13px 0px 13px", css)
                        continue
                    # ---- 原版格局（钢蓝）：逐像素照原版 ----
                    self.assertEqual(title.font().family(), "SimSun")
                    self.assertFalse(title.font().bold(), "「发送文件」在原版里不加粗")
                    self.assertIn(
                        "margin:0px 13px 0px 13px", css,
                        "滑槽两端不留 margin，add-line/sub-line 会被挤成 0 宽",
                    )
                    self.assertIn("left-arrow", css)
                    self.assertIn("right-arrow", css)
                    for left in (True, False):
                        path = scroll_arrow_png(left)
                        self.assertTrue(os.path.exists(path), f"箭头图没生成：{path!r}")
                finally:
                    win.close()
        finally:
            self.window.app.settings.skin = before
            self.window.apply_theme()

    def test_send_panel_clears_visible_rows_after_sending(self) -> None:
        """§2.68：点了「发送」后右下角**屏幕上也**不能留下那一条。

        `setRowCount()` 不会清掉已有单元格的 item：队列 1 → 0 条时占位行数没变
        （还是铺满可视区那么多行），旧 item 就留在屏幕上 —— 用户看到的是
        "发完还留一条记录，关掉聊天窗重开才消失"。只断言 `item_row_count`
        是**看不见这条 bug** 的，必须直接看单元格。
        """
        win = self.window.open_chat("192.168.1.90", focus=False)
        win.show()
        self.qapp.processEvents()
        panel = win.send_panel
        src = os.path.join(self.tmp.name, "留痕.txt")
        with open(src, "wb") as fh:
            fh.write(b"x")
        win.set_pending_files([src])
        self.qapp.processEvents()
        self.assertEqual(panel.item_row_count, 1)
        self.assertEqual(panel.table.item(0, 0).text(), "留痕.txt")

        win.sendFiles.connect(lambda *a: None)
        win.send_btn.click()
        self.qapp.processEvents()
        self.assertEqual(panel.item_row_count, 0, "数据行该清空")
        self.assertIsNone(
            panel.table.item(0, 0),
            "屏幕上还留着上一批的单元格 —— refresh() 没清旧 item",
        )
        win.close()

    def test_file_events_stay_out_of_the_message_area(self) -> None:
        """§2.68：收发文件**只在右栏列表**里体现，消息区一句都不说。

        用户点名"原版都没有这些"：收到文件不往聊天区写"XX 发了 a.txt 时间 …"，
        拖文件进来也不写"已加入发送队列"。消息区只放真正的聊天内容和故障提示。
        """
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.91", focus=False)
        win.show()
        self.qapp.processEvents()
        before = win.message_view.toPlainText()

        src = os.path.join(self.tmp.name, "静默.txt")
        with open(src, "wb") as fh:
            fh.write(b"x")
        win.set_pending_files([src])
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.91",
            attachments=[Attachment(file_id=9, name="来的.txt", size=1)],
            packet_no=88,
        ))
        self.qapp.processEvents()

        after = win.message_view.toPlainText()
        self.assertEqual(after, before, "收发文件不该在消息区插话")
        self.assertNotIn("已加入发送队列", after)
        self.assertNotIn("来的.txt", after)
        # 但右栏必须有：一块是待发队列，一块是邀约
        self.assertEqual(win.send_panel.item_row_count, 1)
        self.assertEqual(win.recv_panel.item_row_count, 1)
        win.close()

    def test_edge_resize_filter_is_reachable_on_child_widgets(self) -> None:
        """§2.68：拖边过滤器必须能被子控件的事件**真的**触发到。

        1.5.6 的 ChatWindow 里有**两个** ``eventFilter``（拖边一个、文件拖放一个），
        后定义的静默覆盖前一个 ⇒ 边缘怎么拖都没反应；而单测直接调
        ``_edges_at()`` 全都过 —— 判据错了一层。这里改成真走 ``eventFilter``：
        事件发给**子控件**（局部坐标是 (1,1)），过滤器必须用 globalPosition
        反算窗口坐标才能命中右边缘。
        """
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        win = self.window.open_chat("192.168.1.92", focus=False)
        win.show()
        self.qapp.processEvents()
        child = win.message_view.viewport()
        gpos = win.mapToGlobal(QPoint(win.width() - 2, win.height() // 2))
        move = QMouseEvent(
            QEvent.MouseMove, QPointF(1, 1), QPointF(gpos),
            Qt.NoButton, Qt.NoButton, Qt.NoModifier,
        )
        from PySide6.QtWidgets import QApplication

        self.assertFalse(win.eventFilter(child, move), "移动事件不该被吃掉")
        self.assertEqual(win._edge_cursor_state, Qt.Edge.RightEdge,
                         "右边缘没被认出来（过滤器不可达或坐标没换算）")
        # 1.10.2 起光标改成应用级覆盖：设在子控件上会残留（子控件普遍没开
        # mouseTracking，滑进去后没人再清双箭头）。所以这里验证的是覆盖光标，
        # 而不是子控件自己的 cursor。
        override = QApplication.overrideCursor()
        self.assertIsNotNone(override, "边缘光标应作为应用级覆盖光标生效")
        self.assertEqual(override.shape(), Qt.SizeHorCursor,
                         "覆盖光标应是水平拖拽箭头")
        win.close()

    def test_transfer_monitor_shows_the_peers_receiving_progress(self) -> None:
        """§2.64「监视」要能看**对方**收得怎么样：发送方向显示"对方接收中 N%"。"""
        from linx.model.message import Direction, TransferState, TransferTask
        from linx.protocol.attachment import Attachment
        from linx.ui.theme import get_palette
        from linx.ui.transfer_monitor import TransferMonitorDialog

        task = TransferTask(
            peer_ip="192.168.1.86",
            attachment=Attachment(file_id=4, name="报表.xlsx", size=1000),
            direction=Direction.OUT,
            state=TransferState.ACTIVE,
            local_path=os.path.join(self.tmp.name, "报表.xlsx"),
        )
        task.transferred = 400
        task.started_at = 1_700_000_000
        self.app.engine._tasks[task.uid] = task  # noqa: SLF001
        dialog = TransferMonitorDialog(
            self.app, palette=get_palette("steel"), parent=None
        )
        try:
            dialog.refresh()
            progress = dialog.table.item(0, 3).text()
            self.assertIn("对方接收中", progress)
            self.assertIn("40%", progress)
            # 传完了也别说成"已完成"了事 —— 要说"对方已接收"
            task.state = TransferState.DONE
            task.transferred = 1000
            dialog.update_task(task)
            self.assertEqual(dialog.table.item(0, 3).text(), "对方已接收")
        finally:
            self.app.engine._tasks.pop(task.uid, None)
            dialog.deleteLater()

    def test_transfer_monitor_has_limit_controls(self) -> None:
        """★ 「文件传送监视」窗（右栏「监视」按钮 / 菜单 ``文件传送监视(&F)``）。

        §2.29 按用户提供的原版截图逐项对齐：表格六列
        ``序号/文件/大小/进度状态/发送用户/发送时间``；底排
        ``发送文件网速限制(0-10000,0不限制,值越大速度越小)`` + 输入框 +
        「应用限速值」「删除」「重新发送选择的文件」「关闭」。
        这里钉住：窗能开、表是 6 列、限速按下去真的作用到引擎上、
        删除/重发按钮在。
        """
        from linx.net.transfer import LIMIT_RANGE
        from linx.ui.theme import get_palette
        from linx.ui.transfer_monitor import MONITOR_COLUMNS, TransferMonitorDialog

        dialog = TransferMonitorDialog(
            self.app, palette=get_palette("steel"), parent=None
        )
        try:
            self.assertEqual(dialog.table.columnCount(), 6)
            headers = [
                dialog.table.horizontalHeaderItem(c).text()
                for c in range(dialog.table.columnCount())
            ]
            self.assertEqual(headers, MONITOR_COLUMNS)
            self.assertEqual(
                headers, ["序号", "文件", "大小", "进度状态", "发送用户", "发送时间"]
            )

            self.assertEqual(dialog.limit_spin.minimum(), 0)
            self.assertEqual(dialog.limit_spin.maximum(), LIMIT_RANGE)
            self.assertIn("值越大速度越小", dialog.limit_spin.toolTip())
            # §2.31 用户反馈：输入框 64px 太小看不清值、上下箭头碍事 —— 箭头
            # 要藏掉、框要够宽。**但不许用 NoButtons 去藏**（§2.50）：样式表
            # 在场时 Qt 会把编辑区算成 1px，数字根本看不见。现在的做法是保留
            # 默认箭头、用本控件作用域的 QSS 把 ::up/::down 压成 0。
            from PySide6.QtWidgets import QAbstractSpinBox
            self.assertNotEqual(
                dialog.limit_spin.buttonSymbols(), QAbstractSpinBox.NoButtons,
                "不许用 NoButtons 藏箭头 —— 会把编辑区压成 1px（§2.50）",
            )
            self.assertIn(
                "::up-button", dialog.limit_spin.styleSheet(),
                "箭头要靠 QSS 的 width:0 藏掉",
            )
            self.assertGreaterEqual(
                dialog.limit_spin.width(), 100, "限速输入框要够宽看得清值",
            )
            # ★ 本源断言：数字真的画得出来（编辑区不能被样式表吃掉）
            self.assertGreaterEqual(
                dialog.limit_spin.lineEdit().width(), 60,
                "限速输入框的编辑区被压窄了 —— 数字会看不见",
            )
            self.assertTrue(
                dialog.windowFlags() & Qt.WindowMinMaxButtonsHint,
                "监视窗要能最大化",
            )

            for text in ("应用限速值", "删除", "重新发送选择的文件", "关闭"):
                self.assertTrue(
                    any(b.text() == text for b in dialog.findChildren(type(dialog.apply_btn))),
                    f"底排缺少「{text}」按钮",
                )

            dialog.limit_spin.setValue(5000)
            dialog.apply_btn.click()
            self.assertEqual(self.app.engine.file_server.rate_limit, 5000)
            self.assertEqual(self.app.settings.send_speed_limit, 5000)

            # 0 = 取消限速
            dialog.limit_spin.setValue(0)
            dialog.apply_btn.click()
            self.assertEqual(self.app.engine.file_server.rate_limit, 0)

            # 「删除」：造一个任务进来，选中后删除 → 行消失
            from linx.model.message import Direction, TransferState, TransferTask
            from linx.protocol.attachment import Attachment

            att = Attachment(file_id=1, name="监视表.txt", size=2048)
            task = TransferTask(
                peer_ip="192.168.1.60",
                attachment=att,
                direction=Direction.OUT,
                state=TransferState.DONE,
                started_at=time.time(),
            )
            self.app.engine._tasks[task.uid] = task  # noqa: SLF001
            dialog.refresh()
            self.assertEqual(dialog.table.rowCount(), 1)
            self.assertEqual(dialog.table.item(0, 1).text(), "监视表.txt")
            dialog.table.selectRow(0)
            dialog._delete_selected()  # noqa: SLF001
            self.assertEqual(dialog.table.rowCount(), 0)
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_chat_window_opens_blank_then_can_still_load_history(self) -> None:
        """★ 回归：**打开聊天窗是空白的**（1.9.6 §2.145，用户明确要求）。

        **用户原话**：`打开对话框或者群窗口，不要显示最后的消息，要显示空白`

        ⚠️ 这条推翻了早先的判据。2013 官网功能列表里写着"增加打开好友对话框
        显示最近消息记录功能"，1.9.5 及以前据此在 ``__init__`` 里铺出最近 200
        条；用户实测后要求留白 —— **行为以用户指令为准**，官网那句只说明
        原版曾经"能显示"，不代表每次打开都该刷一屏。

        留白 ≠ 丢历史：``load_history(limit=N)`` 照旧能回显（「查看完整聊天
        记录」走的就是另一条路），这里两条都钉住。
        """
        from linx.model.message import Direction, Message, MessageKind
        from linx.ui.chat_window import ChatWindow
        from linx.ui.theme import get_palette

        peer_ip = "192.168.77.88"
        for i in range(5):
            self.app.engine.history.add_message(
                Message(
                    peer_ip=peer_ip,
                    text=f"历史消息 {i}",
                    direction=Direction.IN,
                    kind=MessageKind.TEXT,
                )
            )

        win = ChatWindow(self.app, peer_ip, palette=get_palette("steel"))
        try:
            # ① 开窗留白：库里有 5 条，窗口里一条也不铺
            self.assertEqual(win.message_view.uid_count(), 0)

            # ② 但历史没丢：显式要多少条就给多少条
            win.load_history(limit=5)
            self.assertEqual(win.message_view.uid_count(), 5)

            # ③ 传 0 又清回空白（⚠️ 不能靠 `messages[-limit:]` 切片 —— `-0` 是 0，
            #    那样反而会把**全部**历史铺出来，和要求正好相反）
            win.load_history(limit=0)
            self.assertEqual(win.message_view.uid_count(), 0)

            # ④ 开窗后收到的新消息照常显示
            win.append_message(
                Message(
                    peer_ip=peer_ip,
                    text="刚来的",
                    direction=Direction.IN,
                    kind=MessageKind.TEXT,
                )
            )
            self.assertEqual(win.message_view.uid_count(), 1)
        finally:
            win.close()
            win.deleteLater()

    def test_chat_window_has_self_drawn_title_bar(self) -> None:
        """聊天窗必须是**无边框 + 自绘薄荷绿标题栏**（§2.16）。

        原生标题栏（浅灰渐变 + 系统按钮 + Qt 那个 "?" 上下文帮助按钮）是
        "聊天窗不像飞秋"的头号来源。这里钉三件事：窗口无边框、标题栏在、
        标题栏上的名字跟窗口标题一致（无边框之后原生标题栏不可见，
        名字只能靠自己画）。
        """
        from PySide6.QtCore import Qt

        win = self.window.open_chat("192.168.1.96", focus=False)
        win.show()
        self.qapp.processEvents()
        self.assertTrue(
            win.windowFlags() & Qt.FramelessWindowHint,
            "聊天窗应该是无边框的（原生标题栏跟原版完全不是一回事）",
        )
        self.assertTrue(hasattr(win, "title_bar"), "应有自绘标题栏")
        self.assertIn("192.168.1.96", win.title_bar.title_label.text())
        # 四颗标题按钮：收起侧栏 / 最小化 / 最大化 / 关闭
        for attr in ("fold_btn", "min_btn", "max_btn", "close_btn"):
            self.assertTrue(hasattr(win.title_bar, attr), f"缺 {attr}")
        # 顶部工具条在标题栏**下面**（不能是 addToolBar 那种插到最上面）
        self.assertGreater(win.toolbar.y(), win.title_bar.y())
        win.close()

    def test_subnet_page_full_roundtrip(self) -> None:
        """★★ 1.10.15：网段好友IP设置页——范围列表/分批参数/指定 IP 列表往返生效。

        用户 2026-12-15 反馈原页面「似乎没完全实现」：当时只有一个地址列表。
        现在照原版补齐：从/到 → 添加/移除/清空/导入/导出、分批开关+每批数量+间隔、
        指定 IP 列表开关（ip:port 也接受）。本用例在真实对话框上把整条链路点一遍。
        """
        import tempfile as _tf

        from linx.ui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.app, palette=self.window.theme.palette)
        try:
            dlg.nav.setCurrentRow(8)
            # 合法范围：起-止 → 一条范围条目
            dlg.subnet_from.setText("192.168.2.1")
            dlg.subnet_to.setText("192.168.2.3")
            dlg._add_subnet_range()  # noqa: SLF001
            self.assertEqual(dlg.extra_subnets.item(0).text(), "192.168.2.1-192.168.2.3")
            self.assertEqual(dlg.subnet_error.text(), "")
            # 同一范围重复添加不生成重复项
            dlg._add_subnet_range()  # noqa: SLF001
            self.assertEqual(dlg.extra_subnets.count(), 1)
            # 单个 IP 也能加
            dlg.subnet_from.setText("192.168.2.9")
            dlg.subnet_to.setText("192.168.2.9")
            dlg._add_subnet_range()  # noqa: SLF001
            self.assertEqual(dlg.extra_subnets.count(), 2)
            self.assertEqual(dlg.extra_subnets.item(1).text(), "192.168.2.9")

            # 非法：不合法地址 / 倒序 → 红字提示且不进列表
            dlg.subnet_from.setText("999.1.1.1")
            dlg.subnet_to.setText("999.1.1.9")
            dlg._add_subnet_range()  # noqa: SLF001
            self.assertTrue(dlg.subnet_error.text())
            self.assertEqual(dlg.extra_subnets.count(), 2)
            dlg.subnet_from.setText("192.168.2.9")
            dlg.subnet_to.setText("192.168.2.1")
            dlg._add_subnet_range()  # noqa: SLF001
            self.assertTrue(dlg.subnet_error.text())
            dlg.subnet_from.setText("192.168.2.1")
            dlg.subnet_to.setText("192.168.2.3")

            # 指定 IP 列表：可以带端口
            dlg.subnet_ip_list_enabled.setChecked(True)
            dlg.subnet_ip_list.addItem("10.0.0.9")
            dlg.subnet_ip_list.addItem("10.0.0.9:2427")

            # 导出 → 清空 → 导入 回到原样
            out_path = os.path.join(self.tmp.name, "subnets.txt")
            with patch("linx.ui.settings_dialog.QFileDialog.getSaveFileName",
                       return_value=(out_path, "Text (*.txt)")):
                dlg._export_subnets()  # noqa: SLF001
            self.assertTrue(os.path.exists(out_path))
            dlg._clear_subnets()  # noqa: SLF001
            self.assertEqual(dlg.extra_subnets.count(), 0)
            with patch("linx.ui.settings_dialog.QFileDialog.getOpenFileName",
                       return_value=(out_path, "Text (*.txt)")):
                dlg._import_subnets()  # noqa: SLF001
            self.assertEqual(dlg.extra_subnets.count(), 2)

            dlg.subnet_batch_enabled.setChecked(True)
            dlg.subnet_batch_size.setValue(64)
            dlg.subnet_batch_interval.setValue(1.5)
            dlg._apply()  # noqa: SLF001
        finally:
            dlg.close()

        s = self.app.settings
        self.assertEqual(
            s.extra_subnets, ["192.168.2.1-192.168.2.3", "192.168.2.9"]
        )
        self.assertTrue(s.subnet_batch_enabled)
        self.assertEqual(int(s.subnet_batch_size), 64)
        self.assertAlmostEqual(float(s.subnet_batch_interval), 1.5, places=3)
        self.assertTrue(s.subnet_ip_list_enabled)
        self.assertEqual(s.subnet_ip_list, ["10.0.0.9", "10.0.0.9:2427"])
        _ = _tf

    def test_peer_online_has_no_notification(self) -> None:
        """★ 1.10.16（用户 2026-12-15）：好友上线不再弹系统通知，聊天窗蓝字保留。

        取消的是托盘/系统气泡「好友上线 · xxx 上线了」；已打开的聊天窗里
        「xxx 已上线」蓝字系统提示**要保留**（用户复核后确认）。
        设置页同步去掉「不提示好友上线」这个已无意义的复选框（下线提示的保留）。
        """
        from types import SimpleNamespace
        from unittest.mock import patch

        from linx.ui.settings_dialog import SettingsDialog

        ip = "192.0.2.88"
        win = self.window.open_chat(ip, focus=False, show=False)  # noqa: SLF001
        before = win.message_view.plain_text()
        toast_calls = []
        with patch.object(self.window, "_toast", lambda *a, **k: toast_calls.append((a, k)) or False):
            self.window._on_peer_online(SimpleNamespace(ip=ip, display_name="张三"))  # noqa: SLF001
        self.assertEqual(toast_calls, [], "好友上线不该再弹系统通知")
        after = win.message_view.plain_text()
        self.assertNotEqual(after, before, "聊天窗应追加「已上线」蓝字系统提示")
        self.assertIn("张三 已上线", after)

        # 下线：气泡同样取消，聊天窗蓝字保留
        before_off = win.message_view.plain_text()
        with patch.object(self.window, "_toast", lambda *a, **k: toast_calls.append((a, k)) or False):
            self.window._on_peer_offline(SimpleNamespace(ip=ip, display_name="张三"))  # noqa: SLF001
        self.assertEqual(toast_calls, [], "好友下线也不该再弹系统通知")
        off_text = win.message_view.plain_text()
        self.assertNotEqual(off_text, before_off, "聊天窗应追加「已下线」蓝字")
        self.assertIn("张三 已下线", off_text)

        dlg = SettingsDialog(self.app, palette=self.window.theme.palette)
        try:
            self.assertFalse(hasattr(dlg, "notify_peer_online"), "上线死复选框应已移除")
            self.assertFalse(hasattr(dlg, "notify_peer_offline"), "下线死复选框也应移除")
        finally:
            dlg.close()

    def test_settings_dialog_uses_twelve_item_icon_nav(self) -> None:
        """设置窗是**左侧 12 项图标竖排导航 + 右侧页面**，不是标签页（§2.16）。

        12 项的名称与顺序照抄原版，别改 —— 用户是对着原版一页页比的。
        """
        from linx.ui.settings_dialog import NAV_PAGES, SettingsDialog

        dlg = SettingsDialog(self.app, palette=self.window.theme.palette)
        self.assertEqual(len(NAV_PAGES), 12)
        self.assertEqual(dlg.nav.count(), 12)
        self.assertEqual(dlg.stack.count(), 12)
        self.assertEqual(
            [title for _k, title, _i, _b in NAV_PAGES],
            [
                "个人资料设置", "系统设置", "发送接收设置", "群设置",
                "功能设置", "网络设置", "显示设置", "个性设置",
                "网段好友IP设置", "屏蔽垃圾信息设置", "自定义信息设置",
                "插件管理及设置",
            ],
        )
        # 点第 9 项 → 页面标题与堆栈同步
        dlg.nav.setCurrentRow(8)
        self.assertEqual(dlg.page_title.text(), "网段好友IP设置")
        self.assertEqual(dlg.stack.currentIndex(), 8)
        dlg.close()

    def test_settings_dialog_constructs_and_reads(self) -> None:
        from linx.ui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.app, palette=self.window.theme.palette)
        # 载入的当前值应与设置一致
        self.assertEqual(dlg.port.value(), self.app.settings.port)
        self.assertEqual(dlg.user_name.text(), self.app.settings.user_name)
        self.assertEqual(dlg.skin.currentData(), self.app.settings.skin)
        dlg.close()

    def test_system_page_matches_original(self) -> None:
        """§2.33：系统设置页照原版截图逐项复刻 + 往返生效。"""
        from linx.ui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.app, palette=self.window.theme.palette)
        try:
            # 勾选项文案照截图
            self.assertEqual(dlg.auto_start.text(), "开机自动运行此程序")
            self.assertEqual(dlg.tray_left_click_show.text(), "左键单击托盘图标打开主界面")
            self.assertEqual(
                dlg.start_minimized.text(), "开机自动运行时，程序自动最小化")
            self.assertEqual(
                dlg.run_minimized.text(), "双击运行程序时，程序自动最小化")
            self.assertEqual(
                dlg.close_to_tray.text(),
                "关闭主面板时，不退出程序,最小化到任务栏")
            self.assertEqual(
                dlg.minimize_on_idle.text(), "程序运行过程中，占用内存自动最小化")
            self.assertEqual(dlg.auto_check_update.text(), "自动检查最新版本")
            self.assertEqual(dlg.auto_hide_dock.text(), "主面板自动停靠隐藏")
            self.assertEqual(dlg.no_dock_bottom.text(), "主面板不自动停靠在下方")
            self.assertEqual(
                dlg.always_on_top.text(), "主面板始终保持在其它窗口前端")
            self.assertEqual(dlg.save_history.text(), "保存聊天记录")

            # 真实路径展示
            self.assertIn("linx.db", dlg.history_path.text())
            self.assertIn("settings.json", dlg.cfg_xml_path.text())
            # 配置保存位置默认 XML（照截图 ●XML配置文件）
            self.assertTrue(dlg.cfg_xml.isChecked())
            self.assertFalse(dlg.cfg_registry.isChecked())
            # 提取消息热键默认 Ctrl+Alt+X（原版同款）
            self.assertEqual(dlg.hotkey_show_window.text(), "Ctrl+Alt+X")

            # 往返：改值 → 保存 → 读回
            dlg.tray_left_click_show.setChecked(True)
            dlg.close_to_tray.setChecked(True)
            dlg.hotkey_boss_key.setText("Ctrl+Alt+B")
            dlg.hotkey_recent.setText("Ctrl+Alt+R")
            dlg.icon_online.setText("D:/icons/online.png")
            dlg._apply()  # noqa: SLF001
            s = self.app.settings
            self.assertTrue(s.tray_left_click_show)
            self.assertTrue(s.close_to_tray)
            self.assertEqual(s.hotkey_boss_key, "Ctrl+Alt+B")
            self.assertEqual(s.hotkey_recent, "Ctrl+Alt+R")
            self.assertEqual(s.icon_online, "D:/icons/online.png")
            # 保存聊天记录开关即时作用于落库门控
            dlg.save_history.setChecked(False)
            dlg._apply()  # noqa: SLF001
            self.assertFalse(self.app.history.record_enabled)
            dlg.save_history.setChecked(True)
            dlg._apply()  # noqa: SLF001
            self.assertTrue(self.app.history.record_enabled)
        finally:
            dlg.close()

    def test_history_viewer_constructs(self) -> None:
        from linx.ui.history_viewer import HistoryViewer

        viewer = HistoryViewer(self.app, None, palette=self.window.theme.palette)
        viewer.reload()
        viewer.close()

    def test_history_window_is_modeless_so_you_can_go_back(self) -> None:
        """§2.74：聊天记录窗**非模态**，开着也能点回聊天窗。

        以前是 ``exec()`` + parent=聊天窗 —— 模态把聊天窗顶死，而且 Windows 上
        被拥有的窗口永远压在属主上面，用户"无法回到聊天窗"。
        """
        from PySide6.QtWidgets import QApplication

        win = self.window.open_chat("192.168.1.71", focus=False)
        win._show_full_history()  # noqa: SLF001
        viewer = win._history_viewer  # noqa: SLF001
        self.assertIsNotNone(viewer, "应当建出记录窗")
        self.assertTrue(viewer.isVisible())
        self.assertFalse(viewer.isModal(), "必须是模态-free 的窗口")
        self.assertIsNone(QApplication.activeModalWidget(), "不许有模态窗口挡着")
        self.assertTrue(win.isEnabled(), "开着记录窗时聊天窗仍要能用")
        self.assertIsNone(viewer.parentWidget(), "独立顶层窗口，不做聊天窗的属主窗口")

        # 再点一次：只刷新并提到前面，不开第二个
        win._show_full_history()  # noqa: SLF001
        self.assertIs(win._history_viewer, viewer)  # noqa: SLF001
        viewer.close()

    def test_emoticon_picker_constructs(self) -> None:
        from linx.ui import emoticons as emo
        from linx.ui.widgets import EmoticonPicker

        picker = EmoticonPicker()
        got: list[str] = []
        picker.picked.connect(got.append)
        picker._choose("/:)")  # noqa: SLF001
        self.assertEqual(got, ["/:)"])
        # 面板往输入框插的必须是**报文码**：原版只认这个（§2.189），
        # 插 `#(微笑)` 发过去对方看到的就是一串纯文本。
        tokens = [item.token for item in emo.emoticon_menu() if not item.is_face]
        self.assertTrue(tokens)
        for token in tokens:
            self.assertTrue(token.startswith("/"), token)
            self.assertFalse(token.startswith("#("), token)
        picker.close()

    # ------------------------------------------------------------------
    # §四 第一批 #44 表情分组
    # ------------------------------------------------------------------

    def test_emoticon_picker_has_group_tabs(self) -> None:
        """面板顶部要有组标签 —— 官网"表情面板中表情管理中新增表情分组功能"。"""
        from linx.ui import emoticons as emo
        from linx.ui.widgets import EmoticonPicker

        emo.reset_store()
        store = emo.store()
        store.add_group("测试组A")
        try:
            picker = EmoticonPicker()
            names = [b.text() for b in picker._tab_buttons]  # noqa: SLF001
            self.assertEqual(names[0], emo.DEFAULT_GROUP)
            self.assertIn("测试组A", names)
            self.assertIn("新增分组", self._all_button_texts(picker))
            self.assertIn("表情管理…", self._all_button_texts(picker))
            picker.close()
        finally:
            store.remove_group(store.index_of("测试组A"))

    def test_emoticon_picker_switches_group(self) -> None:
        """切到空的自定义组时网格里不该还留着默认组的内置表情。"""
        from linx.ui import emoticons as emo
        from linx.ui.widgets import EmoticonPicker

        emo.reset_store()
        store = emo.store()
        store.add_group("空组")
        try:
            picker = EmoticonPicker()
            total_before = picker._grid.count()  # noqa: SLF001
            self.assertGreater(total_before, 3)
            picker.show_group(store.index_of("空组"))
            # 只剩那句"这个分组还没有表情"的提示
            self.assertEqual(picker._grid.count(), 1)  # noqa: SLF001
            picker.close()
        finally:
            store.remove_group(store.index_of("空组"))

    def test_emoticon_manager_roundtrip(self) -> None:
        """「表情管理」对话框：新增组 → 导入目录 → 导出 → 删组。"""
        from PySide6.QtWidgets import QDialog

        from linx.ui import emoticons as emo
        from linx.ui.emoticon_manager import EmoticonManagerDialog

        emo.reset_store()
        store = emo.store()
        folder = os.path.join(self.tmp.name, "lib")
        os.makedirs(folder, exist_ok=True)
        for name in ("1.gif", "2.png"):
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(b"GIF89a")

        dialog = EmoticonManagerDialog(store)
        self.assertEqual(dialog.group_list.count(), len(store.group_names()))
        self.assertEqual(dialog._store.add_group("导入用"), "")  # noqa: SLF001
        dialog.reload(store.index_of("导入用"))
        self.assertEqual(dialog.group_list.currentRow(), store.index_of("导入用"))

        ok, _ = store.import_folder(folder, store.index_of("导入用"))
        self.assertEqual(ok, 2)
        dialog.reload(store.index_of("导入用"))
        self.assertIn("2 个图片表情", dialog.title.text())

        out = os.path.join(self.tmp.name, "out")
        exported, _ = store.export_group(store.index_of("导入用"), out)
        self.assertEqual(exported, 2)
        self.assertEqual(len(os.listdir(out)), 2)

        # 默认组不可删
        dialog.group_list.setCurrentRow(0)
        self.assertEqual(store.remove_group(0), "默认表情组不能删除!")
        self.assertEqual(store.remove_group(store.index_of("导入用")), "")
        dialog.reload()
        dialog.close()
        self.assertTrue(isinstance(dialog, QDialog))

    @staticmethod
    def _all_button_texts(widget) -> list[str]:
        from PySide6.QtWidgets import QAbstractButton

        return [b.text() for b in widget.findChildren(QAbstractButton)]

    def test_all_skins_apply(self) -> None:
        from linx.ui.theme import SKINS

        for key in SKINS:
            self.app.settings.skin = key
            self.window.apply_theme()  # 不应抛异常
        self.app.settings.skin = "steel"
        self.window.apply_theme()

    def test_theme_change_propagates_to_chat_window(self) -> None:
        win = self.window.open_chat("192.168.1.52", focus=False)
        self.app.settings.skin = "clay"
        self.window.apply_theme()
        self.assertEqual(win.palette.key, "clay")
        win.close()

    # ---- 自绘图标 ----

    def test_every_icon_draws_something(self) -> None:
        """自绘图标里注册的每个画法都要真的画出东西。

        为什么要这条：图标是一批手写的几何画法，坐标写错**不会报错** ——
        只是画出一张全透明的空图，界面上一片空白，肉眼很难发现是哪一个。
        """
        from PySide6.QtGui import QColor

        from linx.ui import icons

        names = icons.available()
        self.assertTrue(names, "图标表是空的")
        for name in names:
            px = icons.pixmap(name, "#000000", 16, 1.0)
            self.assertFalse(px.isNull(), f"{name} 没画出 pixmap")
            image = px.toImage()
            painted = sum(
                1
                for y in range(image.height())
                for x in range(image.width())
                if QColor(image.pixel(x, y)).alpha() > 0
            )
            self.assertGreater(
                painted, 4, f"{name} 几乎空白（只有 {painted} 个不透明像素）"
            )

    def test_unknown_icon_name_is_blank_but_safe(self) -> None:
        from linx.ui import icons

        px = icons.pixmap("no-such-icon", "#000000")
        self.assertFalse(px.isNull())

    def test_bitmap_assets_removed_for_licensing(self) -> None:
        """§2.34 版权决定：原版位图资源**必须**已移除，UI 全走自绘矢量。

        ``linx/assets/orig`` 里那 36 张 png 是从原版飞秋 1:1 抠出来的采样图，
        属于版权敏感素材 —— 目录连同打包 datas 一起移除，所有 ``icons.bitmap()``
        调用点回退到自绘单色矢量（跟随皮肤配色）。这条钉住"不会悄悄回来"。
        """
        from linx.ui import icons

        self.assertIsNone(
            icons.asset_dir(), "assets/orig 目录应已移除（版权，§2.34）"
        )
        self.assertIsNone(icons.bitmap("bar1-1"))
        self.assertFalse(icons.has_bitmap("bar1-1"))
        self.assertIsNone(icons.bitmap_size("bar1-1"))
        self.assertEqual(icons.asset_names(), [])

    def test_chat_top_band_matches_original(self) -> None:
        """聊天窗顶带几何钉死在 1:1 原版实测值上（§2.19 ⑦）。

        §2.62 按用户给的完整原版截图（513×494）重定：标题栏 **39** +
        工具条 **43** = 82px 顶带，正好对上原版 y1..82 那块连续渐变。
        （上一轮的 40+40 与窗高 520 都基于一张**底部被裁过**的截图，已作废。）
        少任何一块，顶上那条渐变就会出现台阶 —— 这是"聊天窗不像原版"的头号
        观感来源，所以用测试钉住，别在后续改动里被悄悄改回去。
        """
        from linx.ui.chat_window import ChatTitleBar

        # §2.62：标题栏 39 + 工具条 43 = 82px 顶带（原版 y1..82）
        self.assertEqual(ChatTitleBar.HEIGHT, 39)
        win = self.window.open_chat("192.168.1.66", focus=False)
        self.assertEqual(win.toolbar.height(), 43)
        # §2.34：原版位图头像已移除，头像回退自绘 —— 只断言存在且不可见塌陷
        self.assertGreater(win.title_bar.avatar.height(), 20)

    def test_chat_toolbar_has_all_eight_icons(self) -> None:
        """快捷工具条 8 颗都要有图标（§2.34 起全部自绘矢量，不再用原版位图）。

        ⚠️ ``QToolBar.addWidget()``（右侧的 stretch 与气泡装饰）内部也会
        造出 QAction，``actions()`` 不止 8 条 —— 只数**带图标**的那些。
        """
        win = self.window.open_chat("192.168.1.66", focus=False)
        actions = [a for a in win.toolbar.actions() if not a.icon().isNull()]
        self.assertEqual(len(actions), 8)
        for index, action in enumerate(actions, start=1):
            self.assertFalse(action.icon().isNull(), f"第 {index} 颗没有图标")

    def test_chat_toolbar_third_icon_opens_shared_files(self) -> None:
        """第 3 颗必须是「共享文件」入口（§2.85）。

        用户实测投诉：「我没有地方访问对方设了密码的共享文件夹文件，原版是点
        截图红框的位置可以访问」—— 红框就是这颗文件夹图标。1.6.6 及以前这里
        挂的是「发送文件夹」，于是**看对方共享**在聊天窗里没有入口。
        """
        win = self.window.open_chat("192.168.1.66", focus=False)
        actions = [a for a in win.toolbar.actions() if not a.icon().isNull()]
        self.assertEqual(
            win._tool_actions[2][1], "share", "第 3 颗的语义必须是共享文件"  # noqa: SLF001
        )
        self.assertIn("共享", actions[2].toolTip())
        got: list[str] = []
        win.shareRequested.connect(got.append)
        actions[2].trigger()
        self.assertEqual(got, ["192.168.1.66"], "要把当前聊天的对端带出去")

    def test_chat_share_button_opens_the_share_window(self) -> None:
        """那颗按钮要真的把共享窗开到**这个对端**身上（不是只发个信号）。

        ★ 1.9.0 起「给了 ip 就开另一扇」：聊天窗那颗开的是**只列这个对端**的
        「文件共享」窗，登记在 ``_peer_share_windows[ip]``；主界面那颗才是
        聚合表 ``_share_window``。这条判据当时没跟着改。
        """
        win = self.window.open_chat("192.168.1.66", focus=False)
        win.shareRequested.emit("192.168.1.66")
        peer_windows = getattr(self.window, "_peer_share_windows", {})  # noqa: SLF001
        share_win = peer_windows.get("192.168.1.66")
        self.assertIsNotNone(share_win, "没打开这个对端的共享窗")
        self.assertTrue(share_win.isVisible())
        # 不能退化成聚合窗
        self.assertIsNone(getattr(self.window, "_share_window", None))  # noqa: SLF001

    # ---- 好友树的分组/联系人图标（§2.20 几何不变，素材已换自绘）----

    def test_tree_icons_follow_expand_state(self) -> None:
        """分组图标必须随展开/折叠**变化**（▼ / ▶），且树的 18px 网格不变。

        §2.34 起图标素材从原版位图换成自绘矢量，逐像素比对位图的断言随之
        退役；但"展开与折叠必须是两个不同朝向"这一行为仍然钉住。
        """
        tree = self.window.peer_tree.tree
        self.assertEqual(tree.iconSize().height(), 18)
        checked = 0
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.childCount() == 0:
                continue
            expanded_px = item.icon(0).pixmap(18, 18).toImage()
            item.setExpanded(not item.isExpanded())
            folded_px = item.icon(0).pixmap(18, 18).toImage()
            self.assertFalse(
                expanded_px == folded_px,
                f"「{item.text(0)}」展开/折叠的图标应该不同（朝向变化）",
            )
            checked += 1
            item.setExpanded(not item.isExpanded())
        self.assertGreater(checked, 0, "样例数据里应该至少有一个带子项的分组")

    # ---- 消息流 ----

    def test_load_more_keeps_existing_messages(self) -> None:
        """上翻加载更早的消息走的是"整段重载"，不能把已有内容弄丢。"""
        from linx.model.message import Direction, Message

        win = self.window.open_chat("192.168.1.66", focus=False)
        win.append_message(
            Message(peer_ip="192.168.1.66", text="新消息", direction=Direction.IN)
        )
        win.load_more()
        self.assertIn("新消息", win.message_view.plain_text())
        win.close()

    def test_cleared_view_stays_cleared_after_reopen(self) -> None:
        """§2.73：消空内容之后**关掉再打开还是空的**，新来的消息照常显示。

        实现是给对端记一个时间游标（``view_clear`` 表），``load_history`` 只读
        游标之后的消息 —— 所以它既"不会捞回来"，也**没有删记录**
        （「记录」窗口查的是不带 since 的那条路）。
        """
        from linx.model.message import Direction, Message

        ip = "192.168.1.69"
        history = self.app.engine.history
        history.clear_view_cursor(ip)  # 同一进程里重跑本用例也要干净
        history.add_message(
            Message(peer_ip=ip, text="清空前的内容", direction=Direction.IN)
        )

        win = self.window.open_chat(ip, focus=False)
        win.load_history()
        self.assertIn("清空前的内容", win.message_view.plain_text())

        win.clear_view()
        self.assertEqual(
            win.message_view.plain_text().strip(), "", "清空后必须一片空白，不许留提示行"
        )

        # 走真实的关闭出口，再打开
        win.close()
        self.window._on_chat_closed(ip)
        self.window.chat_windows.pop(ip, None)

        again = self.window.open_chat(ip, focus=False)
        self.assertEqual(
            again.message_view.plain_text().strip(),
            "",
            "重开不许把清空之前的内容捞回来",
        )

        # 记录本身还在（「记录」窗口走的是不带 since 的查询）
        self.assertEqual(len(history.recent_messages(ip)), 1)
        # 清空之后来的新消息照常显示
        history.add_message(
            Message(peer_ip=ip, text="清空后的新消息", direction=Direction.IN)
        )
        again.load_history()
        self.assertIn("清空后的新消息", again.message_view.plain_text())
        self.assertNotIn("清空前的内容", again.message_view.plain_text())
        again.close()
        history.clear_view_cursor(ip)

    def test_message_stream_has_no_avatar_or_bubble_widgets(self) -> None:
        """消息区必须是"一个文本控件"，而不是一堆气泡部件。

        这是本轮改版的核心：原版聊天窗是连续文本流。如果哪天有人又往消息区
        塞回左右分栏的部件，这条会先炸。
        """
        from PySide6.QtWidgets import QTextEdit

        win = self.window.open_chat("192.168.1.67", focus=False)
        self.assertIsInstance(win.message_view, QTextEdit)
        self.assertEqual(win.message_view.findChildren(QTextEdit), [])

    def test_knock_button_is_easy_to_find(self) -> None:
        """窗口抖动入口必须在聊天窗里，而且**显眼**。

        用户明确反馈过"抖动按钮找不到在哪"。根因是它原先混在顶部那排无文字
        图标里 —— 一颗闪电和"截图""清屏"长得几乎一样，而那一排本来就对应
        原版的"快捷启动"装饰位。现在它挪到**输入框上方那一行**（原版的位置）
        并且用**强调色**画，所以这条测试同时钉住"位置"和"颜色"两件事。
        """
        from linx.ui import icons

        win = self.window.open_chat("192.168.1.68", focus=False)
        sent: list[str] = []
        win.knock.connect(sent.append)

        # 1) 顶部工具条上不再有第二处入口（避免"两处都能抖"）
        self.assertNotIn(
            "发送窗口抖动",
            [a.toolTip() for a in win.toolbar.actions()],
            "抖动不该继续留在顶部那排图标里",
        )

        # 2) 在输入区工具栏上，按钮走的就是同一个 QAction
        self.assertTrue(hasattr(win, "knock_action"), "聊天窗应有 knock_action")
        self.assertIn("抖动", win.knock_action.toolTip())
        self.assertIs(win.knock_btn.defaultAction(), win.knock_action)

        # 3) 图标用强调色画，不是和别的图标一样的正文色
        #
        #    这里**不能**比 ``cacheKey()`` —— QPixmap 的 cacheKey 是按对象
        #    发放的，两个各自画出来的同色图标拿不到同一个 key（先踩过）。
        #    所以直接比像素。
        def signature(pixmap) -> list[int]:
            image = pixmap.toImage()
            return [
                image.pixel(x, y)
                for y in range(image.height())
                for x in range(image.width())
            ]

        actual = win.knock_btn.icon().pixmap(16, 16)
        # ★ 1.9.35（§2.178）起，抖动图标优先用**用户给的那张全彩图**
        #   （``icons.user_bitmap("knock")`` 原色加载，不过 ``icon()`` 的
        #   单色重映射）；只有资源缺失时才退回自绘的强调色闪电。
        #   本节判据因此要跟着定案走 —— 原来那句"必须是强调色"从 1.9.35 起
        #   就不成立了（本轮跑 test_ui_smoke 才发现它一直红着）。
        user_pixmap = icons.user_bitmap("knock")
        if user_pixmap is not None and not user_pixmap.isNull():
            from PySide6.QtGui import QIcon

            expected = QIcon(user_pixmap).pixmap(16, 16)
            self.assertEqual(
                signature(actual), signature(expected),
                "抖动图标要用用户给的那张表情图（全彩、原色）",
            )
            colors = {c for c in signature(actual) if c != 0}
            self.assertGreater(
                len(colors), 8,
                "全彩图被染成单色了 —— 说明它走了 icon() 的单色重映射",
            )
        else:
            accent = icons.icon(
                "knock", win.palette.accent, hover_color=win.palette.primary_dark
            ).pixmap(16, 16)
            plain = icons.icon(
                "knock", win.palette.text, hover_color=win.palette.primary
            ).pixmap(16, 16)
            self.assertNotEqual(
                signature(accent), signature(plain),
                "强调色和正文色画出来必须不一样，否则下面那条断言没有意义",
            )
            self.assertEqual(
                signature(actual), signature(accent),
                "没有用户位图时要退回强调色自绘，才好在那一行里被一眼看到",
            )

        win.knock_action.trigger()
        self.assertEqual(sent, ["192.168.1.68"])
        win.close()

    def test_dropping_files_anywhere_in_chat_window_queues_them(self) -> None:
        """把文件拖进聊天窗 → 进右下**发送队列**，不立刻发出（原版行为）。

        消息区与输入框都是 ``QTextEdit`` 系，天生接拖放，而且会把文件 URL
        **当纯文本插进去**。所以这里逐个位置验证：文件进了队列，
        不是往输入框里塞了一行 ``file:///...``，也不是马上就发出去了。
        """
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent

        win = self.window.open_chat("192.168.1.69", focus=False)
        win.show()
        sent: list[tuple[str, list[str]]] = []
        win.sendFiles.connect(lambda ip, paths, _t: sent.append((ip, list(paths))))

        src = os.path.join(self.tmp.name, "拖进来的报表.xlsx")
        with open(src, "wb") as fh:
            fh.write(b"x" * 32)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(src)])

        targets = {
            "窗口自身": win,
            "消息区": win.message_view.viewport(),
            "输入框": win.input.viewport(),
        }
        for label, widget in targets.items():
            win.send_panel.clear_pending()
            enter = QDragEnterEvent(
                QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            self.qapp.sendEvent(widget, enter)
            self.assertTrue(enter.isAccepted(), f"拖到{label}上没有接受拖入")

            drop = QDropEvent(
                QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            drop.setDropAction(Qt.CopyAction)
            self.qapp.sendEvent(widget, drop)

            self.assertEqual(
                [os.path.normpath(p) for p in win.pending_files()],
                [os.path.normpath(src)],
                f"拖到{label}上没有进待发送队列",
            )

        self.assertEqual(sent, [], "入队的文件不该被立刻发出去")
        self.assertNotIn("file://", win.input.toPlainText())
        win.close()

    def test_send_button_flushes_queue_together_with_text(self) -> None:
        """「发送(S)」把队列里的文件和输入框里的文本**一起**发出去。"""
        win = self.window.open_chat("192.168.1.71", focus=False)
        sent: list[tuple[str, list[str], str]] = []
        win.sendFiles.connect(
            lambda ip, paths, text: sent.append((ip, list(paths), text))
        )

        src = os.path.join(self.tmp.name, "季度报表.xlsx")
        with open(src, "wb") as fh:
            fh.write(b"y" * 16)
        win.set_pending_files([src])
        win.input.setPlainText("文件给你")
        win.send_btn.click()

        self.assertEqual(len(sent), 1)
        ip, paths, text = sent[0]
        self.assertEqual(ip, "192.168.1.71")
        self.assertEqual([os.path.normpath(p) for p in paths], [os.path.normpath(src)])
        self.assertEqual(text, "文件给你")
        self.assertEqual(win.pending_files(), [], "发完队列要清空")
        win.close()

    def test_send_button_flushes_queue_even_without_text(self) -> None:
        """只拖了文件、一句话没写也要能发 —— 判空条件是"文本和队列都空"。"""
        win = self.window.open_chat("192.168.1.72", focus=False)
        sent: list[tuple] = []
        win.sendFiles.connect(lambda *a: sent.append(a))

        src = os.path.join(self.tmp.name, "只有文件.bin")
        with open(src, "wb") as fh:
            fh.write(b"z")
        win.set_pending_files([src])
        win.input.clear()
        win.send_btn.click()

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][2], "")
        win.close()

    def test_send_button_with_nothing_does_nothing(self) -> None:
        """文本与队列都空时点「发送」不该产生任何消息。"""
        win = self.window.open_chat("192.168.1.73", focus=False)
        got: list[tuple] = []
        win.sendText.connect(lambda *a: got.append(a))
        win.sendFiles.connect(lambda *a: got.append(a))
        win.input.clear()
        win.send_panel.clear_pending()
        win.send_btn.click()
        self.assertEqual(got, [])
        win.close()

    def test_send_queue_dedupes_and_clears(self) -> None:
        """同一个文件拖两次只占一行；「清空」把队列清干净。"""
        win = self.window.open_chat("192.168.1.79", focus=False)
        src = os.path.join(self.tmp.name, "去重.txt")
        with open(src, "wb") as fh:
            fh.write(b"1")

        win.send_panel.add_pending([src, src])
        self.assertEqual(len(win.pending_files()), 1, "同一个文件拖两次只该有一行")
        self.assertEqual(win.send_panel.item_row_count, 1)

        win.send_panel.clearPendingRequested.emit()
        self.assertEqual(win.pending_files(), [])
        self.assertEqual(win.send_panel.item_row_count, 0)
        win.close()

    def test_send_monitor_panel_matches_original(self) -> None:
        """右栏「发送文件」区照原版（§2.29 / §2.62 用户截图纠正）：

        「发送文件」是 label，「监视」是按钮（按下打开独立监视窗）；
        四颗小按钮「监视|目录|文件|取消」与标题**排在同一行**；
        四列网格表 名称/类型/大小/路径。
        """
        win = self.window.open_chat("192.168.1.81", focus=False)
        panel = win.send_panel

        # 1) 四列表头，顺序照原版
        headers = [
            panel.table.horizontalHeaderItem(c).text()
            for c in range(panel.table.columnCount())
        ]
        self.assertEqual(headers, ["名称", "类型", "大小", "路径"])
        self.assertTrue(panel.table.showGrid(), "原版这张表带网格线")

        # 2) 标题行：「发送文件」label + 「监视」按钮；第二行 目录/文件/取消
        self.assertIsNotNone(panel.title_label)
        self.assertEqual(panel.title_label.text(), "发送文件")

        from PySide6.QtWidgets import QToolButton

        link_btns = {
            b.text(): b
            for b in panel.findChildren(QToolButton)
            if b.text() in ("监视", "目录", "文件", "取消")
        }
        self.assertEqual(
            set(link_btns), {"监视", "目录", "文件", "取消"},
            "应有「监视/目录/文件/取消」四个小按钮",
        )

        # 3) 「监视」按钮 → monitorRequested 信号（弹窗在主窗口复用，这里只测信号）
        fired: list[str] = []
        # ⚠️ 先断开主窗的真槽（_open_transfer_monitor 会真开窗），只数信号。
        win.send_panel.monitorRequested.disconnect()
        win.send_panel.monitorRequested.connect(lambda: fired.append("monitor"))
        link_btns["监视"].click()
        self.assertEqual(fired, ["monitor"])

        # 4) 「文件 / 目录」发增列入队信号
        # ⚠️ 先断开真槽（_pick_files/_pick_folder 会弹**模态**文件对话框，
        # 离屏测试绝不能真弹模态框 —— Qt 坑 #4），只数信号。
        panel.addFilesRequested.disconnect(win._pick_files)
        panel.addFolderRequested.disconnect(win._pick_folder)
        panel.addFilesRequested.connect(lambda: fired.append("file"))
        panel.addFolderRequested.connect(lambda: fired.append("folder"))
        panel._title_link_activated("#file")  # noqa: SLF001
        panel._title_link_activated("#folder")  # noqa: SLF001
        self.assertEqual(fired, ["monitor", "file", "folder"])

        # 3) 「取消」链接：选中待发路径 → 移出队列
        src = os.path.join(self.tmp.name, "要取消.txt")
        with open(src, "wb") as fh:
            fh.write(b"x")
        panel.add_pending([src])
        self.assertEqual(panel.item_row_count, 1)
        name = panel.table.item(0, 0).text()
        self.assertEqual(name, "要取消.txt")
        self.assertEqual(panel.table.item(0, 1).text(), "文件")  # 类型列
        panel.table.selectRow(0)
        panel._title_link_activated("#cancel")  # noqa: SLF001
        self.assertEqual(panel.item_row_count, 0, "「取消」把选中的待发项移出队列")
        win.close()

    def test_dropping_a_missing_file_does_nothing(self) -> None:
        """拖进来的路径不存在（文件刚被删）时应该什么都不做，而不是入队一个幽灵文件。"""
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        win = self.window.open_chat("192.168.1.70", focus=False)
        mime = QMimeData()
        mime.setUrls(
            [QUrl.fromLocalFile(os.path.join(self.tmp.name, "并没有这个文件.txt"))]
        )
        drop = QDropEvent(QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        self.qapp.sendEvent(win, drop)

        self.assertEqual(win.pending_files(), [], "路径不存在时不该进队列")
        win.close()

    # ---- 接收队列（右上「要接收的文件」）----

    def test_receive_panel_has_the_six_original_buttons(self) -> None:
        """「要接收的文件」照原版截图给全 6 颗（§2.30 / §2.63）：两行 4+2。

        row1 = 全部接收 / 接收（与蓝色标题「要接收的文件」**同一行**）；
        row2 = 全部另存 / 全部拒收 / 另存 / 取消。
        第二行最后一颗原版原话是「**取消**」不是「拒收」，只有「全部拒收」
        才带"拒收"二字 —— 1.5.2 之前一直写错。
        """
        from PySide6.QtWidgets import QPushButton

        win = self.window.open_chat("192.168.1.74", focus=False)
        panel = win.recv_panel
        labels = [b.text() for b in panel.findChildren(QPushButton)]
        for want in (
            "全部接收", "接收", "全部另存", "全部拒收", "另存", "取消",
        ):
            self.assertIn(want, labels, f"接收面板缺少「{want}」按钮")
        self.assertNotIn("拒收", labels, "原版没有单独的「拒收」，那颗叫「取消」")

        # 顺序：全部类在前（原版第一行「全部接收 接收」、第二行「全部另存
        # 全部拒收 另存 取消」），按 _buttons 登记序即视觉序。
        got = [b.text() for b in panel._buttons]
        self.assertEqual(
            got, ["全部接收", "接收", "全部另存", "全部拒收", "另存", "取消"],
            f"按钮顺序与原版不符：{got}",
        )

        # 按钮行在表格上方：顶层布局里，含按钮的那一项必须排在表格**前面**
        # （几何断言在空邀约/未布局时不可靠 —— 结构断言才是本源）
        def _top_index_of(layout, widget) -> int:
            for i in range(layout.count()):
                item = layout.itemAt(i)
                w = item.widget()
                if w is widget:
                    return i
                sub = item.layout()
                if sub is not None:
                    stack = [sub]
                    while stack:
                        lay = stack.pop()
                        for j in range(lay.count()):
                            it2 = lay.itemAt(j)
                            if it2.widget() is widget:
                                return i
                            if it2.layout() is not None:
                                stack.append(it2.layout())
            return -1

        lay = panel.layout()
        btn_idx = _top_index_of(lay, panel._buttons[0])
        table_idx = _top_index_of(lay, panel.table)
        self.assertGreaterEqual(btn_idx, 0, "按钮行不在面板布局里")
        self.assertGreater(table_idx, btn_idx, "接收按钮应排在表格上方")

        # ★ §2.63：标题「要接收的文件」和「全部接收」**在同一行**（不是独占一行）
        self.assertIsNotNone(panel.title_label)
        title_idx = _top_index_of(lay, panel.title_label)
        self.assertEqual(
            title_idx, btn_idx,
            "标题应与「全部接收」排在同一行（原版是蓝色粗体标题 + 两颗按钮一行）",
        )
        win.close()

    def test_receive_panel_matches_the_original_pixels(self) -> None:
        """§2.63/§2.64：接收区按原版实测尺寸复刻。

        五列 ``名称/类型/大小/路径/时间``（可见区只放得下前两列，其余靠
        **水平滚动条**拖出来看，原版就有那条滚动条）；按钮 20px 高；
        「接收/另存/取消」没选中行时灰字禁用；行高 17px。
        """
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.83", focus=False)
        panel = win.recv_panel
        self.assertEqual(
            [panel.table.horizontalHeaderItem(c).text()
             for c in range(panel.table.columnCount())],
            ["名称", "类型", "大小", "路径", "时间"],
        )
        # 五列总宽必须**超出**可视区，否则水平滚动条不出现、后三列永远看不到
        total = sum(panel.table.columnWidth(c)
                    for c in range(panel.table.columnCount()))
        self.assertGreater(total, 200, f"列宽合计 {total} 太小，没有可滚的内容")
        # 名称列 115px：原版竖向网格线实测在 x=461（栏左 346 ⇒ 115 + 1px 边框）
        self.assertEqual(panel.table.columnWidth(0), 115, "名称列宽应与原版分隔线一致")
        # 原版「名称」表头**左对齐**（墨迹 x352），「类型」居中
        align0 = panel.table.horizontalHeaderItem(0).textAlignment()
        self.assertTrue(align0 & int(Qt.AlignLeft), "「名称」表头应左对齐")
        self.assertNotEqual(
            panel.table.horizontalScrollBarPolicy(), Qt.ScrollBarAlwaysOff,
            "接收表必须允许水平滚动（原版拖滚动条才能看到大小/路径/时间）",
        )
        # 按钮：原版 20px 高、直角、宋体 9pt 粗体
        for btn in panel._buttons:
            self.assertEqual(btn.height(), 20, f"「{btn.text()}」高度不对")
            self.assertEqual(btn.font().family(), "SimSun")
            self.assertTrue(btn.font().bold(), f"「{btn.text()}」应加粗")
        # 「接收 / 另存 / 取消」没选中行时是灰的（禁用）
        singles = [b for b in panel._buttons if b.text() in ("接收", "另存", "取消")]
        self.assertEqual(len(singles), 3)

        offer = PendingOffer(
            peer_ip="192.168.1.83",
            attachments=[Attachment(file_id=1, name="a.txt", size=2048)],
            packet_no=5,
        )
        win.add_offer(offer)
        self.qapp.processEvents()          # 让布局收敛（滚动条/行高才算得准）
        self.assertTrue(all(not b.isEnabled() for b in singles), "未选中时应置灰")
        panel.table.selectRow(0)
        self.assertTrue(all(b.isEnabled() for b in singles), "选中一行后应可点")
        # 行高 17px（原版网格线间距）
        self.assertEqual(panel.table.rowHeight(0), 17)
        # 整行没有竖向滚动条（有的话会吃掉 10px 把名称列挤窄）
        self.assertFalse(panel.table.verticalScrollBar().isVisible())
        # 后三列有内容：大小 2.0 KB、路径（还没收 ⇒ 空）、时间（拿到邀约的时刻）
        self.assertEqual(panel.table.item(0, 2).text(), "2.0 KB")
        self.assertEqual(panel.table.item(0, 3).text(), "")
        self.assertTrue(panel.table.item(0, 4).text(), "时间列应显示收到邀约的时刻")
        win.close()

    def test_input_area_edge_is_draggable(self) -> None:
        """§2.67：录入区上边缘能拖动，改变「消息区 / 录入区」的高度。

        原版实测可以拖（用户点名）。做法是左边竖向 QSplitter + 4px **透明**
        把手 —— 把手要占位才抓得住，但不能画出线，所以从消息区里扣
        （原版消息区 286 → 我们 282 + 4px 把手，输入区顶仍在 y369）。
        """
        win = self.window.open_chat("192.168.1.86", focus=False)
        win.resize(513, 494)
        self.qapp.processEvents()
        win.layout().activate()
        self.qapp.processEvents()

        self.assertTrue(hasattr(win, "vsplit"), "消息区和录入区之间要有竖向分隔条")
        self.assertEqual(win.vsplit.handleWidth(), 4)
        # 初始分法：消息区 283 + 把手 4 + 录入区 125 = 412（正文高度）
        self.assertEqual(win.vsplit.widget(1).height(), 125, "录入区默认 125px")
        self.assertEqual(
            win.vsplit.widget(1).mapTo(win, win.vsplit.widget(1).rect().topLeft()).y(),
            369, "录入区顶边应与原版一致（y369）",
        )

        # 拖动：把录入区压到 90 —— 必须真的变小（写死 setFixedHeight 就拖不动）
        win.vsplit.setSizes([318, 90])
        self.qapp.processEvents()
        self.assertEqual(win.vsplit.widget(1).height(), 90, "拖动后录入区应跟着变")
        # 不能无下限地压：编辑条 30 + 输入框 20 + 底条 24
        win.vsplit.setSizes([398, 10])
        self.qapp.processEvents()
        self.assertGreaterEqual(
            win.vsplit.widget(1).height(), 74,
            "录入区压到底也要容得下编辑条 + 一行输入 + 底条",
        )
        win.close()

    def test_chat_window_resize_keeps_controls_proportional(self) -> None:
        """§2.67：窗口能拉大，内部控件跟着自适应（原版行为）。

        原版最大化截图实测：**右栏宽度恒定 167、录入区高度恒定**，多出来的
        空间全给消息区（横向给消息区宽度、纵向给消息区高度）。不是等比缩放
        字号 —— 原版最大化后字号一个都没变。
        """
        win = self.window.open_chat("192.168.1.87", focus=False)
        win.show()
        sizes = {}
        for width, height in ((513, 494), (1200, 726)):
            win.resize(width, height)
            self.qapp.processEvents()
            win.layout().activate()
            self.qapp.processEvents()
            sizes[(width, height)] = (
                win.message_view.height(),
                win.message_view.width(),
                win.vsplit.widget(1).height(),
                win.side_panel.width(),
            )

        small = sizes[(513, 494)]
        big = sizes[(1200, 726)]
        self.assertEqual(small[3], 179)
        self.assertEqual(big[3], 179, "右栏定宽，不随窗口变宽（原版就是这样）")
        self.assertEqual(big[2], 125, "录入区高度不变，多出来的高度给消息区")
        self.assertGreater(big[0], small[0], "消息区应变高")
        self.assertGreater(big[1], small[1], "消息区应变宽")
        win.close()

    def test_chat_window_edges_are_hittable(self) -> None:
        """§2.67：无边框窗口四边 + 四角必须能命中，否则拖不动大小。"""
        from PySide6.QtCore import QPoint

        win = self.window.open_chat("192.168.1.88", focus=False)
        win.resize(600, 500)
        self.qapp.processEvents()
        grab = win._EDGE_GRAB  # noqa: SLF001
        mid_x, mid_y = 300, 250
        cases = {
            "左": (QPoint(1, mid_y), Qt.LeftEdge),
            "右": (QPoint(599, mid_y), Qt.RightEdge),
            "上": (QPoint(mid_x, 1), Qt.TopEdge),
            "下": (QPoint(mid_x, 499), Qt.BottomEdge),
            "左上": (QPoint(1, 1), Qt.LeftEdge | Qt.TopEdge),
            "右下": (QPoint(599, 499), Qt.RightEdge | Qt.BottomEdge),
        }
        for name, (pos, expect) in cases.items():
            got = win._edges_at(pos)  # noqa: SLF001
            self.assertEqual(got, expect, f"{name}边缘没命中")
        # 中间不算边缘（否则点消息区就被当成拖窗口了）
        self.assertFalse(win._edges_at(QPoint(mid_x, mid_y)))  # noqa: SLF001
        self.assertGreater(grab, 0)
        win.close()

    def test_peer_info_folds_while_files_are_pending(self) -> None:
        """§2.66：来件时「对方资料」**整块消失**（原版最大化截图：右栏顶部从
        工具条下沿直接就是「要接收的文件」，连头像都没有）。"""
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.84", focus=False)
        self.assertFalse(win.peer_info.isHidden(), "平时应显示对方资料")
        self.app.accept_files = lambda ip, atts, packet_no=0, **kw: None
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.84",
            attachments=[Attachment(file_id=2, name="b.txt", size=1)],
            packet_no=6,
        ))
        self.qapp.processEvents()
        self.assertTrue(win.peer_info.isHidden(), "来件时应整块藏起来")
        # 不占位：接收区必须顶到右栏最上沿（否则下面还是被那 36px 顶开）
        self.assertEqual(win.recv_panel.y(), 0, "接收区应贴右栏顶部")
        win._accept_offers(win.recv_panel.offer_items())  # noqa: SLF001
        self.assertFalse(win.recv_panel.isVisible(), "处理完接收区收回")
        self.assertFalse(win.peer_info.isHidden(), "接收区收回后应展开回来")
        win.close()

    def test_side_panel_keeps_the_two_to_one_ratio_when_maximized(self) -> None:
        """§2.66：接收区 : 发送区 = **2 : 1**，且两块都跟着窗口长。

        原版最大化截图**逐像素**量（旧结论 3:2 量错了边界，作废）：两块之间那条
        绿色横线在 y511，发送区标题行 y512..531、表头 y532 起、窗口底 y727 ——
        于是接收 = 74..510 = 437、发送 = 512..726 = 215，正好 2 : 1。
        以前发送区写死 129，窗口一最大化它不肯长高，右栏下方留一大片白 ——
        这正是用户说"最大化后右边差异太大"的那条。
        """
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.85", focus=False)
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.85",
            attachments=[Attachment(file_id=3, name="c.txt", size=1)],
            packet_no=7,
        ))
        small_recv = small_send = None
        for width, height in ((513, 494), (1200, 726)):
            win.resize(width, height)
            self.qapp.processEvents()
            win.layout().activate()
            self.qapp.processEvents()
            recv = win.recv_panel.height()
            send = win.send_panel.height()
            # 2:1 允许 2px 误差（布局按像素取整）
            self.assertAlmostEqual(
                recv / send, 2.0, delta=0.05,
                msg=f"{width}x{height} 下 接收 {recv} / 发送 {send} 不是 2:1",
            )
            # 两块加起来必须铺满整列，不许留白
            column = win.recv_panel.parentWidget()
            self.assertEqual(
                recv + send, column.height(),
                f"{width}x{height} 下右栏底部留白了 {column.height() - recv - send}px",
            )
            if small_recv is None:
                small_recv, small_send = recv, send
            else:
                self.assertGreater(recv, small_recv, "最大化后接收区应变高")
                self.assertGreater(send, small_send, "最大化后发送区应变高")
        win.close()

    def test_receive_panel_no_auto_accept_on_config(self) -> None:
        """§2.30：``auto_accept_files`` 默认 False —— 收到邀约只挂队列，不下载。"""
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        self.assertFalse(
            self.app.engine.settings.auto_accept_files,
            "自动接收默认必须是关的（原版要点按钮才收）",
        )
        win = self.window.open_chat("192.168.1.78", focus=False)
        win.add_offer(
            PendingOffer(
                peer_ip="192.168.1.78",
                attachments=[Attachment(file_id=5, name="手动收.txt", size=16)],
                packet_no=77,
            )
        )
        self.assertEqual(len(win.recv_panel.offers), 1)
        # 没有任何下载任务被创建
        self.assertEqual(
            [t for t in self.app.engine.all_transfers() if t.file_id == 5],
            [],
            "邀约不该自动变成下载任务",
        )
        win.close()

    def test_file_offer_goes_to_the_chat_queue_not_a_dialog(self) -> None:
        """收到文件邀约：**不弹模态框**，邀约落进聊天窗右侧队列 + 消息区提示。"""
        from linx.protocol.attachment import Attachment

        self.window._on_file_offer(  # noqa: SLF001
            "192.168.1.75",
            [Attachment(file_id=9, name="年报.pdf", size=4096)],
            4242,
        )
        win = self.window.chat_windows["192.168.1.75"]
        self.assertEqual(len(win.recv_panel.offers), 1, "邀约应挂进接收队列")
        self.assertEqual(win.recv_panel.offers[0].packet_no, 4242)
        self.assertGreater(win.recv_panel.item_row_count, 0, "列表里要能看见这一行")
        # 待接收列表里显示的是文件名（原版那一列就是「名称」）
        self.assertEqual(win.recv_panel.table.item(0, 0).text(), "年报.pdf")

        # 消息区**不插话**（§2.68）：邀约的去处是右栏队列，文件名只在那里出现。
        # 聊天区那条「XX 给您发送了 1 个文件(夹),请在右侧接收.时间 …」不是
        # `add_offer()` 写的，而是 `_handle_sendmsg` 建出来的 IN 消息由消息区
        # 按原版渲染（§2.69，见 test_pure_file_message_renders_original_notice_line）。
        # 两边都写就会重复两行 —— 1.5.7 之前的毛病正是 add_offer 自己 append。
        text = win.message_view.plain_text()
        self.assertNotIn("年报.pdf", text, "文件名只在右侧队列里出现")
        win.close()

    def test_incoming_file_offer_renders_one_notice_line_from_the_packet(self) -> None:
        """§2.69 真实链路：附件邀约报文 ⇒ 聊天区**只有一行**原版系统提示。

        这条走 `service._handle_sendmsg`（不是直接调 `add_offer`），锁住两件事：

        1. 那行提示确实由 IN 消息渲染出来（`file_notice_text` 的收侧措辞）；
        2. **只有一行** —— `add_offer()` 不许再自己 append 一遍，否则真实
           收文件时会出现两行重复提示（1.5.7 之前正是那样）。
        """
        from linx.protocol import constants as C
        from linx.protocol import packet as pkt

        ip = "172.26.125.239"
        win = self.window.open_chat(ip, focus=False)
        # 载荷形状照抄真机抓包：extra 第 1 段为空（正文）→ 第 2 段才是附件条目
        p = pkt.build(
            C.Command.SENDMSG,
            sender_name="haha",
            sender_host="DESKTOP-SG7APHV",
            extra="\x00" + "0:a.txt:0c:6ad77a82:1:\x07",
            options=int(C.Option.FILEATTACHOPT),
            packet_no=179293809,
        )
        self.app.engine.service._handle_sendmsg(p, ip)  # noqa: SLF001
        self.qapp.processEvents()

        text = win.message_view.plain_text()
        self.assertIn("给您发送了 1 个文件(夹),请在右侧接收.时间 ", text)
        self.assertNotIn("a.txt", text, "文件名只在右栏队列里出现")
        self.assertEqual(
            text.count("给您发送了"), 1, "提示行重复了 —— add_offer 又自己写了一行"
        )
        self.assertEqual(win.recv_panel.item_row_count, 1, "右栏队列要有这一行")
        win.close()

    def test_receive_done_notice_matches_original_wording(self) -> None:
        """§2.70：单个文件收完那行照原版逐字（含空格与中文弯引号）。"""
        from linx.ui.message_view import receive_done_text

        text = receive_done_text("讲话.pdf", r"c:\software\linx\Recv Files\讲话.pdf")
        self.assertEqual(
            text,
            r"文件 讲话.pdf 接收完成， 保存路径： “c:\software\linx\Recv Files\讲话.pdf” 。",
        )
        # 全角逗号/冒号后都有空格，右引号后还有一个空格才到句号 —— 三处都容易漏
        self.assertIn("接收完成， 保存路径： “", text)
        self.assertIn("” 。", text)

    def test_receive_all_notice_matches_original_wording(self) -> None:
        """§2.70：全部收完那行的数字与**不统一的空格**都要对。

        原版是 ``总共大小: 1.0MB 平均速度:65.3MB/s 费时:0.01秒 共1个文件:xxx``
        —— 只有第一处冒号后有空格。
        """
        from linx.model.message import TransferState
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import receive_all_text

        class Task:
            pass

        t = Task()
        t.attachment = Attachment(file_id=1, name="讲话.pdf", size=1048576)
        t.local_path = r"c:\x\讲话.pdf"
        t.started_at = 100.0
        t.finished_at = 100.01
        t.state = TransferState.DONE

        text = receive_all_text([t])
        self.assertTrue(
            text.startswith("文件全部接收完成。 总共大小: 1.0MB 平均速度:"), text
        )
        self.assertIn("费时:0.01秒 共1个文件:讲话.pdf", text)
        self.assertEqual(text.count("总共大小: "), 1, "第一处冒号后要有空格")
        self.assertNotIn("平均速度: ", text, "后面三处冒号后不能有空格")

    def test_receive_action_links_round_trip_the_path(self) -> None:
        """§2.70：四个链接的 href 必须能把带空格/反斜杠的 Windows 路径原样带回来。"""
        from PySide6.QtCore import QUrl

        from linx.ui.message_view import (
            ACTION_SCHEME,
            _FILE_ACTIONS,
            action_href,
            decode_action_url,
        )

        # 路径里塞上盘符冒号、空格、反斜杠、中文、百分号 —— 全是容易走样的东西
        path = r"c:\software\linx\Recv Files\100%完成_讲话.pdf"
        for action, label in _FILE_ACTIONS:
            url = QUrl(action_href(action, path))
            self.assertEqual(url.scheme(), ACTION_SCHEME, f"{label} 的 scheme 不对")
            got_action, got_path = decode_action_url(url)
            self.assertEqual(got_action, action, f"{label} 的动作没还原")
            self.assertEqual(got_path, path, f"{label} 的路径没还原")

    def test_receive_done_renders_notice_and_four_action_links(self) -> None:
        """§2.70：收完后消息区要同时出现提示行 + 四个可点链接。"""
        from linx.model.message import TransferState
        from linx.protocol.attachment import Attachment

        class Task:
            pass

        ip = "192.168.1.93"
        win = self.window.open_chat(ip, focus=False)
        win.show()
        self.qapp.processEvents()

        t = Task()
        t.peer_ip = ip
        t.attachment = Attachment(file_id=7, name="年报.pdf", size=2048)
        t.local_path = os.path.join(self.tmp.name, "年报.pdf")
        t.started_at = 1.0
        t.finished_at = 2.0
        from linx.model.message import Direction

        t.direction = Direction.IN
        t.state = TransferState.DONE
        t.packet_no = 999

        win.note_receive_done(t)
        self.qapp.processEvents()

        text = win.message_view.plain_text().replace("\u2060", "")
        self.assertIn("接收完成， 保存路径： “", text)
        self.assertIn("打开文件", text)
        self.assertIn("打开所在文件夹", text)
        self.assertIn("永久删除", text)
        win.close()

    def test_duplicate_offer_is_ignored(self) -> None:
        """同一条邀约重复投递只显示一次（报文可能被重传）。"""
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        atts = [Attachment(file_id=3, name="a.txt", size=1)]
        win = self.window.open_chat("192.168.1.76", focus=False)
        for _ in range(2):
            win.add_offer(
                PendingOffer(peer_ip="192.168.1.76", attachments=atts, packet_no=88)
            )
        self.assertEqual(len(win.recv_panel.offers), 1)
        win.close()

    def test_offer_lists_one_row_per_file(self) -> None:
        """一份邀约里有 3 个文件 → 列表里 3 行（原版是"一个文件一行"）。"""
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.80", focus=False)
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.80",
            attachments=[
                Attachment(file_id=i, name=f"第{i}个.dat", size=i * 100)
                for i in (1, 2, 3)
            ],
            packet_no=555,
        ))
        self.assertEqual(win.recv_panel.item_row_count, 3)
        self.assertEqual(
            {win.recv_panel.table.item(r, 0).text() for r in range(3)},
            {"第1个.dat", "第2个.dat", "第3个.dat"},
        )
        win.close()

    def test_partial_accept_keeps_the_rest_in_the_queue(self) -> None:
        """只收其中两个 → 第三个仍留在待接收列表里，且只协商收走的那两个。"""
        from PySide6.QtWidgets import QPushButton

        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.81", focus=False)
        started: list[tuple] = []
        self.app.accept_files = lambda ip, atts, packet_no=0, **kw: started.append(
            (ip, [a.name for a in atts], packet_no, kw.get("save_dir"))
        )
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.81",
            attachments=[
                Attachment(file_id=i, name=f"f{i}.dat", size=8) for i in (1, 2, 3)
            ],
            packet_no=666,
        ))

        # 显式选 0、1 两行。不用两次 ``selectRow`` —— 它默认带 ClearAndSelect，
        # 第二次会把第一次的选择清掉，测试就变成"只收了一个"。
        from PySide6.QtCore import QItemSelection, QItemSelectionModel

        table = win.recv_panel.table
        model = table.model()
        table.selectionModel().select(
            QItemSelection(model.index(0, 0), model.index(1, table.columnCount() - 1)),
            QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
        )
        buttons = {b.text(): b for b in win.recv_panel.findChildren(QPushButton)}
        buttons["接收"].click()

        self.assertEqual(len(started), 1)
        ip, names, packet_no, save_dir = started[0]
        self.assertEqual(ip, "192.168.1.81")
        self.assertEqual(len(names), 2, "只该协商被选中的那两个")
        self.assertEqual(packet_no, 666)
        self.assertIsNone(save_dir)
        self.assertEqual(len(win.recv_panel.offers), 1, "还剩一个没处理")
        self.assertEqual(len(win.recv_panel.offers[0].attachments), 1)
        self.assertEqual(win.recv_panel.item_row_count, 1)
        win.close()

    def test_accepting_all_offers_starts_download_and_clears_them(self) -> None:
        """点「全部接收」→ 逐条建下载任务，并把邀约从待接收列表摘掉。"""
        from PySide6.QtWidgets import QPushButton

        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.77", focus=False)
        started: list[tuple] = []
        self.app.accept_files = lambda ip, atts, packet_no=0, **kw: started.append(
            (ip, len(list(atts)), packet_no, kw.get("save_dir"))
        )
        win.add_offer(
            PendingOffer(
                peer_ip="192.168.1.77",
                attachments=[Attachment(file_id=4, name="b.txt", size=8)],
                packet_no=99,
            )
        )
        buttons = {b.text(): b for b in win.recv_panel.findChildren(QPushButton)}
        buttons["全部接收"].click()

        self.assertEqual(started, [("192.168.1.77", 1, 99, None)])
        self.assertEqual(win.recv_panel.offers, [])
        self.assertEqual(win.recv_panel.item_row_count, 0)
        win.close()

    def test_save_as_passes_the_chosen_directory(self) -> None:
        """「另存」要把用户选的目录一路传到引擎（``save_dir``）。

        选目录的对话框换成钩子 ——         真弹 ``QFileDialog`` 的话离屏测试会一直等，
        整轮测试就挂在这儿（已经踩过一次）。
        """
        from PySide6.QtWidgets import QPushButton

        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.82", focus=False)
        started: list[tuple] = []
        self.app.accept_files = lambda ip, atts, packet_no=0, **kw: started.append(
            (ip, len(list(atts)), packet_no, kw.get("save_dir"))
        )
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.82",
            attachments=[Attachment(file_id=6, name="d.txt", size=1)],
            packet_no=321,
        ))

        # 用户在对话框里点了"取消" → 什么都不该发生
        win.choose_save_directory = lambda: ""
        win._save_offers_as(win.recv_panel.offer_items())  # noqa: SLF001
        self.assertEqual(started, [], "没选目录就不该开始下载")
        self.assertEqual(len(win.recv_panel.offers), 1, "取消后邀约要还在队列里")

        # 选了目录 → 目录原样传给引擎，同时走的就是面板那颗「另存」按钮
        win.choose_save_directory = lambda: self.tmp.name
        buttons = {b.text(): b for b in win.recv_panel.findChildren(QPushButton)}
        win.recv_panel.table.selectRow(0)
        buttons["另存"].click()

        self.assertEqual(started, [("192.168.1.82", 1, 321, self.tmp.name)])
        self.assertEqual(win.recv_panel.offers, [])
        win.close()

    def test_application_accept_files_forwards_save_dir(self) -> None:
        """``LinxApp.accept_files`` 要把 ``save_dir`` 一路透传给引擎（「另存」靠它）。

        引擎本来就支持 ``save_dir``，但应用层原本**没有暴露**这个参数 ——
        于是聊天窗想"另存"也没有路可走。这条把这个透传钉住。
        """
        from linx.protocol.attachment import Attachment

        seen: list[tuple] = []
        self.app.engine.accept_files = lambda ip, atts, **kw: seen.append((ip, kw))
        self.app.accept_files(
            "1.2.3.4",
            [Attachment(file_id=1, name="x.bin", size=1)],
            packet_no=5,
            save_dir="/tmp/elsewhere",
        )
        self.assertEqual(
            seen, [("1.2.3.4", {"packet_no": 5, "save_dir": "/tmp/elsewhere"})]
        )

    def test_rejecting_offer_notifies_the_peer(self) -> None:
        """点「取消」→ 通知对端释放资源，并摘掉队列里的那一行。

        §2.63：原版第二行最后一颗写的是「取消」（不是「拒收」），语义一样 ——
        选中某一行后按它 = "这一条我不要了"。
        """
        from PySide6.QtWidgets import QPushButton

        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.78", focus=False)
        rejected: list[tuple] = []
        self.app.reject_files = lambda ip, atts, packet_no=0: rejected.append(
            (ip, len(list(atts)), packet_no)
        )
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.78",
            attachments=[Attachment(file_id=5, name="c.txt", size=1)],
            packet_no=77,
        ))
        win.recv_panel.table.selectRow(0)
        buttons = {b.text(): b for b in win.recv_panel.findChildren(QPushButton)}
        buttons["取消"].click()

        self.assertEqual(rejected, [("192.168.1.78", 1, 77)])
        self.assertEqual(win.recv_panel.offers, [])
        win.close()

    def test_menu_shortcuts_are_registered_on_the_window(self) -> None:
        """菜单收进弹出按钮之后，快捷键必须还能用。

        QMenu 当弹出菜单时是独立的顶层窗口，而 QAction 默认是 WindowShortcut
        上下文 —— 动作只挂在菜单上、不挂到主窗口上的话，F5 / Ctrl+H / Ctrl+,
        会**在菜单没弹出来时全部失效**。这条就是把这个坑钉死。
        """
        from PySide6.QtGui import QAction

        win = self.window
        window_actions = set(win.actions())
        with_shortcut = [
            a for a in win.menu_btn.menu().findChildren(QAction)
            if a.shortcut().toString() and a.parent() is not None
        ]
        self.assertTrue(with_shortcut, "菜单里应该至少有几个带快捷键的动作")
        for act in with_shortcut:
            self.assertIn(
                act, window_actions,
                f"带快捷键的动作「{act.text()}」({act.shortcut().toString()}) "
                f"没有挂到主窗口上，快捷键不会生效",
            )

    def test_absence_switch(self) -> None:
        self.app.set_absence(3)  # 开会
        self.assertEqual(int(self.app.settings.absence), 3)
        self.window._sync_absence_widgets(3)  # noqa: SLF001
        self.assertEqual(self.window.status_combo.currentData(), 3)
        self.app.set_absence(0)

    def test_tray_icon_construction_is_optional(self) -> None:
        """offscreen 平台没有系统托盘是正常的，这里只验证不抛异常。"""
        from linx.ui.tray import tray_available

        available = tray_available()
        self.assertIsInstance(available, bool)

    def test_screenshot_overlay_constructs(self) -> None:
        from linx.ui.screenshot import ScreenshotOverlay

        overlay = ScreenshotOverlay()
        self.assertIsNotNone(overlay)
        overlay.close()

    def test_quit_path_does_not_hang(self) -> None:
        self.window._force_quit = True  # noqa: SLF001
        self.window.close()
        self.assertFalse(self.window.isVisible())

    def test_topmost_handle_is_pointer_width(self) -> None:
        """§2.40 真凶：``SetWindowPos`` 的特殊句柄必须是指针宽度。

        前一个版本传的是 Python ``-1``，64 位下被截成 ``0x00000000FFFFFFFF``，
        Windows 不认 → **返回 0、置顶静默失败**，于是"在最大化窗口后面展开"。
        """
        import ctypes

        from linx.ui.main_window import _topmost_insert_after

        bits = ctypes.sizeof(ctypes.c_void_p) * 8
        self.assertEqual(
            ctypes.cast(_topmost_insert_after(True), ctypes.c_void_p).value,
            (1 << bits) - 1,  # HWND_TOPMOST = (HWND)-1
        )
        self.assertEqual(
            ctypes.cast(_topmost_insert_after(False), ctypes.c_void_p).value,
            (1 << bits) - 2,  # HWND_NOTOPMOST = (HWND)-2
        )

    def test_dock_keeps_edge_on_top_of_maximized_window(self) -> None:
        """§2.39/§2.40 用户实测：贴顶收起后，别的窗口一最大化就把 3px 边条盖住；
        展开时**在最大化窗口后面出现**（等于没用）。

        这条钉住三件事：
          * 收起时置顶（边条不被遮盖）；
          * 展开时置顶（否则浮不出最大化窗口）；
          * 只有在**面板被激活**（用户点了它、成为前台窗口）之后才撤置顶 ——
            不能在展开 600ms 后无条件撤，那时前台还是最大化窗口。
        """
        from unittest.mock import patch

        from PySide6.QtCore import QEvent, QPoint

        from linx.ui.main_window import MainWindow

        win = self.window
        s = self.app.settings
        old_dock, old_bottom = s.auto_hide_dock, s.no_dock_bottom
        old_wayland = win._wayland
        calls: list[bool] = []
        real_set_topmost = win._set_topmost

        def record(on: bool) -> bool:
            calls.append(bool(on))
            return real_set_topmost(on)

        try:
            s.auto_hide_dock = True
            s.no_dock_bottom = False
            # 本用例测的是 Linux 停靠状态机（_linux_dock_tick），在 Windows 上
            # 跑会走 QCursor 轮询分支——伪装平台让状态机路径真正被执行。
            # Wayland 下贴顶收起已停用，必须显式标成 xcb 才能测到状态机。
            with patch.object(sys, "platform", "linux"):
                win._wayland = False
                win.show()
                win.move(100, 0)
                win._docked = False
                # 启动时 _dock_wait_enter=True（主界面刚出来先保持展开，等鼠标进过
                # 面板才允许收）。直接调 _dock_tick 得先把这个前置状态摆好，
                # 否则这条用例测的是防抖闸门、不是置顶策略。
                win._dock_wait_enter = False
                win._dock_hold_until = 0.0
                win._set_topmost = record  # type: ignore[method-assign]

                win._dock_now()
                self.assertTrue(win._docked)
                self.assertIn(True, calls, "收起时必须置顶，否则边条会被最大化窗口盖住")

                calls.clear()
                win._dock_hold_until = 0.0   # 越过收起保护期，模拟稍后鼠标回到顶边
                win._pointer_inside = True   # 模拟鼠标进入边条（enter/leave 事件）
                win._dock_tick()
                self.assertFalse(win._docked)
                self.assertEqual(win.y(), 0)
                self.assertIn(True, calls, "展开时必须置顶，否则浮不出最大化窗口")

                # 展开后立刻验证：不能自己把置顶撤掉（旧版 600ms 定时器就在这翻车）
                self.assertNotIn(False, calls, "展开后不许立刻撤置顶")

                # 面板被激活（用户点了它）→ 撤置顶，恢复成普通窗口
                # 注意：offscreen 下 winId 是假的、SetWindowPos 会失败，所以这里
                # 直接把状态标成"已置顶"，只验证 changeEvent 的**策略**。
                win._topmost = True
                with patch.object(MainWindow, "isActiveWindow", return_value=True):
                    calls.clear()
                    win.changeEvent(QEvent(QEvent.ActivationChange))
                self.assertIn(False, calls, "面板激活后应撤掉置顶，别一直压着别的程序")
        finally:
            s.auto_hide_dock, s.no_dock_bottom = old_dock, old_bottom
            win._wayland = old_wayland
            win._set_topmost = real_set_topmost  # type: ignore[method-assign]
            win.move(100, 100)

    @unittest.skipUnless(
        os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") != "offscreen",
        "需要真实 Windows 窗口句柄（offscreen 下 winId 是假的，SetWindowPos 必失败）",
    )
    def test_set_topmost_really_applies_on_windows(self) -> None:
        """真机验证：``_set_topmost(True/False)`` 必须真的改掉 WS_EX_TOPMOST。

        这条不能被 mock 掉 —— 正是"看起来改了、其实返回 0"的那类 bug。
        """
        import ctypes

        from PySide6.QtWidgets import QApplication

        win = self.window
        win.show()
        QApplication.processEvents()
        hwnd = int(win.winId())
        gwl_exstyle, ws_ex_topmost = -20, 0x00000008

        def is_topmost() -> bool:
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, gwl_exstyle)
            return bool(ex & ws_ex_topmost)

        win._topmost = False
        self.assertTrue(win._set_topmost(True), "置顶调用失败（句柄/参数不对）")
        QApplication.processEvents()
        self.assertTrue(is_topmost(), "调用成功但窗口并没置顶")
        self.assertTrue(win._set_topmost(False))
        QApplication.processEvents()
        self.assertFalse(is_topmost(), "取消置顶没生效")

    def test_dock_to_top_auto_hides(self) -> None:
        """§2.34：主面板贴顶 + 鼠标不在面板上 → 自动收起；鼠标回顶 → 滑回。

        「主面板自动停靠隐藏」（系统设置页那颗勾选）的真功能回归。
        QCursor.pos 打桩，不动真实鼠标。
        """
        from unittest.mock import patch

        from PySide6.QtCore import QPoint

        win = self.window
        s = self.app.settings
        old_dock, old_bottom, old_wayland = s.auto_hide_dock, s.no_dock_bottom, win._wayland
        try:
            s.auto_hide_dock = True
            s.no_dock_bottom = False
            # 本用例测 Linux 状态机（_linux_dock_tick），Windows 上伪装平台；
            # Wayland 下贴顶收起已停用，必须显式标成 xcb 才能测到状态机。
            with patch.object(sys, "platform", "linux"):
                win._wayland = False
                win.show()
                win.move(100, 0)
                win._docked = False
                # 同上：跳过"等鼠标进过面板"的启动防抖，只验证贴顶 + 离开 → 收起
                win._dock_wait_enter = False
                win._dock_hold_until = 0.0
                # 贴顶松手 → 收起（压成 3px 边条，位置不动）
                before_h = win.height()
                win._dock_now()
                self.assertTrue(win._docked)
                self.assertEqual(win.height(), win._DOCK_EDGE, "收起后应只剩 3px 边条")
                self.assertEqual(win.y(), 0, "收起不应再靠负坐标，位置留原地")

                # 鼠标移到屏幕上沿 → 滑回，高度恢复
                win._dock_hold_until = 0.0   # 越过收起保护期，模拟稍后鼠标回到顶边
                win._pointer_inside = True   # 模拟鼠标进入边条（enter/leave 事件）
                win._dock_tick()
                self.assertFalse(win._docked)
                self.assertEqual(win.height(), before_h, "展开要恢复原高度")

                # 关掉开关（或"不自动停靠"）→ 收起状态被强制复位
                win._docked = True
                win._apply_dock_size(True)
                self.assertEqual(win.height(), win._DOCK_EDGE)
                s.no_dock_bottom = True
                win._dock_tick()
                self.assertFalse(win._docked)
                self.assertGreater(win.height(), win._DOCK_EDGE, "关掉开关必须把高度还原")
        finally:
            s.auto_hide_dock, s.no_dock_bottom = old_dock, old_bottom
            win._wayland = old_wayland
            win._docked = False
            win._apply_dock_size(False)
            win.move(100, 100)

    def test_wayland_drag_does_not_collapse_window(self) -> None:
        """Wayland 下贴顶自动收起已整体停用（2027-01-01 用户决定）。

        原生 Wayland 拿不到窗口 y 和拖动释放点，边条收在哪只能听合成器的；
        与其"收起位置不可控"，不如停用：面板当普通窗口，GNOME 拖到顶边
        平铺/最大化就走系统行为，程序不得拦截、不得自动收起。
        """
        from unittest.mock import patch

        win = self.window
        s = self.app.settings
        old_dock, old_bottom, old_wayland = s.auto_hide_dock, s.no_dock_bottom, win._wayland
        try:
            s.auto_hide_dock = True
            s.no_dock_bottom = False
            # 本用例测 Wayland 停用路径，Windows 上伪装平台让 tick 走 linux 分支。
            with patch.object(sys, "platform", "linux"):
                win._wayland = True
                win.show()
                win.move(100, 0)
                win._docked = False
                win._apply_dock_size(False)
                win._dock_wait_enter = False
                win._dock_hold_until = 0.0

                before_h = win.height()
                with patch.object(type(win), "isActiveWindow", return_value=False):
                    win._dock_tick()
                self.assertFalse(win._docked, "Wayland 下 tick 不得收起主窗")
                self.assertEqual(win.height(), before_h)

                # GNOME 拖到顶边的平铺/最大化尺寸：程序不得拦截，保持原样
                win.resize(1853, 584)
                self.assertFalse(win._docked, "Wayland 下平铺不得转为收起")
                self.assertEqual(win.width(), 1853)
                win._dock_tick()
                self.assertFalse(win._docked)
                self.assertEqual(win.height(), 584, "Wayland 下 tick 不得改合成器给的尺寸")

                # 手动收起/展开状态机仍可用（万一状态残留能复位）
                win._dock_now()
                self.assertTrue(win._docked)
                win._undock(keep_topmost=False)
                self.assertFalse(win._docked)
        finally:
            s.auto_hide_dock, s.no_dock_bottom = old_dock, old_bottom
            win._wayland = old_wayland
            win._docked = False
            win._apply_dock_size(False)
            win.move(100, 100)

    def test_message_head_color_follows_direction(self) -> None:
        """照原版截图采样：收到的消息头**蓝色**、发出的**绿色**。

        之前所有消息头都用皮肤主色加粗 —— 用户对着原版截图说"聊天窗口只会
        我说什么就堆砌什么"，方向配色 + 缩进就是原版分辨收发的全部手段。
        """
        import time

        from linx.model.message import Direction, Message, MessageKind
        from linx.ui.message_view import head_color, message_blocks
        from linx.ui.theme import get_palette

        palette = get_palette("steel")
        msg = Message(
            uid="u1",
            peer_ip="192.168.1.90",
            direction=Direction.IN,
            kind=MessageKind.TEXT,
            text="你好",
            timestamp=time.time(),
        )
        blocks = message_blocks(msg, "对方", palette, "我")
        head_html = blocks[0][1]
        self.assertIn(head_color(msg), head_html)
        self.assertEqual(head_color(msg), "#1414c8")
        # 正文块缩进（原版正文相对发送者行右移一个字宽）
        body_fmt = blocks[1][0]
        self.assertEqual(body_fmt.leftMargin(), 16)

        msg.direction = Direction.OUT
        self.assertEqual(head_color(msg), "#008040")

    def test_knock_renders_as_blue_system_line(self) -> None:
        """原版把闪屏振动渲染成蓝色系统行（"对方刚给您发送了一个闪屏振动."），
        不是醒目的红字正文。"""
        import time

        from linx.model.message import Direction, Message, MessageKind
        from linx.ui.message_view import message_blocks
        from linx.ui.theme import get_palette

        palette = get_palette("steel")
        msg = Message(
            uid="u2",
            peer_ip="192.168.1.91",
            direction=Direction.IN,
            kind=MessageKind.KNOCK,
            text="",
            timestamp=time.time(),
        )
        blocks = message_blocks(msg, "对方", palette, "我")
        body_html = blocks[1][1]
        self.assertIn("闪屏振动", body_html)
        # §2.69 起系统行用**采样自原版**的 #2159DE（旧值 #1414c8 偏深）。
        from linx.ui.message_view import _COLOR_SYSTEM

        self.assertEqual(_COLOR_SYSTEM, "#2159DE")
        self.assertIn(_COLOR_SYSTEM, body_html)

    def test_pure_file_message_renders_original_notice_line(self) -> None:
        """§2.69：纯文件消息在消息区**只有一行蓝色系统提示**，照原版逐字。

        用户拿原版截图（1:1）对着比：原版收发文件都不显示"发送者 时间"头、
        也不列文件名，只有

        * 发出 `您给 PC 发送了 1 个文件,0 个文件夹，共计 1 个.(时间:16:23:25)`
        * 收到 `PC 给您发送了 1 个文件(夹),请在右侧接收.时间 16:24:05.`

        标点（半角/全角混用）和"文件(夹)"这种措辞都是原版的，别"顺手改规范"。
        """
        import time

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment, FileType
        from linx.ui.message_view import file_notice_text, message_blocks
        from linx.ui.theme import get_palette

        palette = get_palette("steel")
        stamp = time.strftime("%H:%M:%S", time.localtime(1761367405))
        att = lambda i, n, t=FileType.REGULAR: Attachment(file_id=i, name=n, size=1, file_type=t)

        # --- 发出：2 个文件 + 1 个文件夹 ---
        out_msg = Message(
            uid="f1", peer_ip="192.168.1.90", direction=Direction.OUT,
            kind=MessageKind.FILE, state=MessageState.SENT, peer_name="PC",
            attachments=[att(1, "a.txt"), att(2, "b.txt"), att(3, "资料", FileType.DIR)],
            timestamp=1761367405,
        )
        text = file_notice_text(out_msg, "PC")
        self.assertEqual(
            text, f"您给 PC 发送了 2 个文件,1 个文件夹，共计 3 个.(时间:{stamp})"
        )
        # 半角逗号 + 全角逗号 + 结尾半角句点，一处都不能"规范化"
        self.assertIn("个文件,1 个文件夹，共计", text)
        self.assertIn("个.(时间:", text, "半角句点 + 半角括号")
        self.assertTrue(text.endswith(")"), text)
        blocks = message_blocks(out_msg, "PC", palette, "我")
        self.assertEqual(len(blocks), 1, "纯文件消息只该有一块，不能带消息头")
        self.assertEqual(blocks[0][2], "system")
        self.assertIn("color:#2159DE", blocks[0][1])
        self.assertNotIn("a.txt", blocks[0][1], "原版不列文件名")

        # --- 收到：措辞完全不同，且同样不列文件名 ---
        in_msg = Message(
            uid="f2", peer_ip="192.168.1.90", direction=Direction.IN,
            kind=MessageKind.FILE, peer_name="PC",
            attachments=[att(4, "来的.doc")], timestamp=1761367445,
        )
        text = file_notice_text(in_msg, "PC")
        in_stamp = time.strftime("%H:%M:%S", time.localtime(1761367445))
        self.assertEqual(
            text, f"PC 给您发送了 1 个文件(夹),请在右侧接收.时间 {in_stamp}."
        )
        self.assertIn("(夹),请在右侧接收.时间 ", text)
        self.assertTrue(text.endswith("."))
        self.assertNotIn("来的.doc", text)

    def test_attachment_with_body_still_shows_head_and_file_name(self) -> None:
        """§2.69 的反向约束：带正文的附件消息**不能**被收成一行系统提示 ——
        那是真聊天内容，该有"发送者 时间"头 + 正文 + 附件行。"""
        import time

        from linx.model.message import Direction, Message, MessageKind
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import message_blocks
        from linx.ui.theme import get_palette

        palette = get_palette("steel")
        msg = Message(
            uid="f3", peer_ip="192.168.1.90", direction=Direction.IN,
            kind=MessageKind.FILE, peer_name="PC", text="这是你要的文件",
            attachments=[Attachment(file_id=5, name="报表.xlsx", size=99)],
            timestamp=time.time(),
        )
        blocks = message_blocks(msg, "PC", palette, "我")
        self.assertGreaterEqual(len(blocks), 3, "消息头 + 正文 + 附件行")
        self.assertEqual(blocks[0][2], "head")
        self.assertIn("这是你要的文件", blocks[1][1])
        self.assertIn("报表.xlsx", blocks[2][1])
        joined = "".join(b[1] for b in blocks)
        self.assertNotIn("请在右侧接收", joined, "带正文的消息不该发系统提示")

    def test_chat_window_shows_peer_info_panel(self) -> None:
        """右栏顶部要有「对方资料」块（用户名/主机/登录名/组名/IP地址）。"""
        from linx.model.peer import Peer

        peer = Peer(
            ip="192.168.1.92",
            name="张伟",
            host="DESKTOP-A1B2",
            login_name="zhangw",
            group="我的好友",
        )
        self.app.engine.service.peers[peer.ip] = peer
        try:
            win = self.window.open_chat("192.168.1.92", focus=False)
            self.assertIn("对方资料", win.peer_info_title.text())
            body = win.peer_info_body.text()
            for field in ("用户名:张伟", "主 机:DESKTOP-A1B2", "登录名:zhangw",
                          "组 名:我的好友", "IP地址:192.168.1.92"):
                self.assertIn(field, body)
        finally:
            self.app.engine.service.peers.pop("192.168.1.92", None)

    def test_receive_panel_hidden_until_offer_arrives(self) -> None:
        """「要接收的文件」平时不占位，来邀约才出现 —— 原版右栏平时只有
        对方资料和发送监视。"""
        from linx.model.message import PendingOffer
        from linx.protocol.attachment import Attachment

        win = self.window.open_chat("192.168.1.93", focus=False)
        # 真引擎的 accept_files 会开 TCP 协商 —— 换成空操作（这里只验证 UI）
        self.app.accept_files = lambda ip, atts, packet_no=0, **kw: None
        self.assertFalse(win.recv_panel.isVisible(), "平时不该显示接收区")
        win.add_offer(PendingOffer(
            peer_ip="192.168.1.93",
            attachments=[Attachment(file_id=9, name="x.txt", size=1)],
            packet_no=7,
        ))
        self.assertTrue(win.recv_panel.isVisible())

        # 全部处理完 → 接收区自动收回
        win._accept_offers(win.recv_panel.offer_items())  # noqa: SLF001
        self.assertEqual(win.recv_panel.offer_count(), 0)
        self.assertFalse(win.recv_panel.isVisible(), "处理完应收回去")
        win.close()

    def test_windows_are_compact_like_the_original(self) -> None:
        """原版**实测**尺寸：主窗口 205×605、1 对 1 聊天窗 **513×494**。

        §2.62（用户提供的完整原版截图）纠正了上一轮的 520：那张图底边被裁、「关闭(C)/发送(S)」只露上半截，才误判成“比 494 高 26px”。实际就是 494（按钮在 y477..488 完整可见）、宽 513。

        尺寸改过四轮，都是用户嫌"不像"：
          400×620（早期照现代 IM 给）→ 232×620（§2.13 照截图估）
          → 205×605（§2.15 虚机逐像素量准）
        聊天窗：820 → 560（§2.13 估）→ 511×494（§2.16 量）→ **511×520**（§2.19 ⑧）。
        最后这一改的原因：§2.16 那张量尺的截图**底边被裁掉了**（「关闭(C)/发送(S)」
        只露出上半截），所以高度少了 26px —— 而 26px 正好等于顶带（40+40）
        相对旧值（28+26）多出来的那 26px。宽度 511 是两次独立测量一致的。
        这条钉住**当前**默认尺寸，防止以后有人改回去。
        """
        win = self.window.open_chat("192.168.1.94", focus=False)
        self.assertEqual(win.width(), 513)
        self.assertEqual(win.height(), 494)
        self.assertLess(self.window.minimumSizeHint().width(), 300,
                        "主窗口最小宽度必须放得下 232px 的原版比例")
        win.close()

    def test_no_history_link_on_top_of_message_view(self) -> None:
        """消息区顶部**没有**「显示最近历史消息记录」链接（§2.26 ④）。

        早期复刻版在消息区顶上加过一行蓝色"点击此处…显示最近历史消息记录"，
        本轮拿用户的并排截图（1:1）逐区域比对：**原版消息区顶部是空的**，
        这行蓝字纯属多余，已删。这条反向钉住，防止有人再加回来。
        """
        win = self.window.open_chat("192.168.1.95", focus=False)
        self.assertFalse(hasattr(win, "history_link"), "history_link 已删，别加回来")
        win.close()

    def test_default_skin_is_apple(self) -> None:
        """默认皮肤是 Apple 浅色（1.10.18 重新设计 UI 起；此前是 steel）。

        老配置里的 "linx"/"windows"/"feiq" 等已移除的皮肤 key 回退到当前默认。
        """
        from linx.ui.theme import DEFAULT_SKIN, get_palette

        self.assertEqual(DEFAULT_SKIN, "apple_light")
        for legacy in ("windows", "linx", "feiq"):
            self.assertEqual(get_palette(legacy).key, "apple_light", legacy)
        self.assertEqual(get_palette(None).key, "apple_light")

    # ------------------------------------------------------------------
    # §2.14 主窗口不再有传输面板 + 截图是内嵌图片
    # ------------------------------------------------------------------

    def test_main_window_has_no_transfer_dock(self) -> None:
        """主窗口**不应该**有任何 QDockWidget（原版没有文件传输面板）。

        用户明确要求：文件传输队列全部移到具体好友的聊天窗里。
        这条钉住"主窗口别再长回来"。
        """
        from PySide6.QtWidgets import QDockWidget

        self.assertFalse(
            self.window.findChildren(QDockWidget),
            "主窗口不该再有停靠面板（传输进度只归聊天窗管）",
        )
        self.assertFalse(hasattr(self.window, "transfer_panel"))

    def test_inline_image_detection(self) -> None:
        """内嵌图片的判定：正好一个图片附件 + 没有正文。"""
        from linx.model.message import looks_like_inline_image
        from linx.protocol.attachment import Attachment

        png = Attachment(file_id=1, name="截图-20261013-223000.png", size=1024)
        self.assertTrue(looks_like_inline_image([png], ""))
        self.assertFalse(looks_like_inline_image([png], "看看这个"), "带正文 = 普通文件")
        self.assertFalse(
            looks_like_inline_image([png, Attachment(file_id=2, name="b.png")], ""),
            "多张图 = 普通文件（走接收队列）",
        )
        self.assertFalse(
            looks_like_inline_image([Attachment(file_id=3, name="a.pdf")], ""),
            "不是图片 = 普通文件",
        )

    def test_incoming_image_is_auto_accepted_not_queued(self) -> None:
        """收到内嵌图片：直接收下（save_dir 是图片目录），**不进接收队列**。"""
        from linx.protocol.attachment import Attachment

        accepted: list[tuple] = []
        offered: list[tuple] = []

        engine = self.app.engine
        real_accept = engine.accept_files
        engine.accept_files = lambda ip, atts, packet_no=0, **kw: (
            accepted.append((ip, [a.name for a in atts], packet_no, kw.get("save_dir")))
            or []
        )
        engine.callbacks.emit = lambda name, *args: (
            offered.append(args) if name == "file_offer" else None
        )
        try:
            engine._on_inline_image(  # noqa: SLF001
                "192.168.1.97",
                [Attachment(file_id=1, name="shot.png", size=2048)],
                4242,
            )
        finally:
            engine.accept_files = real_accept

        self.assertEqual(len(accepted), 1, "图片必须自动接收")
        ip, names, packet_no, save_dir = accepted[0]
        self.assertEqual(ip, "192.168.1.97")
        self.assertEqual(packet_no, 4242)
        self.assertTrue(save_dir and save_dir.endswith("images"), f"收图目录不对：{save_dir}")
        self.assertEqual(offered, [], "图片不该进接收队列")

    def test_message_view_renders_inline_image(self) -> None:
        """图片消息要在消息区里真的画出图（走 QTextDocument 的资源机制）。"""
        import time

        from PySide6.QtGui import QImage, QTextDocument
        from PySide6.QtCore import QUrl

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import IMAGE_SCHEME, MessageView
        from linx.ui.theme import get_palette

        png = os.path.join(self.tmp.name, "内联测试图.png")
        self.assertTrue(QImage(8, 8, QImage.Format_RGB32).save(png, "PNG"))

        view = MessageView(get_palette("steel"), self_name="我")
        msg = Message(
            uid="img-1",
            peer_ip="192.168.1.98",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[Attachment(file_id=1, name="内联测试图.png", size=10, local_path=png)],
        )
        view.append_message(msg, "对方")

        self.assertIn("img-1", view._image_paths)  # noqa: SLF001
        resource = view.document().resource(
            QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + "img-1")
        )
        self.assertIsInstance(resource, QImage)
        self.assertFalse(resource.isNull())
        view.deleteLater()

    def test_message_view_hides_the_inline_image_placeholder_marker(self) -> None:
        """§2.71：内嵌图那条消息的正文是占位标记 `/~#>tid<B~`，**不许显示**。

        原版发图前要先发一条正文为 `/~#>传输号<B~` 的 SENDMSG，图才有位置
        （§2.25）。这个标记是给协议用的，界面上只该看到图。用户实测：
        "截图发送后关窗再打开，对话内容就变成了 `/~#>4f5eef68<B~` + 附件行"。
        """
        import time

        from PySide6.QtGui import QImage

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import MessageView
        from linx.ui.theme import get_palette

        png = os.path.join(self.tmp.name, "占位测试.png")
        self.assertTrue(QImage(8, 8, QImage.Format_RGB32).save(png, "PNG"))

        view = MessageView(get_palette("steel"), self_name="我")
        base = dict(
            peer_ip="192.168.1.99", direction=Direction.OUT,
            kind=MessageKind.IMAGE, state=MessageState.SENT, timestamp=time.time(),
            attachments=[Attachment(file_id=0, name="占位测试.png", size=10, local_path=png)],
        )
        # ① 正文只有标记 → 一个字都不该显示
        view.append_message(Message(uid="ph-1", text="/~#>4f5eef68<B~", **base), "对方")
        text = view.toPlainText().replace("\ufffc", "")
        self.assertNotIn("/~#", text, "占位标记漏到界面上了")
        self.assertNotIn("4f5eef68", text)

        # ② 标记之外还有真正的说明文字 → 说明文字要留下
        view2 = MessageView(get_palette("steel"), self_name="我")
        view2.append_message(
            Message(uid="ph-2", text="/~#>4f5eef68<B~ 看这张", **base), "对方"
        )
        text2 = view2.toPlainText().replace("\ufffc", "")
        self.assertNotIn("/~#", text2)
        self.assertIn("看这张", text2, "标记后面的说明文字不能跟着丢掉")
        view.deleteLater()
        view2.deleteLater()

    def test_history_backfills_image_path_with_other_extension(self) -> None:
        """§2.71：老记录里图名是 `.jpg`、磁盘上是 `.png`，也要能找回来。

        截图落盘是 PNG，发出去时转成 JPEG，所以消息里记的名字带 `.jpg`。
        只按全名找（老逻辑）永远找不着，于是"关窗再打开图就消失了"。
        """
        import time

        from PySide6.QtGui import QImage

        from linx.model.message import Direction, Message, MessageKind
        from linx.protocol.attachment import Attachment

        old_dir = self.app.settings.download_dir
        self.app.settings.download_dir = self.tmp.name
        try:
            img_dir = os.path.join(self.tmp.name, "images")
            os.makedirs(img_dir, exist_ok=True)
            png = os.path.join(img_dir, "截图-x.png")
            self.assertTrue(QImage(10, 10, QImage.Format_RGB32).save(png, "PNG"))

            msg = Message(
                peer_ip="10.1.1.1", kind=MessageKind.IMAGE, direction=Direction.OUT,
                text="/~#>abc123<B~", timestamp=time.time(),
                attachments=[Attachment(file_id=0, name="截图-x.jpg", size=1)],
            )
            self.app.engine.history.add_message(msg)

            rows = self.app.engine.history_messages("10.1.1.1")
            got = rows[-1].attachments[0].local_path or ""
            self.assertTrue(got, "同名不同后缀没找回来 —— 重开聊天窗就看不到图了")
            self.assertTrue(got.endswith(".png"), got)
        finally:
            self.app.settings.download_dir = old_dir

    def test_history_backfills_received_image_via_transfer_table(self) -> None:
        """§2.71：**收到的**图落盘时被改名，只能靠传输表把名字接起来。

        对端发来的附件名是 ``截图-….jpg``，我们落盘存成
        ``linx-<传输号>-<哈希>.jpg``。消息里记的是原名，目录里是改名后的 ——
        只按名字翻目录永远找不到（用户实测"接收截图也是"）。
        传输表里两个名字都在（``name`` + ``local_path``），用它当桥。
        """
        import time

        from PySide6.QtGui import QImage

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment

        old_dir = self.app.settings.download_dir
        self.app.settings.download_dir = self.tmp.name
        self.app.engine.settings.download_dir = self.tmp.name
        try:
            img_dir = os.path.join(self.tmp.name, "images")
            os.makedirs(img_dir, exist_ok=True)
            saved = os.path.join(img_dir, "linx-aa000077-3553a5d5.jpg")
            self.assertTrue(QImage(10, 10, QImage.Format_RGB32).save(saved, "JPG"))

            name = "截图-20261025-211336.jpg"
            att = Attachment(file_id=1, name=name, size=708)
            msg = Message(
                peer_ip="10.1.1.2", direction=Direction.IN, kind=MessageKind.IMAGE,
                state=MessageState.ACKED, text="/~#>aa000077<B~",
                timestamp=time.time(), attachments=[att],
            )
            self.app.engine.history.add_message(msg)
            self.app.engine.history.save_transfer(
                "t-recv-1", "10.1.1.2", att, Direction.IN, "done", saved, 708
            )

            rows = self.app.engine.history_messages("10.1.1.2")
            got = rows[-1].attachments[0].local_path or ""
            self.assertEqual(got, saved, "收到的图没按传输表找回来")
        finally:
            self.app.settings.download_dir = old_dir
            self.app.engine.settings.download_dir = old_dir

    def test_message_view_renders_legacy_lzw_img_file(self) -> None:
        """飞秋 ``LZW!`` 格式的 ``.img`` 也要显示出来（§2.41）。

        历史版本把原版发来的压缩图原样存成了 ``.img``，``QImage(path)`` 按后缀
        挑解码器挑不中、``isNull()`` 为真，界面就静默没有图。现在
        :func:`linx.ui.message_view._load_image_any` 会按内容重试并就地解压，
        所以**老聊天记录里的图也能补显示出来**。
        """
        import time

        from PySide6.QtGui import QImage, QTextDocument
        from PySide6.QtCore import QUrl

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import IMAGE_SCHEME, MessageView
        from linx.ui.theme import get_palette
        from test_lzw_image import make_dib, make_lzw

        dib = make_dib(20, 10)
        path = os.path.join(self.tmp.name, "老记录-飞秋压缩.img")
        with open(path, "wb") as fh:
            fh.write(make_lzw(dib, list(dib)))

        # 前提：直接按路径 load 是失败的，必须走兜底才显示得出来
        self.assertTrue(QImage(path).isNull(), "用例前提：.img 后缀应认不出")

        view = MessageView(get_palette("steel"), self_name="我")
        msg = Message(
            uid="img-lzw",
            peer_ip="192.168.1.98",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[Attachment(file_id=1, name="老记录.img", size=10, local_path=path)],
        )
        view.append_message(msg, "对方")

        resource = view.document().resource(
            QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + "img-lzw")
        )
        self.assertIsInstance(resource, QImage)
        self.assertFalse(resource.isNull())
        self.assertEqual((resource.width(), resource.height()), (20, 10))
        view.deleteLater()

    def test_message_view_falls_back_to_link_when_image_undecodable(self) -> None:
        """图真解不出来时要退化成文件链接，**不能一片空白**（§2.41）。

        这是那次"已收齐、可是没有图"最后一个坑：``_register_image`` 的两个
        ``return`` 都是静默的，界面和日志都没有任何线索。
        """
        import time

        from linx.model.message import Direction, Message, MessageKind, MessageState
        from linx.protocol.attachment import Attachment
        from linx.ui.message_view import MessageView
        from linx.ui.theme import get_palette

        path = os.path.join(self.tmp.name, "坏图.img")
        with open(path, "wb") as fh:
            fh.write(b"not an image at all")

        view = MessageView(get_palette("steel"), self_name="我")
        msg = Message(
            uid="img-broken",
            peer_ip="192.168.1.98",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            timestamp=time.time(),
            attachments=[Attachment(file_id=1, name="坏图.img", size=10, local_path=path)],
        )
        view.append_message(msg, "对方")
        markup = view.document().toHtml()
        self.assertIn("图片格式无法显示", markup)
        self.assertNotIn("<img", markup, "挂不上位图就不要画 <img>")
        self.assertNotIn("双击图片可查看", markup, "图没显示出来，提示语是误导")
        view.deleteLater()

    def test_send_image_rejects_non_image(self) -> None:
        """``send_image`` 只收**真的存在**的**图片**文件。"""
        png = os.path.join(self.tmp.name, "能发.png")
        from PySide6.QtGui import QImage

        self.assertTrue(QImage(8, 8, QImage.Format_RGB32).save(png, "PNG"))
        txt = os.path.join(self.tmp.name, "不能发.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write("hi")

        with self.assertRaises(ValueError):
            self.app.send_image("192.168.1.99", os.path.join(self.tmp.name, "不存在.png"))
        with self.assertRaises(ValueError):
            self.app.send_image("192.168.1.99", txt)

    def test_send_image_happy_path(self) -> None:
        """``send_image`` 的**正常路径**：离线造 IMAGE 消息；在线走两种通道。

        这条用例是**补回来**的，不是锦上添花。此前 ``engine.send_image`` 里写成
        ``att, _ = describe_local_path(path)``，而 ``describe_local_path`` 返回的是
        **单个** ``Attachment``（见 ``linx/protocol/attachment.py``）—— 于是
        **每一次**发图都抛 ``TypeError: cannot unpack non-iterable Attachment object``，
        截图发送、图片表情、命令行 ``image=`` 三条路一起失效。

        更值得记的是**为什么 400+ 用例全绿还没抓到**：已有用例只覆盖了它**上面**
        那两个 ``raise ValueError``（路径不存在 / 不是图片），正常路径一次都没走过。
        所以这里刻意每条分支都走一遍 —— 判据是"真的拿到了 IMAGE 消息"，
        而不是"抛了预期的异常"。

        在线时有**两条**通道，都要钉住（README §2.25）：

        1. **首选内嵌**：转成 JPEG，走 ``SENDIMAGE 0xC0`` 分块，**没有** TCP 传输
           任务 —— 只有这样真机飞秋才会把图画在聊天框里；
        2. **兜底文件通道**：转不出 JPEG 时才走，会建 OUT 传输任务。
        """
        from unittest import mock

        from PySide6.QtGui import QImage

        from linx.core.imaging import encode_jpeg
        from linx.model.message import Direction, MessageKind, MessageState, TransferState
        from linx.model.peer import Peer

        png = os.path.join(self.tmp.name, "能发.png")
        self.assertTrue(QImage(8, 8, QImage.Format_RGB32).save(png, "PNG"))
        ip = "192.168.77.7"

        # ① 对方**离线**：仍要产出一条 IMAGE 消息（带附件），但不建传输任务
        msg, tasks = self.app.send_image(ip, png)
        self.assertEqual(msg.kind, MessageKind.IMAGE)
        self.assertEqual(msg.text, "")
        self.assertEqual(msg.state, MessageState.FAILED)
        self.assertEqual([a.name for a in msg.attachments], ["能发.png"])
        self.assertEqual(tasks, [])

        # ② 对方**在线**：走内嵌通道 —— 附件名已被转成 .jpg、没有传输任务
        self.app.engine.service.peers[ip] = Peer(ip=ip, name="对端", host="PEERHOST")
        msg2, tasks2 = self.app.send_image(ip, png)
        self.assertEqual(msg2.kind, MessageKind.IMAGE)
        self.assertEqual([a.name for a in msg2.attachments], ["能发.jpg"])
        self.assertEqual(msg2.attachments[0].size, len(encode_jpeg(png)))
        self.assertEqual(tasks2, [])

        # ③ 对方在线但**转不出 JPEG**：退回文件通道，建一条 OUT / PENDING 任务
        with mock.patch("linx.core.imaging.encode_jpeg", return_value=None):
            msg3, tasks3 = self.app.send_image(ip, png)
        self.assertEqual(msg3.kind, MessageKind.IMAGE)
        self.assertEqual(msg3.text, "")
        self.assertEqual([a.name for a in msg3.attachments], ["能发.png"])
        self.assertEqual(len(tasks3), 1)
        self.assertEqual(tasks3[0].direction, Direction.OUT)
        self.assertEqual(tasks3[0].state, TransferState.PENDING)
        self.assertEqual(tasks3[0].attachment.name, "能发.png")
        self.assertEqual(tasks3[0].local_path, png)

    def test_outgoing_message_shows_in_own_chat_view(self) -> None:
        """自己发出的消息必须**出现在自己的消息区**里（文本 / 图片都一样）。

        曾经完全看不见，根因是一条**被丢掉的返回值**：

        * ``LinxApp._emit_message`` 把 ``OUT`` 方向的消息发到 ``messageUpdated``
          信号（那是给"送达回执 / 发送失败"用的状态通道），只有 ``IN`` 才走
          ``messageReceived``；
        * ``ChatWindow.update_message`` 调 ``MessageView.update_message`` 后
          **不看返回值**。而后者在文档里找不到这条消息时返回 ``False``，
          它的 docstring 明写"调用方应当改为追加" —— 约定写着，实现没照做。

        于是**新发出**的消息在文档里不存在 ⇒ 返回 False ⇒ 什么都不做 ⇒ 静默消失。
        症状极具误导性：对方发来的看得见、自己发的看不见，很容易被当成
        "没发出去"。同一个 bug 也吃掉截图和图片表情（它们的消息方向同样是 OUT）。
        """
        from linx.model.peer import Peer

        ip = "192.168.1.94"
        self.app.engine.service.peers[ip] = Peer(ip=ip, name="对端", host="PEERHOST")
        win = self.window.open_chat(ip, focus=False)

        sent = self.app.send_text(ip, "自己发的话必须自己看得见")
        self.assertIsNotNone(sent)

        text = win.message_view.toPlainText()
        self.assertIn(
            "自己发的话必须自己看得见", text,
            "自己发出的消息没有渲染到消息区",
        )
        win.close()

    def test_send_button_has_dropdown(self) -> None:
        """原版「发送(S)」是带下拉的 split button。"""
        win = self.window.open_chat("192.168.1.96", focus=False)
        self.assertTrue(win.send_btn.menu() is not None)
        win.close()

    # ------------------------------------------------------------------
    # §四 第一批 #47 转发最近接收到的消息
    # ------------------------------------------------------------------

    def test_forward_menu_item_exists(self) -> None:
        """原版 V2.1：入口在**发送按钮的下拉**里，文案是"转发最近接收到的消息"。"""
        win = self.window.open_chat("192.168.1.94", focus=False)
        texts = [a.text() for a in win.send_menu.actions()]
        self.assertIn("转发最近接收到的消息", texts)
        win.close()

    def test_forward_recent_text(self) -> None:
        from linx.model.message import Direction, Message, MessageKind

        win = self.window.open_chat("192.168.1.93", focus=False)
        sent: list = []
        win.sendText.connect(lambda ip, text: sent.append((ip, text)))
        win.sendFiles.connect(lambda ip, paths, text: sent.append((ip, tuple(paths), text)))

        # 一条都没收到过 → 只提示，不发
        win._forward_recent()  # noqa: SLF001
        self.assertEqual(sent, [])

        conv = self.app.conversation("192.168.1.93")
        conv.messages.append(
            Message(
                peer_ip="192.168.1.93",
                text="刚收到的这句话",
                direction=Direction.IN,
                kind=MessageKind.TEXT,
            )
        )
        win._forward_recent()  # noqa: SLF001
        self.assertEqual(sent, [("192.168.1.93", "刚收到的这句话")])

        # 自己**发出**的消息不算"最近接收到的"
        conv.messages.append(
            Message(
                peer_ip="192.168.1.93",
                text="这是我发的",
                direction=Direction.OUT,
                kind=MessageKind.TEXT,
            )
        )
        sent.clear()
        win._forward_recent()  # noqa: SLF001
        self.assertEqual(sent, [("192.168.1.93", "刚收到的这句话")])
        win.close()

    def test_forward_recent_file(self) -> None:
        """原版 V2.2："转发消息时可以转发**最近接收到的文件**"。"""
        from linx.model.message import Direction, Message, MessageKind
        from linx.protocol.attachment import describe_local_path

        target = os.path.join(self.tmp.name, "转发我.txt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("hello")

        win = self.window.open_chat("192.168.1.92", focus=False)
        sent: list = []
        win.sendFiles.connect(lambda ip, paths, text: sent.append((ip, tuple(paths), text)))

        att = describe_local_path(target)
        att.local_path = target
        conv = self.app.conversation("192.168.1.92")
        received = Message(
            peer_ip="192.168.1.92",
            text="给你个文件",
            direction=Direction.IN,
            kind=MessageKind.FILE,
            attachments=[att],
        )
        conv.messages.append(received)
        win._forward_recent()  # noqa: SLF001
        self.assertEqual(len(sent), 1)
        ip, paths, text = sent[0]
        self.assertEqual(ip, "192.168.1.92")
        self.assertEqual(paths, (target,))
        self.assertEqual(text, "给你个文件")

        # 附件不在本地（还没接收）→ 不能静默假装转发成功。
        # ⚠️ 要改**手里这条消息对象**，不能改 ``conv.messages[-1]`` ——
        # 上面那次转发已经把一条 OUT 消息追加到了会话末尾。
        received.attachments[0].local_path = target + ".不存在"
        sent.clear()
        win._forward_recent()  # noqa: SLF001
        self.assertEqual(sent, [])
        win.close()


@unittest.skipUnless(HAS_QT, "需要 PySide6")
class TestScreenshotOverlay(unittest.TestCase):
    """§四 第一批 #43：截图的「自动识别窗口 + Shift 微调 + 双击确定」。

    这是**行为**用例 —— 照着原版帮助/官网教程的句子逐条验：

    * "按下鼠标左键不放选择截取范围" → 拖动出区域
    * "松开鼠标左键确定截取范围"     → 松手后区域**留着**（不再直接出图）
    * "只要在窗口区域内点击下即可"   → 单击命中自动识别到的窗口
    * "用鼠标左键或 shift 加方向键调整截取范围的大小和位置"
    * "截取范围内双击鼠标左键保存图像，结束操作"
    * "按ESC键或鼠标右键退出"

    遮罩抓的是整屏位图，离屏环境下 ``grabWindow(0)`` 会给一张同尺寸的
    **空白**图 —— 只有尺寸有意义，所以下面只断言尺寸/坐标，不断言像素。
    """

    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls.qapp = QApplication.instance() or QApplication([])

    @staticmethod
    def _mouse(kind, x, y, button=Qt.LeftButton, modifiers=Qt.NoModifier):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QMouseEvent

        types = {
            "press": QEvent.MouseButtonPress,
            "move": QEvent.MouseMove,
            "release": QEvent.MouseButtonRelease,
            "dblclick": QEvent.MouseButtonDblClick,
        }
        point = QPointF(x, y)
        return QMouseEvent(
            types[kind], point, point, point, button, button, modifiers
        )

    @staticmethod
    def _key(key, modifiers=Qt.NoModifier):
        from PySide6.QtGui import QKeyEvent

        return QKeyEvent(QEvent.KeyPress, key, modifiers)

    def setUp(self) -> None:
        from linx.ui.screenshot import ScreenshotOverlay

        self.overlay = ScreenshotOverlay()
        # 离屏平台的抓屏结果是空白，不影响尺寸语义；显式钉成 1.0
        # 免得测试机的缩放把断言搅乱。
        self.overlay._dpr = 1.0  # noqa: SLF001
        self.captured: list = []
        self.overlay.captured.connect(self.captured.append)

    def tearDown(self) -> None:
        try:
            self.overlay.close()
        except RuntimeError:  # 确认截图后 WA_DeleteOnClose 已经把它回收了
            pass

    def _drag(self, x1, y1, x2, y2) -> None:
        self.overlay.mousePressEvent(self._mouse("press", x1, y1))
        self.overlay.mouseMoveEvent(self._mouse("move", x2, y2))
        self.overlay.mouseReleaseEvent(self._mouse("release", x2, y2))

    # ------------------------------------------------------------------

    def test_drag_keeps_region_and_does_not_capture(self) -> None:
        """松开鼠标只是"确定截取范围"，**不出图** —— 出图要靠双击/回车。"""
        self._drag(100, 120, 300, 260)
        region = self.overlay.region()
        self.assertIsNotNone(region)
        self.assertEqual((region.x(), region.y()), (100, 120))
        self.assertEqual((region.width(), region.height()), (201, 141))
        self.assertEqual(self.captured, [])

    def test_tiny_drag_is_discarded(self) -> None:
        """抖一下手不该留下一个细条状的框，但真正的框要留住。"""
        self._drag(50, 50, 56, 52)  # 7×3：算"拖动"了，可高度太小
        self.assertIsNone(self.overlay.region())
        self._drag(50, 50, 60, 60)  # 11×11
        self.assertIsNotNone(self.overlay.region())

    def test_click_picks_auto_detected_window(self) -> None:
        """原版："对于当前显示高亮的窗口，只要在窗口区域内点击下即可"。"""

        self.overlay._auto = QRect(40, 60, 320, 240)  # noqa: SLF001
        self.overlay.mousePressEvent(self._mouse("press", 200, 180))
        self.overlay.mouseReleaseEvent(self._mouse("release", 200, 180))
        self.assertEqual(self.overlay.region(), QRect(40, 60, 320, 240))
        self.assertEqual(self.captured, [])

    def test_click_without_window_does_nothing(self) -> None:
        """没有任何高亮窗口时，空点一下不该凭空造出选区。"""
        self.overlay._auto = None  # noqa: SLF001
        self.overlay.mousePressEvent(self._mouse("press", 200, 180))
        self.overlay.mouseReleaseEvent(self._mouse("release", 200, 180))
        self.assertIsNone(self.overlay.region())

    def test_auto_window_tracking_never_raises(self) -> None:
        """无头环境下「自动识别窗口」拿不到窗口，但**绝不能抛异常** ——
        这条路径每次鼠标移动都会走。"""
        from linx.ui.screenshot import desktop_window_rect

        found = desktop_window_rect(self.overlay.mapToGlobal(QPoint(400, 300)))
        self.assertTrue(found is None or found.width() > 0)
        self.overlay.mouseMoveEvent(self._mouse("move", 400, 300))
        self.assertTrue(
            self.overlay.auto_rect() is None or self.overlay.auto_rect().width() > 0
        )

    def test_region_clears_auto_highlight(self) -> None:
        """区域已定就不再跟踪高亮 —— 否则鼠标一动高亮框乱跳，很晃眼。"""

        self.overlay._auto = QRect(10, 10, 100, 100)  # noqa: SLF001
        self.overlay.set_region(QRect(200, 200, 120, 90))
        self.overlay.mouseMoveEvent(self._mouse("move", 400, 300))
        self.assertIsNone(self.overlay.auto_rect())

    def test_arrows_move_and_shift_arrows_resize(self) -> None:
        """原版："用鼠标左键或 shift 加方向键调整截取范围的大小和位置"。"""

        self.overlay.set_region(QRect(100, 100, 80, 60))
        self.overlay.keyPressEvent(self._key(Qt.Key_Right))
        self.assertEqual(self.overlay.region(), QRect(101, 100, 80, 60))
        self.overlay.keyPressEvent(self._key(Qt.Key_Down))
        self.assertEqual(self.overlay.region(), QRect(101, 101, 80, 60))
        # Shift 只改**大小**，左上角钉住
        self.overlay.keyPressEvent(self._key(Qt.Key_Right, Qt.ShiftModifier))
        self.assertEqual(self.overlay.region(), QRect(101, 101, 81, 60))
        self.overlay.keyPressEvent(self._key(Qt.Key_Left, Qt.ShiftModifier))
        self.assertEqual(self.overlay.region(), QRect(101, 101, 80, 60))

    def test_region_never_leaves_the_screen(self) -> None:
        """微调、拖动都不能把选区推出屏幕（出图时会裁出空白边）。"""

        self.overlay.set_region(QRect(5, 5, 50, 40))
        for _ in range(20):
            self.overlay.keyPressEvent(self._key(Qt.Key_Left))
            self.overlay.keyPressEvent(self._key(Qt.Key_Up))
        self.assertEqual(self.overlay.region().topLeft(), self.overlay.rect().topLeft())
        for _ in range(50):
            self.overlay.keyPressEvent(self._key(Qt.Key_Left, Qt.ShiftModifier))
            self.overlay.keyPressEvent(self._key(Qt.Key_Up, Qt.ShiftModifier))
        region = self.overlay.region()
        self.assertGreaterEqual(region.width(), 1)
        self.assertGreaterEqual(region.height(), 1)

    def test_double_click_inside_captures_that_region(self) -> None:
        """原版："截取范围内双击鼠标左键保存图像，结束操作"。"""

        self.overlay.set_region(QRect(60, 80, 120, 90))
        self.overlay.mouseDoubleClickEvent(self._mouse("dblclick", 100, 120))
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self.captured[0].size().toTuple(), (120, 90))

    def test_double_click_outside_does_not_capture(self) -> None:

        self.overlay.set_region(QRect(60, 80, 120, 90))
        self.overlay.mouseDoubleClickEvent(self._mouse("dblclick", 400, 400))
        self.assertEqual(self.captured, [])

    def test_enter_captures_full_screen_without_region(self) -> None:
        """没框选就回车 = 整屏（老行为，别弄丢）。"""
        self.overlay.keyPressEvent(self._key(Qt.Key_Return))
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(
            self.captured[0].size().toTuple(),
            (self.overlay.width(), self.overlay.height()),
        )

    def test_drag_inside_region_moves_it(self) -> None:
        """原版："用**鼠标左键**…调整截取范围的大小和位置" —— 里面拖 = 挪位置。"""

        self.overlay.set_region(QRect(100, 100, 100, 80))
        self.overlay.mousePressEvent(self._mouse("press", 150, 140))
        self.overlay.mouseMoveEvent(self._mouse("move", 180, 170))
        self.overlay.mouseReleaseEvent(self._mouse("release", 180, 170))
        self.assertEqual(self.overlay.region(), QRect(130, 130, 100, 80))

    def test_drag_on_border_resizes(self) -> None:
        """同一句的另一半 —— 抓边拖 = 改大小。"""

        self.overlay.set_region(QRect(100, 100, 100, 80))
        self.overlay.mousePressEvent(self._mouse("press", 199, 140))  # 右边
        self.overlay.mouseMoveEvent(self._mouse("move", 260, 140))
        self.overlay.mouseReleaseEvent(self._mouse("release", 260, 140))
        self.assertEqual(self.overlay.region(), QRect(100, 100, 161, 80))

    def test_right_click_cancels(self) -> None:
        """原版："按ESC键或鼠标右键退出"。"""
        cancelled: list = []
        self.overlay.cancelled.connect(lambda: cancelled.append(True))
        self.overlay.mousePressEvent(self._mouse("press", 100, 100, Qt.RightButton))
        self.assertEqual(cancelled, [True])
        self.assertEqual(self.captured, [])

    def test_escape_cancels(self) -> None:
        cancelled: list = []
        self.overlay.cancelled.connect(lambda: cancelled.append(True))
        self.overlay.keyPressEvent(self._key(Qt.Key_Escape))
        self.assertEqual(cancelled, [True])

    def test_plain_movement_keys_do_nothing_without_region(self) -> None:
        """还没选区时按方向键不该崩、也不该造出一个框。"""
        self.assertTrue(self.overlay.nudge(1, 0) is False)
        self.assertTrue(self.overlay.grow(1, 1) is False)
        self.overlay.keyPressEvent(self._key(Qt.Key_Right))
        self.assertIsNone(self.overlay.region())


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过界面测试")
class TestSettingsPersistence(unittest.TestCase):
    """命令行接口用完不能把"临时覆盖"写进正式配置。

    真实事故（2026-10-17）：冒烟测试习惯写

        LinX.exe userxml:... --port 32999 --linger 2

    而 ``LinxApp.stop()`` 会 ``settings_manager.flush()`` 把内存里的**全部**字段
    落盘 —— 于是这一次冒烟把用户的 ``settings.json`` 永久改成 ``port: 32999``。
    下次图形界面起来监听 32999，而飞秋生态全在 2425：**在线数 0、一个用户都发现
    不了，界面上却没有任何线索指向端口**。用户看到的就是"改得更垃圾了"。

    判据必须是"文件里的值没变"，不是"函数没抛异常" —— 这个 bug 当年没抛任何异常。
    """

    def setUp(self) -> None:
        from PySide6.QtWidgets import QApplication

        self.qapp = QApplication.instance() or QApplication([])
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self._saved_env = {
            k: os.environ.get(k) for k in ("APPDATA", "LOCALAPPDATA")
        }
        os.environ["APPDATA"] = os.path.join(self.tmp.name, "config")
        os.environ["LOCALAPPDATA"] = os.path.join(self.tmp.name, "data")
        for key in ("APPDATA", "LOCALAPPDATA"):
            os.makedirs(os.environ[key], exist_ok=True)
        for key, value in self._saved_env.items():
            if value is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, value)

        from linx.core.application import LinxApp

        self.app = LinxApp()

        def _cleanup() -> None:
            try:  # 用例里可能已经 shutdown 过，再关一次不该炸
                self.app.shutdown(persist_settings=False)
            except Exception:  # noqa: BLE001
                pass

        self.addCleanup(_cleanup)
        self.settings_path = self.app.settings_manager.path
        self.assertFalse(
            os.path.exists(self.settings_path),
            "夹具前提：临时目录里不该已经有配置文件",
        )

    def _persisted_port(self):
        """直接读**磁盘上的** JSON，绕过内存里的 Settings。"""
        import json

        if not os.path.exists(self.settings_path):
            return None
        with open(self.settings_path, encoding="utf-8") as fh:
            return json.load(fh).get("port")

    def test_cli_override_is_not_persisted(self) -> None:
        """``--port`` 只在这一次运行里生效，退出后配置文件不该被创建/改写。"""
        self.app.settings.port = 32999
        self.app.shutdown(persist_settings=False)
        self.assertIsNone(
            self._persisted_port(),
            "persist_settings=False 时不该落盘（否则 --port 会污染正式配置）",
        )

    def test_normal_shutdown_does_persist(self) -> None:
        """反向守卫：图形界面正常退出**必须**落盘（别把上面那条修过头）。"""
        self.app.settings.port = 32999
        self.app.shutdown()
        self.assertEqual(self._persisted_port(), 32999)


if __name__ == "__main__":
    unittest.main(verbosity=2)
