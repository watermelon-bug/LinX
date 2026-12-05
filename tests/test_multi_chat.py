"""「与多人对话」（群发）窗 + 「(多人发送)」标记（§2.143 / §2.144）。

**用户 2026-11-20 两条原话**：

    > 点击主界面的多人对话应该弹出原版的这种和多人对话的框，也就是群发消息
    > 或者文件…… 而不是像现在这样弹出一个空群聊的界面。

    > 原版发送群聊后，原版用户收到的消息后面有个（多人发送），复刻版没有。

两件事其实是同一条链的两端：

  * 窗：原版那颗按钮开的是**群发窗**（``与多人对话中---(在线人数: N)``），
    1.6.0~1.9.4 我们开的是群聊窗 —— 语义完全不同；
  * 标：群发时报文要置 ``MULTICASTOPT (0x800)``，收端据此在消息头后面补
    `` (多人发送)``（``feiq.exe`` 渲染侧反汇编：``and ecx, 0x800`` →
    ``push "(多人发送)"``）。

全部离屏跑，不需要真网络（发送口用 ``unittest.mock`` 拦下来看参数）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QHeaderView  # noqa: E402

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model.message import Direction, Message, MessageKind, MessageState  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol.constants import Command, Option  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import SCHEMA_VERSION, History  # noqa: E402
from linx.ui import multi_chat as mc  # noqa: E402
from linx.ui import message_view as mv  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_A = "172.28.88.11"
PEER_B = "172.28.88.22"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeApp(QObject):
    """群发窗要的那几个钩子。真的在线/发送还是走 ``LinxEngine``。"""

    peersChanged = Signal()
    messageReceived = Signal(object)

    def __init__(self, engine: LinxEngine, settings: Settings) -> None:
        super().__init__()
        self.engine = engine
        self.settings = settings
        self.images: list[tuple[str, str]] = []

    def send_image(self, peer_ip, path):
        self.images.append((peer_ip, path))
        return None


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.settings = Settings(user_name="Alice", port=2425)
        self.settings.download_dir = self.tmp.name
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.engine = LinxEngine(
            self.settings,
            history=self.history,
            host_name="host-a",
            callbacks=EngineCallbacks(),
        )
        self.app = _FakeApp(self.engine, self.settings)
        self._add_peer(PEER_A, "PC", "DESKTOP-ROJ12", "PC", "PC")
        self._add_peer(PEER_B, "虚拟w10", "DESKTOP-SG7", "haha", "")

    def tearDown(self) -> None:
        try:
            self.engine.stop()
        except Exception:                       # noqa: BLE001 - 没 start 过也算正常
            pass
        self.tmp.cleanup()

    def _add_peer(self, ip: str, name: str, host: str, login: str, group: str) -> None:
        self.engine.service.peers[ip] = Peer(
            ip=ip, name=name, host=host, login_name=login, group=group
        )

    def _window(self) -> mc.MultiChatWindow:
        win = mc.MultiChatWindow(self.app, palette=get_palette("fluent"))
        self.addCleanup(self._safe_delete, win)
        return win

    @staticmethod
    def _safe_delete(win) -> None:
        try:
            win.deleteLater()
        except RuntimeError:
            pass

    # ---- 夹具：把"真的发出去"拦下来 ----

    def _spy_send(self, win: mc.MultiChatWindow):
        """把 engine 的三个发送口换成记录器，返回 (calls, 上下文管理器)。"""
        calls: list[tuple] = []

        def fake_text(ip, text, **kw):
            calls.append(("text", ip, text, kw.get("multicast", False)))
            return Message(peer_ip=ip, text=text, direction=Direction.OUT)

        def fake_files(ip, paths, text="", **kw):
            calls.append(("files", ip, list(paths), kw.get("multicast", False)))
            return Message(peer_ip=ip, direction=Direction.OUT), []

        return calls, (
            patch.object(self.engine, "send_text", fake_text),
            patch.object(self.engine, "send_files", fake_files),
        )


# ======================================================================
# 一、右键菜单（原版 13 项 + 5 条分隔线）
# ======================================================================


class TestContextMenu(_Base):
    """菜单本身就是"和原版一不一样"的判据 —— 逐字比对项的文本与顺序。"""

    def _menu(self, **kwargs):
        return mc.build_multi_menu(None, **kwargs)

    def test_entries_are_the_original_thirteen_in_order(self) -> None:
        menu = self._menu()
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(texts, list(mc.MULTI_MENU_ENTRIES))
        self.assertEqual(len(texts), 13)

    def test_separators_land_in_the_original_slots(self) -> None:
        menu = self._menu()
        slots = [i for i, a in enumerate(menu.actions()) if a.isSeparator()]
        # 分隔线插在 MULTI_MENU_ENTRIES 的第 3/5/7/9/12 项**之前**；
        # 换算成 actions() 的绝对下标就是 3/6/9/12/16。
        self.assertEqual(slots, [3, 6, 9, 12, 16])

    def test_lock_items_are_greyed_out_without_selection(self) -> None:
        menu = self._menu(has_selection=False)
        actions = [a for a in menu.actions() if not a.isSeparator()]
        for index in (3, 4, 5, 6):
            self.assertFalse(actions[index].isEnabled(), actions[index].text())
        self.assertTrue(actions[0].isEnabled())

    def test_state_items_reflect_current_mode(self) -> None:
        menu = self._menu(large_icons=True, watch_downloads=True)
        actions = [a for a in menu.actions() if not a.isSeparator()]
        self.assertTrue(actions[7].isChecked())    # 显示大图标
        self.assertFalse(actions[8].isChecked())   # 显示小图标
        self.assertTrue(actions[9].isChecked())    # 文件下载监视

    def test_each_item_reports_its_own_index(self) -> None:
        """★ 循环变量绑定坑：不 `i=index` 绑会让 13 项全指向最后一个。"""
        seen: list[int] = []
        menu = mc.build_multi_menu(None, on_action=seen.append)
        for action in menu.actions():
            if action.isSeparator():
                continue
            action.trigger()
        self.assertEqual(seen, list(range(13)))


# ======================================================================
# 二、窗口形态（尺寸 / 列 / 计数 / 标题）
# ======================================================================


class TestWindowShape(_Base):
    def test_title_carries_the_online_count(self) -> None:
        """★ 在线人数**把自己也算一个**（§2.148：原版 2 行数据 → 在线人数: 2）。"""
        win = self._window()
        self.assertEqual(self.windowTitle(win), "与多人对话中---(在线人数: 3)")
        self.assertEqual(win.online_label.text(), "在线人数: 3")

    @staticmethod
    def windowTitle(win) -> str:
        return win.windowTitle()

    def test_table_has_the_original_six_columns(self) -> None:
        """原版表头逐字六个词（§2.148 最大化截图量法）。"""
        win = self._window()
        headers = [
            win.table.horizontalHeaderItem(i).text()
            for i in range(win.table.columnCount())
        ]
        self.assertEqual(
            headers, ["用户名", "主机", "登录名", "组名", "自定义组名", "IP地址"]
        )

    def test_column_widths_match_the_original_grid_lines(self) -> None:
        """原版竖线 x=2/102/202/302/452/602/702 ⇒ 100/100/100/150/150/100。"""
        win = self._window()
        widths = [win.table.columnWidth(i) for i in range(6)]
        self.assertEqual(widths, [100, 100, 100, 150, 150, 100])

    def test_self_row_is_listed_first_and_selectable(self) -> None:
        """用户："看不见自己" + 1.9.37 `多人对话要允许选中自己`（§2.181）。

        本机行**可以选中**，而且 1.9.60（§2.214）起**也是收件人**：
        原版「与多人对话」勾自己照样能发，``engine`` 会把 ``is_self`` 引到
        本地回显（``_self_echo``），不再是一条"对方不在线"的假失败。
        """
        win = self._window()
        self.assertEqual(win.table.rowCount(), 3)
        first = [win.table.item(0, c).text() for c in range(6)]
        self.assertEqual(first[0], self.settings.display_name)
        self.assertEqual(first[2], self.settings.login_name)
        self.assertEqual(first[3], self.settings.group)
        self.assertIsNone(win._peers[0])                     # noqa: SLF001
        self.assertTrue(win.table.item(0, 0).flags() & Qt.ItemIsSelectable)
        # 全选：三行都算人头（自己 + 两个对端）
        win.table.selectAll()
        self.assertTrue(win._self_selected())                # noqa: SLF001
        self.assertEqual(len(win._selected_ips()), 3)        # noqa: SLF001
        self.assertIn(win._self_ip(), win._selected_ips())   # noqa: SLF001

    def test_selecting_only_self_sends_to_self(self) -> None:
        """★★ 1.9.60（§2.214）：只选本机点发送 ⇒ **发得出去**（本地回显）。

        用户：「与多人对话发送的文字消息和图片无法发送给自己，原版是可以发给
        自己的。」改法就是 :meth:`_selected_ips` 不再跳过第 0 行。
        """
        win = self._window()
        win.table.selectRow(0)
        self.assertTrue(win._self_selected())                # noqa: SLF001
        win.input.setPlainText("hi")
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            self.assertTrue(win._on_send())
        self.assertEqual({c[1] for c in calls}, {win._self_ip()})   # noqa: SLF001
        self.assertEqual(win.input.toPlainText(), "", "发出去后输入框要清空")

    def test_self_is_included_along_with_others(self) -> None:
        """★★ 1.9.60（§2.214）：本机也在选中集里 ⇒ 三个都发（含本机）。"""
        win = self._window()
        # ★ 用 selectAll 而不是两次 selectRow：``selectRow`` 会**先清空**选中集，
        #   连着调两次只剩最后一行（第一版判据就是这么写错的）。
        win.table.selectAll()
        win.input.setPlainText("hello")
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            self.assertTrue(win._on_send())
        self.assertEqual(
            {c[1] for c in calls},
            {PEER_A, PEER_B, win._self_ip()},             # noqa: SLF001
            "自己没被算进收件人",
        )

    def test_self_ip_matches_the_engine(self) -> None:
        """★★ 1.9.61（§2.215）：本机 IP 必须是**同一个**键，否则"发给自己没收到"。

        以前 multi_chat 用 `_ip_rank`、主界面 `self_peer()` 用"第一个非回环网卡"，
        挑出来的 IP 可能不同 ⇒ 消息落在 A 会话、"自己"聊天窗监听 B。
        """
        win = self._window()
        self.assertEqual(win._self_ip(), self.app.engine.self_ip())

    def test_self_row_picks_a_real_lan_address_not_apipa(self) -> None:
        """★ 实测这台机器 8 个地址里按字符串排序第一个是 ``169.254.x``（APIPA），
        直接用它当"我的 IP"用户一眼就看出不对。"""
        win = self._window()
        self.engine.service._local_ips = {          # noqa: SLF001
            "127.0.0.1",
            "169.254.107.164",
            "192.168.1.17",
            "172.19.112.1",
        }
        win.reload()
        self.assertEqual(win.table.item(0, 5).text(), "172.19.112.1")

    def test_ip_rank_order(self) -> None:
        """纯函数判据：内网段 < 其它 < APIPA < 回环。"""
        ranked = sorted(
            ["127.0.0.1", "169.254.1.2", "8.8.8.8", "10.1.2.3", "192.168.0.9"],
            key=mc._ip_rank,                                  # noqa: SLF001
        )
        self.assertEqual(
            ranked, ["10.1.2.3", "192.168.0.9", "8.8.8.8", "169.254.1.2", "127.0.0.1"]
        )

    def test_rows_show_the_six_fields_of_each_online_peer(self) -> None:
        win = self._window()
        self.settings.local_groups = {PEER_A: "甲方机房"}
        win.reload()
        # 排序按显示名：PC 在 虚拟w10 之前；两行都排在"自己"后面。
        rows = {
            win.table.item(r, 0).text(): [
                win.table.item(r, c).text() for c in range(6)
            ]
            for r in range(win.table.rowCount())
        }
        self.assertEqual(rows["PC"], ["PC", "DESKTOP-ROJ12", "PC", "PC", "甲方机房", PEER_A])
        self.assertEqual(rows["虚拟w10"], ["虚拟w10", "DESKTOP-SG7", "haha", "", "", PEER_B])

    def test_columns_stay_fixed_and_the_scrollbar_is_always_on(self) -> None:
        """★ §2.148：原版是"六列定宽 + 常显横向滚动条"，**不是**末列撑满。"""
        win = self._window()
        header = win.table.horizontalHeader()
        for column in range(6):
            self.assertEqual(
                header.sectionResizeMode(column), QHeaderView.Interactive, column
            )
        self.assertFalse(header.stretchLastSection())
        self.assertEqual(
            win.table.horizontalScrollBarPolicy(), Qt.ScrollBarAlwaysOn
        )

    def test_row_height_and_header_height_are_forced_down(self) -> None:
        """17px 行高 / 15px 表头 —— 不放开 minimumSectionSize 就会被字体顶上去。"""
        win = self._window()
        self.assertEqual(win.table.verticalHeader().defaultSectionSize(), 17)
        self.assertEqual(win.table.horizontalHeader().height(), 15)
        self.assertEqual(win.table.verticalHeader().minimumSectionSize(), 1)

    def test_window_is_a_resizable_standard_window(self) -> None:
        """用户："没法拖动大小 / 标题栏显示不全" ⇒ 标准窗口帧 + 三颗系统按钮。"""
        win = self._window()
        flags = win.windowFlags()
        for hint in (
            Qt.WindowMinimizeButtonHint,
            Qt.WindowMaximizeButtonHint,
            Qt.WindowCloseButtonHint,
        ):
            self.assertTrue(flags & hint, hint)
        self.assertEqual(flags & Qt.WindowType_Mask, Qt.Window)
        # 最小尺寸放开到能拖，且小于默认尺寸（否则"看着像固定窗"）
        self.assertLessEqual(win.minimumWidth(), mc._WINDOW_SIZE[0])
        self.assertLessEqual(win.minimumHeight(), mc._WINDOW_SIZE[1])
        self.assertFalse(win.isSizeGripEnabled())

    def test_counts_start_at_zero(self) -> None:
        win = self._window()
        self.assertEqual(win.file_count_label.text(), "发送文件: 0")
        self.assertEqual(win.people_label.text(), "发送人数: 0")

    def test_people_count_follows_the_selection(self) -> None:
        win = self._window()
        win.table.selectAll()
        self.assertEqual(win.people_label.text(), "发送人数: 3")
        win.table.clearSelection()
        self.assertEqual(win.people_label.text(), "发送人数: 0")

    def test_offline_peers_are_not_listed(self) -> None:
        win = self._window()
        self.engine.service.peers.pop(PEER_A)
        win.reload()
        self.assertEqual(win.table.rowCount(), 2)            # 自己 + 剩下那个
        self.assertIn("在线人数: 2", win.windowTitle())


# ======================================================================
# 二·补、工具栏与右栏控件行（§2.148 用户逐条点名的地方）
# ======================================================================


class TestToolbarAndRightRow(_Base):
    """用户：``聊天输入区的上方的按钮都是些什么玩意？右边的发送文件是个
    标签，监视是个按钮，你做成了个啥``。"""

    def test_toolbar_is_the_same_row_as_the_normal_chat_window(self) -> None:
        """8 颗图标（截图 + 它右边那颗 ▾ 算两颗）+ 最右那颗锁。"""
        from linx.ui.chat_window import ChatWindow

        win = self._window()
        self.assertEqual(len(win._tool_buttons), 9)          # noqa: SLF001
        tips = [b.toolTip() for b in win._tool_buttons]      # noqa: SLF001
        self.assertIn("设置正文字体与字号", tips[0])
        self.assertIn("插入表情", tips[1])
        self.assertIn("截取屏幕", tips[2])
        # ★ 1.9.32（§2.175）剪刀右边那颗独立的 ▾
        self.assertIn("截图选项", tips[3])
        # ★ 1.9.37（§2.182）用户：`多人对话的添加自定义表情按钮要改为发送图片`
        self.assertIn("发送图片", tips[4])
        self.assertIn("文字颜色", tips[5])
        self.assertIn("聊天记录", tips[6])
        self.assertIn("复制", tips[7])
        self.assertIn("回车发送", tips[8])
        # 每颗都有图标（图标名写错时 icons.icon() 返回空 QIcon，不报错）
        for button in win._tool_buttons:                     # noqa: SLF001
            self.assertFalse(button.icon().isNull(), button.toolTip())
        # 与单聊窗一样是 22×22、17px 图标、objectName=editIcon（全局 QSS 管悬停）
        # ★ 只有截图右边那颗 ▾ 是 10×22 / 10px（§2.183：用户要窄一半）
        for button in win._tool_buttons:                     # noqa: SLF001
            if button is win.shot_arrow:
                self.assertEqual(button.size().width(), 10)
                self.assertEqual(button.iconSize().width(), 10)
                self.assertEqual(button.objectName(), "editIconArrow")
                continue
            self.assertEqual(button.size().width(), 22)
            self.assertEqual(button.iconSize().width(), 17)
            self.assertEqual(button.objectName(), "editIcon")
        self.assertTrue(hasattr(ChatWindow, "_build_edit_bar"))

    def test_no_home_made_extra_buttons(self) -> None:
        """上一版自己加的「加文件 / 加目录 / 立即发送」三颗必须彻底消失。"""
        win = self._window()
        tips = " ".join(b.toolTip() for b in win._tool_buttons)   # noqa: SLF001
        for gone in ("添加要发送的文件", "添加要发送的文件夹", "立即发送给选中的人"):
            self.assertNotIn(gone, tips)

    def test_fourth_button_sends_images_into_the_input(self) -> None:
        """第 4 颗 = 「发送图片」：选完**只放进输入区**（缩略图），点发送才发。"""
        from PySide6.QtGui import QImage

        win = self._window()
        button = next(b for b in win._tool_buttons if "发送图片" in b.toolTip())
        path = os.path.join(self.tmp.name, "pic.png")
        image = QImage(80, 60, QImage.Format_RGB32)
        image.fill(0xFF3366CC)
        self.assertTrue(image.save(path, "PNG"))

        with patch.object(mc.QFileDialog, "getOpenFileNames",
                          return_value=([path], "图片 (*.png)")):
            button.click()

        self.assertEqual(win._pending_images, [path])        # noqa: SLF001
        self.assertIn("\ufffc", win.input.toPlainText(),
                      "输入区没出现缩略图，用户看不到要发什么")
        self.assertEqual(self.app.images, [], "选完图就自动发出去了")

    def test_add_face_button_is_gone_but_faces_still_reachable(self) -> None:
        """「添加自定义表情」从格式条撤掉，但表情面板里的「表情管理…」还在。"""
        win = self._window()
        tips = [b.toolTip() for b in win._tool_buttons]      # noqa: SLF001
        self.assertFalse(any("添加自定义表情（作为图片" in t for t in tips), tips)
        self.assertFalse(hasattr(win, "_pick_face"))

    def test_right_row_is_a_label_plus_four_buttons(self) -> None:
        """原版：``发送文件`` 是**纯文字标签**，``监视/目录/文件/取消`` 是按钮。"""
        from PySide6.QtWidgets import QLabel, QPushButton

        win = self._window()
        self.assertIsInstance(win.send_file_label, QLabel)
        self.assertEqual(win.send_file_label.text(), "发送文件")
        # 标签不带边框 —— 原来那颗「发送文件监视」是被拼错的产物
        self.assertEqual(win.send_file_label.objectName(), "multiSendFileLabel")
        for button in (win.watch_btn, win.directory_btn, win.file_btn, win.cancel_btn):
            self.assertIsInstance(button, QPushButton)
        self.assertEqual(win.watch_btn.text(), "监视")
        self.assertEqual(win.directory_btn.text(), "目录")
        self.assertEqual(win.file_btn.text(), "文件")
        self.assertEqual(win.cancel_btn.text(), "取消")
        self.assertTrue(win.watch_btn.isCheckable())
        self.assertFalse(win.directory_btn.isCheckable())

    def test_right_row_fits_inside_the_panel_without_clipping(self) -> None:
        """177px 的右栏必须装得下 1 标签 + 4 按钮（按真实字宽复核）。"""
        from PySide6.QtGui import QFontMetrics

        win = self._window()
        win.show()
        QApplication.processEvents()
        panel = win.watch_btn.parentWidget()
        needed = win.send_file_label.width()
        width_sum = win.send_file_label.width() + sum(
            b.width() for b in (win.watch_btn, win.directory_btn,
                                win.file_btn, win.cancel_btn)
        ) + 2 * 4          # 5 个子控件之间 4 个间距
        self.assertLessEqual(
            width_sum, panel.width() - 4,
            f"右栏 {panel.width()}px 装不下 {needed}+4 颗按钮（需 {width_sum}px）",
        )
        # 每颗按钮都装得下自己的字（照抄像素宽度会切字）
        metrics = QFontMetrics(win.font())
        for button in (win.watch_btn, win.directory_btn, win.file_btn, win.cancel_btn):
            self.assertGreaterEqual(
                button.width(), metrics.horizontalAdvance(button.text()) + 3,
                f"{button.text()} 那颗按钮装不下自己的字",
            )


    def test_footer_buttons_are_the_same_size_and_not_clipped(self) -> None:
        """用户：``关闭和发送按钮显示不全，还没水平对齐``。

        两个真因：① 发送那颗 objectName 写成 ``multiSend``，皮肤里没有这条规则，
        反被通用 ``QToolButton { border: none }`` 去掉边框；② 两颗都
        ``setFixedHeight(21)``，比 ``#chatAction`` 自算的 20px 高，落进 24px 的
        底条里就被裁掉底边。
        """
        win = self._window()
        win.show()
        QApplication.processEvents()
        close_btn, send_btn = win.close_btn, win.send_btn
        # ① 两颗必须共用同一套按钮样式（皮肤里只有 #chatAction 这一条）
        self.assertEqual(close_btn.objectName(), "chatAction")
        self.assertEqual(send_btn.objectName(), "chatAction")
        # ② 同高、同顶、都装得进底条
        self.assertEqual(close_btn.height(), send_btn.height())
        self.assertEqual(close_btn.y(), send_btn.y())
        foot = close_btn.parentWidget()
        self.assertLessEqual(
            close_btn.y() + close_btn.height(), foot.height(),
            "关闭按钮超出底条高度（下边框会被裁掉）",
        )
        self.assertLessEqual(
            send_btn.y() + send_btn.height(), foot.height(),
            "发送按钮超出底条高度（下边框会被裁掉）",
        )
        # ③ 文字装得下（原版实测：关闭 50px、发送 68px）
        self.assertGreaterEqual(close_btn.width(), 50)
        self.assertGreaterEqual(send_btn.width(), 68)
        self.assertTrue(send_btn.menu() is not None)     # 下拉还在


# ======================================================================
# 三、群发行为
# ======================================================================


class TestBroadcast(_Base):
    def test_sends_to_every_selected_peer_with_the_multicast_flag(self) -> None:
        win = self._window()
        win.table.selectAll()
        win.input.setPlainText("haha")
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001

        self.assertEqual(len(calls), 3)                   # 自己 + 两个对端
        self.assertEqual(
            {c[1] for c in calls}, {PEER_A, PEER_B, win._self_ip()}  # noqa: SLF001
        )
        for call in calls:
            self.assertEqual(call[0], "text")
            self.assertEqual(call[2], "haha")
            self.assertTrue(call[3], "群发必须置 MULTICASTOPT")

    def test_input_is_cleared_after_sending(self) -> None:
        win = self._window()
        win.table.selectAll()
        win.input.setPlainText("haha")
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001
        self.assertEqual(win.input.toPlainText(), "")

    def test_nothing_selected_sends_nothing(self) -> None:
        win = self._window()
        win.input.setPlainText("haha")
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001
        self.assertEqual(calls, [])
        self.assertIn("选择", win.hint.text())

    def test_empty_input_sends_nothing(self) -> None:
        win = self._window()
        win.table.selectAll()
        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001
        self.assertEqual(calls, [])

    def test_files_ride_along_and_the_queue_is_cleared(self) -> None:
        win = self._window()
        path = os.path.join(self.tmp.name, "a.txt")
        with open(path, "w", encoding="utf-8") as fp:
            fp.write("x")
        win.add_paths([path])
        self.assertEqual(win.file_count_label.text(), "发送文件: 1")
        win.table.selectAll()

        calls, patches = self._spy_send(win)
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001

        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call[0], "files")
            self.assertEqual(call[2], [path])
            self.assertTrue(call[3])
        self.assertEqual(win._files, [])              # noqa: SLF001
        self.assertEqual(win.file_count_label.text(), "发送文件: 0")

    def test_add_paths_dedupes_and_skips_missing(self) -> None:
        win = self._window()
        path = os.path.join(self.tmp.name, "b.txt")
        with open(path, "w", encoding="utf-8") as fp:
            fp.write("x")
        self.assertEqual(win.add_paths([path, path]), 1)
        self.assertEqual(win.add_paths([os.path.join(self.tmp.name, "nope")]), 0)
        self.assertEqual(len(win._files), 1)          # noqa: SLF001

    def test_cancel_button_empties_the_queue(self) -> None:
        win = self._window()
        path = os.path.join(self.tmp.name, "c.txt")
        with open(path, "w", encoding="utf-8") as fp:
            fp.write("x")
        win.add_paths([path])
        win.cancel_btn.click()
        self.assertEqual(win._files, [])              # noqa: SLF001
        self.assertEqual(win.file_table.rowCount(), 0)


# ======================================================================
# 三·二、拖放：文件必须进「发送资料」队列（§2.188）
# ======================================================================


class TestFileDrop(_Base):
    """用户 2026-11-23：``拖放文件到多人对话要放进文件发送队列，选中发送人后
    点发送可以发出去，不是把文件路径放进消息录入区``。

    这条只测**可观测的东西**：``_files`` 里多了那条路径、输入框里没有
    ``file://``、点「发送」时 ``send_files`` 被逐人调用。别去断言"光标在哪"。
    """

    def _mime(self, path: str):
        from PySide6.QtCore import QMimeData, QUrl

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path)])
        return mime

    def _drop_on(self, widget, path: str) -> None:
        """在 widget 上走一遍 DragEnter → Drop（真发 Qt 事件，别直接调方法）。"""
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QDragEnterEvent, QDropEvent

        mime = self._mime(path)
        enter = QDragEnterEvent(
            QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
        )
        _qapp().sendEvent(widget, enter)
        self.assertTrue(enter.isAccepted(), "拖进来没有被接受")
        drop = QDropEvent(
            QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
        )
        drop.setDropAction(Qt.CopyAction)
        _qapp().sendEvent(widget, drop)

    def _make_file(self, name: str = "拖进来的报表.xlsx") -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as fp:
            fp.write(b"x" * 32)
        return path

    def test_drop_on_the_input_queues_the_file_not_the_path(self) -> None:
        win = self._window()
        win.show()
        src = self._make_file()

        self._drop_on(win.input.viewport(), src)

        self.assertEqual([os.path.normpath(p) for p in win._files],   # noqa: SLF001
                         [os.path.normpath(src)])
        self.assertNotIn("file://", win.input.toPlainText())
        self.assertNotIn(os.path.basename(src), win.input.toPlainText())
        self.assertEqual(win.file_count_label.text(), "发送文件: 1")
        self.assertEqual(win.file_table.rowCount(), 1, "右栏明细表要能看见这一条")
        self.assertEqual(win.file_icons.count(), 1, "右栏图标区要能看见这一条")
        self.assertIn("选好发送人", win.hint.text())
        win.close()

    def test_drop_on_the_input_widget_itself_also_queues(self) -> None:
        """输入框**本体**和它的 viewport 都要装过滤器（Qt 通常投给 viewport，
        但换平台/换控件后不一定），重复拖同一个文件只留一条。"""
        win = self._window()
        win.show()
        src = self._make_file("重复拖.txt")

        self._drop_on(win.input, src)
        self._drop_on(win.input.viewport(), src)

        self.assertEqual([os.path.normpath(p) for p in win._files],   # noqa: SLF001
                         [os.path.normpath(src)])
        self.assertNotIn("file://", win.input.toPlainText())
        win.close()

    def test_queued_drops_go_out_to_every_selected_person(self) -> None:
        """入队不等于发送：**选了人再点「发送」**才真的发（且逐人私聊）。"""
        win = self._window()
        win.show()
        src = self._make_file("批量发.zip")
        self._drop_on(win.input.viewport(), src)

        calls, patches = self._spy_send(win)
        self.assertEqual(calls, [], "只是入队，不该已经发出去")

        win.table.selectAll()
        with patches[0], patches[1]:
            win._on_send()                            # noqa: SLF001

        self.assertEqual([c[0] for c in calls], ["files", "files"])
        for call in calls:
            self.assertEqual(call[2], [src])
            self.assertTrue(call[3], "群发要带 multicast")
        self.assertEqual(win._files, [])              # noqa: SLF001
        self.assertEqual(win.file_count_label.text(), "发送文件: 0")
        win.close()

    def test_dropping_while_watching_transfers_switches_back_to_the_queue(self) -> None:
        """监视态下那张表显示的是传输进度 —— 加文件必须退回待发视图，否则
        用户会以为"拖了没反应"。"""
        win = self._window()
        win.show()
        win.watch_btn.setChecked(True)
        src = self._make_file("监视态拖进来.txt")

        self._drop_on(win.input.viewport(), src)

        self.assertFalse(win.watch_btn.isChecked())
        self.assertEqual(win.file_table.rowCount(), 1)
        win.close()


# ======================================================================
# 四、菜单动作：全选 / 反选 / 锁定 / 置前 / 大小图标
# ======================================================================


class TestMenuActions(_Base):
    def test_invert_selection_flips_every_row(self) -> None:
        win = self._window()
        win.table.selectRow(1)
        win.invert_selection()
        # ★ 1.9.60：本机行也参与发送 ⇒ 反选后它同样在选中集里
        self.assertEqual(
            win._selected_ips(), [win._self_ip(), PEER_B]  # noqa: SLF001
        )

    def test_lock_marks_the_peer_and_bolds_the_row(self) -> None:
        win = self._window()
        win.table.selectRow(1)
        win.set_locked(True)
        ip = win._selected_ips()[0]                       # noqa: SLF001
        self.assertIn(ip, win._locked)                    # noqa: SLF001
        self.assertTrue(self.engine.service.peers[ip].locked)
        row = [p.ip for p in win._peers if p is not None].index(ip)   # noqa: SLF001
        self.assertTrue(win.table.item(row + 1, 0).font().bold())

    def test_unlock_clears_the_flag(self) -> None:
        win = self._window()
        win.table.selectRow(1)
        win.set_locked(True)
        ip = win._peers[1].ip                            # noqa: SLF001
        win.set_locked(False)
        self.assertNotIn(ip, win._locked)                # noqa: SLF001
        self.assertFalse(self.engine.service.peers[ip].locked)

    def test_pinned_peer_moves_to_the_top(self) -> None:
        win = self._window()
        # 先把排在后面的那个置前
        win.table.selectRow(2)
        target = win._peers[2].ip                        # noqa: SLF001
        win.set_pinned(True)
        # ★ 第 0 行恒为本机，所以"置前"落在**第 1 行**（§2.148）
        self.assertEqual(win._peers[1].ip, target)       # noqa: SLF001

    def test_pin_survives_a_reload(self) -> None:
        win = self._window()
        win.table.selectRow(2)
        target = win._peers[2].ip                        # noqa: SLF001
        win.set_pinned(True)
        win.reload()
        self.assertEqual(win._peers[1].ip, target)       # noqa: SLF001
        self.assertIn(target, win._selected_ips())       # 选中也保住了

    def test_large_icons_grows_the_rows(self) -> None:
        win = self._window()
        self.assertEqual(win.table.rowHeight(0), 17)
        win.set_large_icons(True)
        self.assertTrue(win.table.rowHeight(0) > 17)
        self.assertFalse(win.table.item(0, 0).icon().isNull())
        win.set_large_icons(False)
        self.assertEqual(win.table.rowHeight(0), 17)
        self.assertTrue(win.table.item(0, 0).icon().isNull())

    def test_search_filters_the_table(self) -> None:
        win = self._window()
        with patch.object(mc.QInputDialog, "getText", return_value=("haha", True)):
            win._search()                            # noqa: SLF001
        # 自己那行不参与搜索过滤，但它恒在第 0 行 ⇒ 1 个命中 → 2 行
        self.assertEqual(win.table.rowCount(), 2)
        self.assertEqual(win.table.item(1, 2).text(), "haha")
        with patch.object(mc.QInputDialog, "getText", return_value=("", True)):
            win._search()                            # noqa: SLF001
        self.assertEqual(win.table.rowCount(), 3)


# ======================================================================
# 五、「(多人发送)」标记：协议位 / 解析 / 渲染 / 落库
# ======================================================================


class TestMulticastFlag(_Base):
    def test_send_text_sets_the_multicast_option_bit(self) -> None:
        """发送侧：``engine.send_text(..., multicast=True)`` 要把 0x800 发出去。"""
        captured: dict[str, int] = {}
        real_build = self.engine.service._build       # noqa: SLF001

        def spy(command, **kwargs):
            packet = real_build(command, **kwargs)
            captured["options"] = packet.option_flags
            return packet

        self.engine.service.peers[PEER_A] = self.engine.service.peers[PEER_A]
        with patch.object(self.engine.service, "_build", spy), patch.object(
            self.engine.service, "_send_to", lambda ip, wire: True
        ):
            self.engine.send_text(PEER_A, "haha", multicast=True)

        self.assertTrue(captured["options"] & int(Option.MULTICASTOPT))
        # 普通私聊不许带这个位
        with patch.object(self.engine.service, "_build", spy), patch.object(
            self.engine.service, "_send_to", lambda ip, wire: True
        ):
            self.engine.send_text(PEER_A, "haha")
        self.assertFalse(captured["options"] & int(Option.MULTICASTOPT))

    def test_incoming_packet_sets_multicast_on_the_message(self) -> None:
        """接收侧：带 0x800 的 SENDMSG → ``Message.multicast`` 为真。"""
        seen: list[Message] = []
        self.engine.service.on_message = seen.append
        packet = pkt.build(
            Command.SENDMSG,
            sender_name="虚拟w10",
            sender_host="DESKTOP-SG7",
            extra="haha",
            options=int(Option.MULTICASTOPT),
        )
        self.engine.service._handle_sendmsg(packet, PEER_A)   # noqa: SLF001
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].multicast)

    def test_plain_packet_stays_unmarked(self) -> None:
        seen: list[Message] = []
        self.engine.service.on_message = seen.append
        packet = pkt.build(
            Command.SENDMSG,
            sender_name="虚拟w10",
            sender_host="DESKTOP-SG7",
            extra="haha",
            options=0,
        )
        self.engine.service._handle_sendmsg(packet, PEER_A)   # noqa: SLF001
        self.assertFalse(seen[0].multicast)

    def test_head_appends_the_half_width_tag(self) -> None:
        """渲染：消息头后面补 `` (多人发送)``，**半角**括号。"""
        msg = Message(
            peer_ip=PEER_A, peer_name="虚拟w10", direction=Direction.IN,
            multicast=True, timestamp=time.mktime((2026, 11, 20, 22, 14, 29, 0, 0, -1)),
        )
        head = mv.message_head(msg, "虚拟w10")
        self.assertEqual(head, "虚拟w10 22:14:29 (多人发送)")
        self.assertTrue(head.endswith(" (多人发送)"))
        # 别顺手写成全角 —— 与 feiq.exe 里的 GBK 串逐字节一致
        self.assertNotIn("（", head)

    def test_plain_head_has_no_tag(self) -> None:
        msg = Message(
            peer_ip=PEER_A, peer_name="虚拟w10", direction=Direction.IN,
            timestamp=time.mktime((2026, 11, 20, 22, 14, 28, 0, 0, -1)),
        )
        self.assertEqual(mv.message_head(msg, "虚拟w10"), "虚拟w10 22:14:28")

    def test_flag_survives_the_database(self) -> None:
        """落库往返：不存这一列的话，关掉聊天窗再开标记就没了。"""
        msg = Message(
            peer_ip=PEER_A, text="haha", direction=Direction.IN,
            kind=MessageKind.TEXT, state=MessageState.ACKED, multicast=True,
        )
        self.history.add_message(msg)
        back = self.history.recent_messages(PEER_A, limit=10)
        self.assertEqual(len(back), 1)
        self.assertTrue(back[0].multicast)

    def test_schema_version_was_bumped(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 4)


# ======================================================================
# 六、主界面那颗按钮真的开这扇窗
# ======================================================================


class TestMainWindowWiring(_Base):
    def _shim(self, MainWindow):
        """只用 ``MainWindow`` 上这两个方法，不建整扇主窗（那太慢）。

        方法体里只碰 ``self.app`` / ``self.theme`` / ``self._multi_window``，
        所以拿一个 SimpleNamespace 顶着，再把两个方法绑上去就够了。
        """
        shim = SimpleNamespace(
            app=self.app,
            theme=SimpleNamespace(palette=get_palette("fluent")),
        )
        shim._open_multi_chat = MainWindow._open_multi_chat.__get__(shim)
        shim._on_multi_chat_closed = MainWindow._on_multi_chat_closed.__get__(shim)
        return shim

    def test_open_multi_chat_builds_a_multi_chat_window(self) -> None:
        """底排「与多人对话」→ MultiChatWindow，**不是**群聊窗（§2.143）。"""
        from linx.ui.main_window import MainWindow

        shim = self._shim(MainWindow)
        shim._open_multi_chat()                   # noqa: SLF001
        win = shim._multi_window                  # noqa: SLF001
        self.assertIsInstance(win, mc.MultiChatWindow)
        self.addCleanup(self._safe_delete, win)

        # 再点一次：复用同一个窗，不叠第二个
        shim._open_multi_chat()                   # noqa: SLF001
        self.assertIs(shim._multi_window, win)    # noqa: SLF001

    def test_closing_clears_the_reference(self) -> None:
        from linx.ui.main_window import MainWindow

        shim = self._shim(MainWindow)
        shim._open_multi_chat()                   # noqa: SLF001
        win = shim._multi_window                  # noqa: SLF001
        win.close()                               # 触发 closed → 摘引用
        self.assertIsNone(shim._multi_window)     # noqa: SLF001


if __name__ == "__main__":                        # pragma: no cover
    unittest.main()
