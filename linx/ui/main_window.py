"""主窗口。

飞秋主窗口 = 左侧好友列表 + 菜单栏 + 状态栏 + 托盘。复写版保持一致，
并把原版散落在各处的能力收拢进菜单：

  系统   刷新 / 清空列表刷新 / 增加其他网段好友 / 切换状态 / 退出
  查看   显示工具栏 / 显示状态栏 / 聊天记录 / 文件传输 / 搜索
  工具   设置 / 导出设置 / 导入设置 / 备份数据 / 还原数据 / 截图
  帮助   关于 / 协议说明 / 打开数据目录

一处必要的行为差异：原版"关闭主窗口"默认是退出程序（有提示），
复写版默认最小化到托盘（可在设置里改）。这是现代 IM 的通行做法，
而且复写版支持"对方离线排队"，退出即意味着收不到消息，默认最小化更安全。

窗口与网络完全是两件事：这个类只做装配与转发，不含任何协议逻辑。
"""

from __future__ import annotations

import html
import logging

log = logging.getLogger("linx.ui")


def _chat_window_is_open(host, key: str) -> bool:
    """``key`` 对应的聊天窗是否正开着（单聊按 IP、群聊按 ``grp:<id>``）。

    写成模块函数而不是纯方法：单元测试里有用 ``SimpleNamespace`` 当"假主窗"
    直接调 ``MainWindow._on_message(fake, msg)`` 的写法，方法调用会因缺属性炸掉；
    这里用 ``getattr`` 兜底，缺什么就当"没开"。
    """
    if not key:
        return False
    if groups_mod.is_group_session(key):
        win = getattr(host, "_group_window", None)
        return bool(win is not None and win.isVisible()
                    and str(getattr(win, "_group_id", "")) == groups_mod.group_id_of(key))
    win = getattr(host, "chat_windows", {}).get(key)
    return bool(win is not None and win.isVisible())

import os
import socket
import sqlite3
import shutil
import subprocess
import sys
import threading
import time
from typing import Optional

try:  # ctypes.wintypes 只在 Windows 上可导入；置顶功能靠它拿指针宽度的 HWND
    from ctypes import wintypes
except (ImportError, ValueError):  # pragma: no cover - 非 Windows 平台
    wintypes = None  # type: ignore[assignment]

from PySide6.QtCore import (
    QEvent,
    QPoint,
    QProcess,
    QPropertyAnimation,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QCursor,
    QGuiApplication,
    QKeySequence,
    QPalette,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDockWidget,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from shiboken6 import isValid

from .. import APP_DISPLAY_NAME, APP_TITLE, __version__
from ..model import groups as groups_mod
from ..model.message import (
    Direction,
    Message,
    MessageKind,
    PendingOffer,
    TransferState,
)
from ..model.peer import Peer
from ..protocol.constants import ABSENCE_STATES
from ..store.config import data_dir, image_write_dir
from . import icons
from .chat_window import ChatWindow
from .history_viewer import HistoryViewer
from .peer_tree import PeerTree
from .settings_dialog import SettingsDialog
from .theme import ThemeState, apply_global_font, get_palette
from . import theme
from . import tooltip as tooltip_mod
from .tray import TrayIcon, make_app_icon, tray_available
from .transfer_monitor import TransferMonitorDialog
from .widgets import InitialsAvatar, StatusDot, reveal_in_file_manager
from ..i18n import tr

#: 「群」视图第一行的原文 —— 原版字符串表第 7387 行，**半角括号**，别改成全角。
#: 它是**空群号**的哨兵行：双击它弹「新建群 / 搜索群」菜单（官方说明方式二）。
GROUP_CREATE_ROW = "创建或搜索群(双击)"


class LinxTitleBar(QFrame):
    """原版主窗口的标题栏（§2.15 逐像素采样）。

    原版是 Delphi 位图皮肤的非客户区：整条薄荷绿渐变（#78e6c2→#5edcb4）、
    左边"飞秋2013正式版"深色粗体，右边顺序是
    ``[气泡图标=系统菜单] [T恤图标=换肤] | [最小化 —] | [关闭 ✕]``，高 20px。

    复刻版用**无边框窗口 + 自绘标题栏**等价还原（原生标题栏是浅灰渐变，
    跟原版完全不是一回事，这是"不像"的头号来源）。拖动、双击最大化都在这里实现。
    """

    def __init__(self, window: "MainWindow"):
        super().__init__(window)
        self._win = window
        self._drag_from: Optional[QPoint] = None
        self.setObjectName("linxTitleBar")
        self.setFixedHeight(20)
        # 标题栏不再用 OpenHandCursor：用户 2026-12-07 反馈"鼠标移到最上方变手掌"
        # 会让人以为那里可点击。拖动能力保留，只是不再用光标暗示。

        row = QHBoxLayout(self)
        row.setContentsMargins(2, 0, 11, 0)
        row.setSpacing(0)

        self.title_label = QLabel(APP_TITLE)
        self.title_label.setObjectName("linxTitleText")
        # 原版标题墨迹 y8..19（中心 13.5），而标题栏本身是窗口 y2..21（中心 11.5）
        # —— 也就是**比垂直居中低 2px**。用"上内容边距 4"把居中点压下去 2px。
        # ⚠️ 别用 QSS 的 `padding-top` 干这件事：Qt 的样式表在给了 padding 之后
        #    会把整段文字**右推 4px**（v25 实测墨迹从窗口 x10 跑到 x14），
        #    横向就对不上了。QLabel 自己的 contentsMargins 没有这个副作用。
        self.title_label.setContentsMargins(0, 4, 0, 0)
        row.addWidget(self.title_label)
        row.addStretch(1)

        # 原版这 4 颗**都是位图**（§2.18 实测标题栏：气泡 x105..118 / T恤 x123..138 /
        # 最小化 x149..160 / 关闭 x181..191 —— 逐块量出来的，不是估的）。
        # 因此按钮之间用**固定间距**摆位，不能靠布局自动排：自动排会把它们挤到
        # 最右边，右边距和间隔全都不对（第一版就错在这里）。
        self.menu_btn = self._title_button("title-bubble", tr("系统菜单"))
        self.menu_btn.setPopupMode(QToolButton.InstantPopup)
        row.addWidget(self.menu_btn, 0, Qt.AlignVCenter)

        row.addSpacing(4)
        self.skin_btn = self._title_button("title-shirt", tr("更换皮肤"))
        self.skin_btn.clicked.connect(window._pick_skin)
        row.addWidget(self.skin_btn, 0, Qt.AlignVCenter)

        row.addSpacing(4)
        self._sep1 = self._separator()
        row.addWidget(self._sep1, 0, Qt.AlignVCenter)

        row.addSpacing(3)
        self.min_btn = self._title_button("title-min", tr("最小化"))
        self.min_btn.clicked.connect(window.showMinimized)
        row.addWidget(self.min_btn, 0, Qt.AlignVCenter)

        row.addSpacing(5)
        self._sep2 = self._separator()
        row.addWidget(self._sep2, 0, Qt.AlignVCenter)

        row.addSpacing(11)
        self.close_btn = self._title_button("title-close", tr("关闭"))
        self.close_btn.clicked.connect(window.close)
        row.addWidget(self.close_btn, 0, Qt.AlignVCenter)

    def _title_button(self, asset: str, tip: str) -> QToolButton:
        """标题栏的一颗小按钮。优先用原版位图，缺资源才回退到自绘。

        按钮宽度**就取位图宽度** —— 布局里靠固定间距摆到原版实测的位置
        （气泡 x105 / T恤 x123 / 最小化 x149 / 关闭 x181），所以宽度不能是常数，
        否则每颗都会偏几像素。
        """
        btn = QToolButton()
        btn.setObjectName("titleBtn")
        btn.setAutoRaise(True)
        btn.setToolTip(tip)
        btn.setCursor(Qt.PointingHandCursor)
        px = icons.bitmap(asset)
        width = 15
        if px is not None:
            btn.setIcon(icons.bitmap_icon(asset))
            btn.setIconSize(px.size())
            width = max(px.width(), 11)
        btn.setFixedSize(width, 17)
        btn.setProperty("asset", asset)
        return btn

    def _separator(self) -> QFrame:
        sep = QFrame()
        sep.setObjectName("titleSep")
        sep.setFixedSize(1, 13)
        return sep

    def apply_palette(self, palette) -> None:
        """换肤时重画标题栏那 4 颗。

        有原版位图的**保持位图不动** —— 原版那 4 颗是彩色位图，换成单色
        描边就不是原版了。只有缺资源时才退化成跟着皮肤变色的自绘图标。
        """
        # §2.34：原版彩色位图已随版权清理移除，自绘图标统一用皮肤文字色
        # （任何底色/皮肤下对比度都成立），hover 用主色。
        fallback = {
            "title-bubble": ("message", None, None),
            "title-shirt": ("shirt", None, None),
            "title-min": ("win-min", None, None),
            "title-close": ("close", None, "p.primary"),
        }
        p = palette
        icon_color = p.on_title_c
        icon_hover = p.primary
        for btn in (self.menu_btn, self.skin_btn, self.min_btn, self.close_btn):
            asset = btn.property("asset") or ""
            if icons.has_bitmap(asset):
                continue
            name, color, hover = fallback.get(
                asset, ("message", icon_color, icon_hover)
            )
            btn.setIcon(
                icons.icon(name, color or icon_color, size=15,
                           hover_color=hover or icon_hover)
            )
            btn.setIconSize(QSize(15, 15))

    # ---- 拖动 / 双击最大化（无边框窗口必须自己实现） ----

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._win._log_window_state("titlebar.press", force=True)
            # 用户抓起标题栏把主窗拖走：不再按"从边条展开"的自动收起处理
            self._win._wayland_expanded_from_dock = False
            # ★ 1.9.93：Wayland 下 `move()` 会被合成器忽略（客户端无权定位窗口），
            #   必须交给 `startSystemMove()` 让合成器接管拖动，否则整个窗口拖不动。
            if getattr(self._win, "_wayland", False):
                handle = self._win.windowHandle()
                if handle is not None:
                    handle.startSystemMove()
                    super().mousePressEvent(event)
                    return
            self._drag_from = event.globalPosition().toPoint() - self._win.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is not None and event.buttons() & Qt.LeftButton:
            pt = event.globalPosition().toPoint() - self._drag_from
            if sys.platform.startswith("linux"):
                # GNOME 会把 X11 窗口钳在顶栏下沿（screen_top），继续按光标
                # 往上推会与合成器反复拉扯（32↔-23 抖动）。拖动时直接夹住。
                top = self._win._screen_top()
                if pt.y() < top:
                    pt.setY(top)
            self._win.move(pt)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is not None:
            self._win._log_window_state("titlebar.release", force=True)
            # Linux：拖到顶边松手即收起（不依赖"鼠标离开面板"的 120ms 轮询，
            # 避免顶部热区收放循环与窗口被顶栏钳制的抖动）。
            if sys.platform.startswith("linux") and self._win._at_screen_top():
                self._win._dock_now()
        self._drag_from = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self._win._log_window_state("titlebar.dblclick", force=True)
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()
        super().mouseDoubleClickEvent(event)


def _is_wayland_session() -> bool:
    """当前是否跑在 Wayland 会话上（窗口定位、全局光标查询都会受限）。"""
    try:
        return QGuiApplication.platformName().lower().startswith("wayland")
    except Exception:                                        # noqa: BLE001
        return False


def _topmost_insert_after(on: bool):
    """返回 ``SetWindowPos`` 需要的 HWND_TOPMOST / HWND_NOTOPMOST 句柄（§2.40）。

    ★ **必须是指针宽度**。``SetWindowPos`` 的 ``hWndInsertAfter`` 是 HWND，
    直接传 Python 的 ``-1`` 在 64 位下被 ctypes 当成 32 位 int 传进去
    （``0x00000000FFFFFFFF``），Windows 不认为它等于 ``(HWND)-1``，
    函数返回 0 且**置顶不生效** —— 实测过：传 int → 返回 0、WS_EX_TOPMOST
    没置位；传 ``wintypes.HWND(-1)`` → 返回 1、置顶成功。
    """
    import ctypes

    if wintypes is not None:
        return wintypes.HWND(-1 if on else -2)
    return ctypes.c_void_p(-1 if on else -2)  # pragma: no cover - 仅非 Windows


def show_on_top(box, parent=None) -> None:
    """把已经拼好的模态框**顶到最前面**，然后调用方再 ``exec()``（§2.110）。

    为什么非要这么干：Windows 只允许**前台进程**抢焦点。用户正在操作原版
    飞秋时，本版是后台进程 —— ``QMessageBox.exec()`` 建出来的框会被 Windows
    **排到原版窗口后面**，人看不见；而它的 ``exec()`` 会一直挂着，期间所有
    重发都被去重挡掉。用户看到的就是"当场没反应，过了一会又冒出来，再点
    又没了"。

    三件事缺一不可：

    * ``WindowStaysOnTopHint`` —— 压过原版窗口（``exec()`` 前设，之后设无效）；
    * ``raise_()`` + ``activateWindow()`` —— 能拿到焦点时直接拿到；
    * ``QApplication.alert()`` —— 拿不到焦点时闪**任务栏按钮**，这是 Windows
      留给非前台进程的唯一提示手段。
    """
    box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
    box.show()
    box.raise_()
    box.activateWindow()
    if parent is not None:
        QApplication.alert(parent, 0)


class MainWindow(QMainWindow):
    """应用主窗口。"""

    aboutToQuit = Signal()

    def __init__(self, app, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.app = app
        s = app.settings
        # 先把用户导入过的皮肤包注册进 SKINS，再取调色板 —— 顺序反了的话
        # "上次用的就是导入的皮肤"会在启动瞬间掉回默认皮肤（然后 apply_theme
        # 才补回来，中间那一帧会闪）。
        from . import skin_package as _skin

        _skin.load_user_skins()
        theme.set_tree_metrics(_skin.tree_metrics_for(s.skin))
        self.theme = ThemeState(
            palette=get_palette(s.skin), font_family=s.font_family, font_size=s.font_size
        )

        self.chat_windows: dict[str, ChatWindow] = {}
        self._unread: dict[str, int] = {}
        #: 状态菜单项（§2.17 起状态改回资料区的下拉框 + 托盘菜单，这里留空表
        #: 只为兼容 _sync_absence_widgets 的查表）
        self._status_actions: dict[int, QAction] = {}
        #: 「对方正在输入」的自动熄灭定时器：ip -> QTimer
        self._typing_timers: dict[str, QTimer] = {}
        self._shake_animation: Optional[QPropertyAnimation] = None
        self._force_quit = False
        #: 图标行 + 底排的工具按钮：(按钮, 自绘图标名, 是否弱化)
        self._main_icons: list[tuple[QToolButton, str, bool]] = []
        #: 按钮 -> 原版位图资源名（§2.18）。有资源的优先用位图，换肤时不动它。
        self._icon_assets: dict[QToolButton, str] = {}

        # §2.113：标题栏显示"用户名→登录名"，不许用裸 user_name（可能为空）
        self.setWindowTitle(f"{APP_TITLE} — {s.display_name}")
        # 原版主窗口**实测 205×605**（§2.15 从虚机原版逐像素标定：
        # 窗口 y 44..648、x 320..528，去掉 2px 边框即 205 宽）。
        # 各条带高度：标题栏 20 / 资料区 66 / 提示条 13 / 搜索 22 /
        # 图标行 34 / 列表区 375 / 底栏 71。
        self.resize(205, 605)
        self.setMinimumSize(205, 520)
        # 无边框 + 自绘标题栏：原生标题栏是浅灰系统渐变，跟原版的薄荷绿
        # 位图皮肤完全对不上，是"四不像"的头号来源（§2.15）。
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self._apply_app_icon()
        self.setAcceptDrops(True)

        self._build_central()
        self._build_menus()
        self._build_statusbar()
        self._build_tray()

        self._connect_app_signals()
        self.apply_theme()
        self.refresh_peers()
        self._restore_absence()
        # 「显示清爽资料」是持久化设置，启动时按存档还原（不回写配置）
        if s.compact_profile:
            self.avatar.hide()
            self.signature_edit.hide()
            self.me_header.setFixedHeight(34)
        # 截图热键（教程方式二）—— 启动即注册，设置里改了随时重注册
        from .hotkey import GlobalHotkeys

        self._hotkeys = GlobalHotkeys(self)
        self._hotkeys.triggered.connect(self._on_global_hotkey)
        self._register_screenshot_hotkey()
        # ★ 1.9.11（§2.151）：把"截图"这项能力挂到 app 上，供任何窗口调用
        #   （群聊窗 / 多人对话窗的截图按钮）。原来 app 上没有这个方法，
        #   多人对话那颗截图按钮是个假按钮。
        self.app.screenshot_provider = self.start_screenshot

        # 「主面板自动停靠隐藏」（§2.33 系统设置页那颗勾选，用户 2026-10-17
        # 点名要真功能）：主面板贴住屏幕**顶部**时自动收起（只留 3px 边条），
        # 鼠标移回上沿滑出。勾选即时生效（tick 里读配置）。
        #
        # ★★ 1.9.93（§2.256）：收起方式从"把窗口移到负坐标"改成**压缩窗口高度**。
        #   旧实现 ``move(x, -(h-3))`` 在两个地方不成立：
        #     * Wayland：xdg-shell 不允许客户端定位窗口，move() 直接被忽略；
        #     * 部分 X11 窗口管理器：会把负坐标夹回可见区域。
        #   两者表现都是"勾了自动停靠隐藏，一点反应都没有"（用户 2026-12-07 实测）。
        #   resize 是所有平台都允许的操作，贴顶时边条自然落在屏幕上沿。
        self._docked = False
        #: 收起后"触发展开"的横向余量（px）：贴边手滑很常见，给一点宽容度，
        #: 但绝不放大到整屏宽度（那样鼠标在屏幕顶部任意位置都会弹面板）。
        self._DOCK_HIT_MARGIN = 8
        #: 仍在"等用户看"的会话（任务栏/托盘一直闪到对应聊天窗被激活）
        #: 主动显示主窗后的一小段"别急着收起"保护期（双击托盘时鼠标还在托盘角，
        #: 不加这个保护，窗口刚展开就被贴顶逻辑压回 3px 边条）
        self._dock_hold_until = 0.0
        #: Linux 停靠状态机：计划收起的时间戳（0 表示未计划），见 _linux_dock_tick
        self._dock_hide_at = 0.0
        #: 鼠标是否在面板内。XWayland 在指针移到 GNOME 桌面/顶栏等原生
        #: Wayland 表面时会冻结全局坐标（QCursor.pos 停在旧位置），必须用
        #: 窗口自己的 enter/leave 事件判断真实进出（2026-12-31 实测）。
        self._pointer_inside = False
        #: 原生 Wayland 拿不到窗口 y 坐标，只有"从收起边条展开"的主窗才允许
        #: 鼠标离开后再次自动收起；用户把主窗拖走后不触发（见 _linux_dock_tick）。
        self._wayland_expanded_from_dock = False
        #: 被"叫出来"之后，**等鼠标第一次移到面板上**再恢复自动收起。
        #: 固定 2.5 秒保护期不够：双击托盘时鼠标在托盘角，时间一到面板又缩回
        #: 3px 边条，用户看到的就是"双击了没反应"（2026-12-11 报障）。
        #: 启动时也置 True —— 重启后的新实例不该一出来就收成一条线。
        self._dock_wait_enter = True
        self._alert_keys: set[str] = set()
        self._alert_timer = QTimer(self)
        self._alert_timer.setInterval(800)
        self._alert_timer.timeout.connect(self._alert_tick)
        #: 当前是否处于"置顶"状态（收起时置顶，边条才不会被最大化的窗口盖住）
        self._topmost = False        #: 收起前的 (最小高度, 最大高度, 高度)——展开时原样恢复
        self._dock_saved: Optional[tuple[int, int, int]] = None
        #: Wayland 没有全局光标查询，贴顶由合成器的顶边最大化信号触发（见 changeEvent）
        self._wayland = _is_wayland_session()

        self._dock_timer = QTimer(self)
        self._dock_timer.setInterval(120)
        self._dock_timer.timeout.connect(self._dock_tick)
        self._dock_timer.start()

    # ==================================================================
    # 贴顶自动收起（§2.34）
    # ==================================================================

    #: 收起后露在屏幕内的边条高度
    _DOCK_EDGE = 3

    def _set_topmost(self, on: bool) -> bool:
        """置顶 / 取消置顶，返回是否真的成功（§2.39 / §2.40）。

        为什么需要：收起后屏幕上只剩 3px 边条，**只要别的窗口最大化就把边条
        盖住**；展开时更糟 —— 非置顶窗口永远浮不到"前台的最大化窗口"上面，
        用户看到的就是"在最大化窗口后面展开了主界面"。

        ⚠️ 两个必须踩过的坑：

        1. ``SetWindowPos`` 的第 2 个参数是**句柄**。直接传 Python 的 ``-1``
           在 64 位下会被 ctypes 截成 ``0x00000000FFFFFFFF``，Windows 不认这个
           特殊值，函数**返回 0、置顶静默失败**（实测：传 int 返回 0 且
           WS_EX_TOPMOST 未置位；传 ``wintypes.HWND(-1)`` 才成功）。
        2. 不能用 ``setWindowFlag()``：它会让 Qt **重建原生窗口**（隐藏再显示、
           位置/焦点抖动），而这是 120ms 轮询里的事。
        """
        if bool(self._topmost) == bool(on):
            return True
        if os.name == "nt":
            try:
                import ctypes

                hwnd = wintypes.HWND(int(self.winId()))
                ok = ctypes.windll.user32.SetWindowPos(
                    hwnd,
                    _topmost_insert_after(on),
                    0,
                    0,
                    0,
                    0,
                    0x0001 | 0x0002 | 0x0010,  # NOSIZE | NOMOVE | NOACTIVATE
                )
                if not ok:  # pragma: no cover - 正常不会失败，失败也不能静默
                    logging.getLogger("linx.ui").warning(
                        tr("置顶设置失败（hwnd=%s，on=%s）"), int(self.winId()), on
                    )
                    return False
                self._topmost = bool(on)
                return True
            except (OSError, AttributeError):  # pragma: no cover - 非 Windows 兜底
                logging.getLogger("linx.ui").exception("置顶调用异常，退回 Qt 实现")
        if getattr(self, "_wayland", False):
            # Wayland 没有置顶协议，setWindowFlag 会销毁并重建 xdg_surface；
            # 合成器还在派发 configure 时重建会直接触发 Qt Wayland 段错误
            # （QWaylandXdgSurface::applyConfigure，2026-12-30 实测）。
            self._topmost = bool(on)
            if on:
                self.raise_()
            self._log_window_state("topmost.wayland", force=True)
            return True
        # X11(xcb)：用 _NET_WM_STATE_ABOVE 置顶，**不重建窗口**。
        # setWindowFlag(WindowStaysOnTopHint) 会 hide/show 重建原生窗口，
        # 在 GNOME/XWayland 上触发 enter/activation 抖动与收起死循环（2026-12-30）。
        if self._set_x11_above(bool(on)):
            self._topmost = bool(on)
            if on:
                self.raise_()
            self._log_window_state("topmost.x11", force=True)
            return True
        self._topmost = bool(on)
        if on:
            self.raise_()
        self._log_window_state("topmost.fallback", force=True)
        return True

    def _set_x11_above(self, on: bool) -> bool:
        """X11 下无重建地设置/取消 `_NET_WM_STATE_ABOVE`（仅 xcb 平台有效）。"""
        if QGuiApplication.platformName().lower() != "xcb":
            return False
        try:
            import ctypes

            class _ClientMessage(ctypes.Structure):
                _fields_ = [
                    ("type", ctypes.c_int),
                    ("serial", ctypes.c_ulong),
                    ("send_event", ctypes.c_int),
                    ("display", ctypes.c_void_p),
                    ("window", ctypes.c_ulong),
                    ("message_type", ctypes.c_ulong),
                    ("format", ctypes.c_int),
                    ("data", ctypes.c_long * 5),
                ]

            x11 = ctypes.CDLL("libX11.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XInternAtom.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                       ctypes.c_long, ctypes.c_void_p]
            x11.XFlush.argtypes = [ctypes.c_void_p]

            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return False
            try:
                root = x11.XDefaultRootWindow(dpy)
                buf = ctypes.create_string_buffer(192)  # sizeof(XEvent)
                msg = ctypes.cast(buf, ctypes.POINTER(_ClientMessage)).contents
                msg.type = 33  # ClientMessage
                msg.window = int(self.winId())
                msg.message_type = x11.XInternAtom(dpy, b"_NET_WM_STATE", 0)
                msg.format = 32
                msg.data[0] = 1 if on else 0
                msg.data[1] = x11.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0)
                msg.data[3] = 1
                mask = (1 << 20) | (1 << 19)  # SubstructureRedirect | SubstructureNotify
                x11.XSendEvent(dpy, root, 0, mask, ctypes.cast(buf, ctypes.c_void_p))
                x11.XFlush(dpy)
                return True
            finally:
                x11.XCloseDisplay(dpy)
        except Exception:                                    # noqa: BLE001
            return False

    def _screen_top(self) -> int:
        """屏幕工作区上沿（有顶栏的桌面上是顶栏下沿，没有就是 0）。"""
        screen = self.screen()
        try:
            return int(screen.availableGeometry().top()) if screen else 0
        except Exception:                                    # noqa: BLE001
            return 0

    def _at_screen_top(self) -> bool:
        """面板是否已经贴到屏幕（或工作区）上沿。

        旧实现写死 ``y() <= 1`` —— GNOME 这类有顶栏的桌面上，窗口常常停在
        y=27 而不是 0，条件永远不成立，功能自然"没反应"。
        """
        return self.y() <= max(1, self._screen_top()) + 2

    def _is_on_dock_edge(self, x: int, y: int) -> bool:
        """全局坐标 (x, y) 是否落在"收起边条"上：**顶部 + 面板所在的那一段横向范围**。

        ★★ 1.10.2（用户 2026-12-10 报障「鼠标到顶部任何位置都会滑出主界面」）：
        旧实现只判 ``y <= 屏幕顶 + 4``，完全没管 x —— 收起后整条屏幕顶边都成了
        展开热区，鼠标在顶部随便一晃面板就弹出来。必须同时限制横向范围。
        """
        top = self._screen_top()
        # 热区只覆盖 3px 边条本身（以及上下各 2px 容差），不能把 GNOME 32px
        # 顶栏整块都算成边条——否则鼠标停在顶栏上方也会触发展开（2026-12-31）。
        if y < top - 2 or y > top + self._DOCK_EDGE + 2:
            return False
        geo = self.frameGeometry()
        return geo.left() - self._DOCK_HIT_MARGIN <= x <= geo.right() + self._DOCK_HIT_MARGIN

    def _pointer_on_edge(self) -> bool:
        """鼠标是否停在收起后的 3px 边条上（触发展开）。"""
        if self._wayland:
            # Wayland 拿不到全局坐标，只能靠窗口自己的进入状态
            return self.underMouse()
        pos = QCursor.pos()
        return self._is_on_dock_edge(pos.x(), pos.y())

    def _pointer_left_panel(self) -> bool:
        """鼠标是否已离开面板（触发收起）。"""
        if self._wayland:
            # Wayland 没有全局光标；改由"失焦"触发，见 _dock_tick
            return not self.isActiveWindow()
        cursor = QCursor.pos()
        # 鼠标不在面板矩形内（包括移到 GNOME 顶栏上方）即视为离开面板；
        # 收起态的展开热区由 _is_on_dock_edge 单独限定在 3px 边条上，
        # 两者不再重叠，不会出现收放循环。
        return (not self.frameGeometry().contains(cursor)) and cursor.y() > 4

    def _snap_to_screen_top(self) -> None:
        """把窗口**上沿对齐到屏幕工作区顶边**，不多不少。

        ★★ 1.10.2（用户 2026-12-10 报障）：贴顶收起时窗口是"伸进屏幕上边里"的 ——
        窗口 y 是负数或很小的负值，收起后那条 3px 边条其实停在屏幕外，展开回来
        也把标题栏顶在屏幕外，看着就是"伸进去一截"。所以每次收起/展开都先把 y
        吸到工作区顶边，再改高度。
        """
        if getattr(self, "_wayland", False):
            # Wayland 下 xdg-shell 不允许客户端定位窗口，move() 会被忽略；
            # 更糟的是 self.x() 恒为 0，传 move(0, top) 会把 Qt 内部缓存的
            # 目标横坐标钉死在左上角，导致贴顶边条总回到左上。位置交给合成器。
            return
        try:
            top = self._screen_top()
        except Exception:                                    # noqa: BLE001
            return
        if self.y() != top:
            self.move(self.x(), top)

    #: 任务栏相关 Win32 常量
    _GWL_EXSTYLE = -20
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_APPWINDOW = 0x00040000
    _SWP_FLAGS = 0x0002 | 0x0001 | 0x0004 | 0x0020   # NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED

    def _set_taskbar_visible(self, visible: bool) -> None:
        """收起成边条时**不占任务栏**，展开时恢复。

        ★ 1.10.3（用户 2026-12-11 截图）：贴顶收起后任务栏多出一条空白细条 ——
        3px 窗口仍是顶层窗口，任务栏照常给按钮。

        Windows 上直接改扩展样式 ``WS_EX_TOOLWINDOW``：**不重建窗口**，
        所以不会闪、不丢焦点（贴顶收起是"鼠标一离开就发生"的动作，
        用 ``setWindowFlag`` 每次重建会明显难受）。其他平台退回 Qt 的
        ``Qt.Tool``（会重建一次窗口，但非 Windows 上贴顶收起本来就受限）。
        """
        if sys.platform == "win32":
            try:
                import ctypes

                user32 = ctypes.windll.user32                    # type: ignore[attr-defined]
                hwnd = int(self.winId())
                get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
                set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
                ex = int(get_long(hwnd, self._GWL_EXSTYLE))
                if visible:
                    ex = (ex | self._WS_EX_APPWINDOW) & ~self._WS_EX_TOOLWINDOW
                else:
                    ex = (ex | self._WS_EX_TOOLWINDOW) & ~self._WS_EX_APPWINDOW
                set_long(hwnd, self._GWL_EXSTYLE, ex)
                # 让任务栏立刻刷新（否则要等窗口下次被激活才生效）
                user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, self._SWP_FLAGS)
                return
            except Exception:                                # noqa: BLE001
                pass                                             # 退回 Qt 方式
        if sys.platform != "win32":
            # 非 Windows 没有可用的任务栏隐藏接口；Qt.Tool 会隐藏并重建原生
            # 窗口，在 X11/Wayland 上直接引发 enter/焦点抖动与收起死循环
            # （2026-12-30 日志 #773-#840），这里不做任何窗口重建。
            return
        was_tool = self.windowType() == Qt.Tool
        if was_tool == (not visible):
            return
        was_visible = self.isVisible()
        was_topmost = bool(self._topmost)
        self.setWindowFlag(Qt.Tool, not visible)
        if was_visible:
            self.show()
        self._snap_to_screen_top()
        if was_topmost:
            self._set_topmost(True)

    def _apply_dock_size(self, docked: bool) -> None:
        """把窗口压成 3px 边条 / 恢复原高度。

        ★ 用 resize 而不是 move：resize 在 Windows / X11 / Wayland 上都被允许，
          而"把窗口放到屏幕外"在 Wayland 必然失败、在部分 X11 WM 上会被夹回来。
        """
        if docked:
            self._snap_to_screen_top()
            if self._dock_saved is None:
                self._dock_saved = (
                    self.minimumHeight(), self.maximumHeight(), self.height(),
                )
            self.setMinimumHeight(0)
            self.setMaximumHeight(self._DOCK_EDGE)
            self.resize(self.width(), self._DOCK_EDGE)
            self._set_taskbar_visible(False)     # 边条不该占任务栏
            self._log_window_state("dock.apply", force=True)
            return
        if self._dock_saved is None:
            # 不是我们收起的（例如测试直接改了状态）——只把高度上限放开
            self.setMaximumHeight(16777215)
            return
        min_h, max_h, height = self._dock_saved
        self._dock_saved = None
        self.setMaximumHeight(max_h)
        self.setMinimumHeight(min_h)
        self.resize(self.width(), max(height, min_h))
        self._set_taskbar_visible(True)          # 展开后回到任务栏
        self._snap_to_screen_top()
        self._log_window_state("dock.restore", force=True)

    def _dock_tick(self) -> None:
        s = self.app.settings
        if not (getattr(s, "auto_hide_dock", False) and not getattr(s, "no_dock_bottom", False)):
            if self._docked:
                self._undock(keep_topmost=False)
            return
        # Linux：走独立状态机 + 延迟，不再依赖 enter/leave 事件
        # （参考 WeltHideWindow / acrylic-desk 等做法）。
        if sys.platform.startswith("linux"):
            if self._wayland:
                # 2027-01-01 用户决定：原生 Wayland 下停用贴顶自动收起。
                # xdg-shell 不允许客户端定位窗口（拿不到拖动释放点的 x），
                # 边条只能收到合成器说了算的位置；与其"收起位置不可控"，
                # 不如整个停用，面板当普通窗口用，拖到顶边交给 GNOME 平铺/最大化。
                if self._docked:   # 兜底：状态残留时复位，别留在 3px 边条
                    self._undock(keep_topmost=False)
                return
            self._linux_dock_tick()
            return
        if not self.isVisible() or self.isMinimized():
            # 收进托盘/最小化时别留着置顶（否则恢复前它一直压着别人）
            if self._topmost:
                self._set_topmost(False)
            if self._docked:
                self._docked = False
                self._apply_dock_size(False)
            return
        if self._docked:
            if (
                time.monotonic() >= getattr(self, "_dock_hold_until", 0.0)
                and self._pointer_on_edge()
            ):
                self._undock()
            return
        if self._dock_wait_enter:
            if self.frameGeometry().contains(QCursor.pos()):
                # 鼠标终于进面板了：解除等待，并给 1 秒缓冲（进入后可能马上又离开）
                self._dock_wait_enter = False
                self._dock_hold_until = time.monotonic() + 1.0
            elif not self._docked:
                return                   # 还没进过面板，保持展开
        if time.monotonic() < self._dock_hold_until:
            return                       # 刚被主动叫出来，先别收
        if self._at_screen_top() and self._pointer_left_panel():
            # 贴顶 + 鼠标不在面板上 → 收起。收起时**置顶**：否则边条会被
            # 最大化的窗口盖住，用户既看不见也没法把鼠标"移到边条上"（§2.39）。
            self._docked = True
            self._apply_dock_size(True)
            self._set_topmost(True)
            self._dock_hold_until = time.monotonic() + 0.6
            self._log_window_state("dock.tick.hide", force=True)

    def _dock_probe_log(self, tag: str, *, force: bool = False) -> None:
        """停靠诊断日志：鼠标位置 + 窗口几何 + 各判定结果（变化或每秒一条）。"""
        cursor = QCursor.pos()
        inside = self.frameGeometry().contains(cursor)
        now = time.monotonic()
        verdict = (
            tag,
            self._docked,
            self._at_screen_top(),
            inside,
            self.isActiveWindow(),
            self.isVisible(),
            self.isMinimized(),
        )
        if (
            not force
            and verdict == getattr(self, "_dock_probe_key", None)
            and now - getattr(self, "_dock_probe_at", 0.0) < 1.0
        ):
            return
        self._dock_probe_key = verdict
        self._dock_probe_at = now
        g = self.geometry()
        hide_at = getattr(self, "_dock_hide_at", 0.0)
        log.info(
            "停靠探测 %s cursor=(%d,%d) inside=%s ev_inside=%s at_top=%s docked=%s "
            "on_edge=%s left=%s active=%s vis=%s min=%s geo=(%d,%d %dx%d) "
            "screen_top=%d hide_in=%s hold_in=%.2f",
            tag, cursor.x(), cursor.y(), inside,
            getattr(self, "_pointer_inside", False), self._at_screen_top(),
            self._docked, self._pointer_on_edge(), self._pointer_left_panel(),
            self.isActiveWindow(), self.isVisible(), self.isMinimized(),
            g.x(), g.y(), g.width(), g.height(), self._screen_top(),
            ("%.2f" % max(0.0, hide_at - now)) if hide_at > 0 else "0",
            max(0.0, getattr(self, "_dock_hold_until", 0.0) - now),
        )

    def _linux_dock_tick(self) -> None:
        """Linux 停靠状态机（参考 GitHub 成熟实现 WeltHideWindow / acrylic-desk）。

        用窗口自身的 enter/leave 事件（`_pointer_inside`）判断进出，不依赖
        QCursor.pos：XWayland 在指针移到 GNOME 桌面/顶栏等原生 Wayland 表面时
        会冻结全局坐标且不派发 LeaveNotify（2026-12-31 实测，用户鼠标离开后
        坐标一直停在窗口内）。
          * 展开态：贴顶且鼠标离开面板 → 延迟 0.5s 后收起；
          * 收起态：鼠标进入 3px 边条（保护期 0.6s 过后）→ 展开。
        原生 Wayland 下只有"从边条展开"的窗口允许再自动收起（拿不到 y 坐标）。
        """
        self._dock_probe_log("tick")
        if not self.isVisible() or self.isMinimized():
            self._dock_hide_at = 0.0
            if self._docked:
                self._docked = False
                self._apply_dock_size(False)
            return
        now = time.monotonic()
        if self._docked:
            self._dock_hide_at = 0.0
            if now >= getattr(self, "_dock_hold_until", 0.0) and getattr(
                self, "_pointer_inside", False
            ):
                self._dock_probe_log("hover_expand", force=True)
                self._undock()
            return
        if self._wayland and not getattr(self, "_wayland_expanded_from_dock", False):
            self._dock_hide_at = 0.0
            return
        if self._at_screen_top() and not getattr(self, "_pointer_inside", True):
            if self._dock_hide_at <= 0.0:
                self._dock_hide_at = now + 0.5
                self._dock_probe_log("schedule_hide", force=True)
            elif now >= self._dock_hide_at:
                self._dock_hide_at = 0.0
                self._dock_probe_log("fire_hide", force=True)
                self._dock_now()
        else:
            self._dock_hide_at = 0.0

    def _dock_now(self) -> None:
        """显式贴顶收起（Linux 下拖到顶边松手触发）。"""
        s = self.app.settings
        if self._docked or not (
            getattr(s, "auto_hide_dock", False) and not getattr(s, "no_dock_bottom", False)
        ):
            return
        self._docked = True
        self._wayland_expanded_from_dock = False
        self._apply_dock_size(True)
        self._set_topmost(True)
        self._dock_hold_until = time.monotonic() + 0.6
        self._log_window_state("dock.release.top", force=True)
        self._dock_probe_log("dock_now", force=True)

    _PANEL_W = 205
    _PANEL_H = 605

    def _undock(self, keep_topmost: bool = True) -> None:
        """从 3px 边条展开。

        ``keep_topmost``：展开瞬间必须置顶，否则**浮不出最大化窗口**
        （这正是用户报的"在最大化窗口后面展开"）。置顶的释放交给
        :meth:`changeEvent` —— 面板被点中、成为前台窗口之后它自然就在上面了，
        那时再撤掉置顶才不会反过来挡住用户干别的事。
        """
        if getattr(self, "_wayland", False) and self.isMaximized():
            self.showNormal()
        self._apply_dock_size(False)
        self._docked = False
        self._dock_hide_at = 0.0
        self._wayland_expanded_from_dock = True
        if getattr(self, "_wayland", False):
            self.resize(self._PANEL_W, self.height())
        if keep_topmost:
            self._set_topmost(True)
        self.show()
        self.raise_()
        self._log_window_state("dock.undock", force=True)

    def enterEvent(self, event) -> None:  # noqa: N802
        """鼠标进入面板（尤其是那条 3px 边条）→ 记录在面板内，必要时展开。"""
        super().enterEvent(event)
        self._pointer_inside = True
        if self._docked:
            if time.monotonic() < getattr(self, "_dock_hold_until", 0.0):
                return   # 收起保护期：鼠标还停在顶边，别立刻弹回造成抖动
            self._undock()

    def leaveEvent(self, event) -> None:  # noqa: N802
        """鼠标离开面板：XWayland 全局坐标在桌面/顶栏上会冻结，以本事件为准。"""
        super().leaveEvent(event)
        self._pointer_inside = False
        if self._docked:
            self._dock_hide_at = 0.0
        else:
            self._dock_probe_log("leave", force=True)

    def _log_window_state(self, tag: str, *, force: bool = False) -> None:
        """窗口状态变化留痕：落 <程序目录>/data/linx.log。

        只在尺寸/位置/标志/停靠状态变化，或关键动作发生时写一行，
        120ms 的停靠轮询不会刷屏。用于排查 Ubuntu 下拖放/贴顶异常。
        """
        g = self.geometry()
        f = self.frameGeometry()
        key = (
            g.x(), g.y(), g.width(), g.height(),
            int(self.windowFlags()), int(self.windowState().value),
            getattr(self, "_docked", False),
            getattr(self, "_topmost", False),
            self.isActiveWindow(),
            getattr(self, "_wayland", False),
        )
        if not force and key == getattr(self, "_last_win_state_key", None):
            return
        self._last_win_state_key = key
        self._win_log_seq = getattr(self, "_win_log_seq", 0) + 1
        hold = max(0.0, getattr(self, "_dock_hold_until", 0.0) - time.monotonic())
        log.info(
            "窗口状态 #%s tag=%s plat=%s wayland=%s geo=(%d,%d %dx%d) "
            "frame=(%d,%d %dx%d) flags=%d state=%d max=%s vis=%s active=%s "
            "docked=%s topmost=%s dock_wait_enter=%s hold=%.2fs screen_top=%d "
            "at_top=%s dock_saved=%s",
            self._win_log_seq, tag, QGuiApplication.platformName(),
            getattr(self, "_wayland", False),
            g.x(), g.y(), g.width(), g.height(),
            f.x(), f.y(), f.width(), f.height(),
            int(self.windowFlags()), int(self.windowState().value),
            self.isMaximized(), self.isVisible(), self.isActiveWindow(),
            getattr(self, "_docked", False), getattr(self, "_topmost", False),
            getattr(self, "_dock_wait_enter", None), hold,
            getattr(self, "_screen_top", lambda: -1)(),
            getattr(self, "_at_screen_top", lambda: False)(),
            getattr(self, "_dock_saved", None),
        )

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self._log_window_state("move")

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._log_window_state("show", force=True)

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._log_window_state("hide", force=True)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt 命名
        """面板被激活（用户点了它）→ 撤掉置顶（§2.40）。

        为什么不在"展开后 600ms"就撤：那时前台窗口还是那个最大化窗口，
        一撤置顶面板立刻被压下去 —— 前一个版本就是这么"展开了但看不见"。
        只有等它真的成为前台窗口，撤掉置顶才安全。
        """
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._log_window_state("statechange", force=True)
        elif event.type() == QEvent.ActivationChange:
            self._log_window_state("activation", force=True)
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            if self._topmost and not self._docked:
                self._set_topmost(False)

    # ==================================================================
    # 装配
    # ==================================================================

    def _build_central(self) -> None:
        """按原版主窗口的层次装配（自上而下）。

        原版是"顶部个人资料区 → 提示条 → 搜索框 → 图标行 → 好友列表 → 底部工具排"，
        没有右侧详情栏、也没有横向工具栏 —— 所有动作靠双击、右键菜单和图标入口。
        """
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # §2.19 逐像素复核：原版窗口最上面两行是**边框线**，
        #   y0 = `#4b927a`（深一档的薄荷绿）、y1 = `#9decd1`（高光），
        #   y2 起才是那条连续渐变。无边框窗口没有这两行，窗口顶边就"没有边"。
        # 用一个 2px 的条补上，并把资料区的高度**减 2** —— 这样从标题栏
        # 往下的所有分区（图标行 y126 / 分隔线 y158 / 底排 y534）位置不变。
        layout.addWidget(self._build_top_edge())

        # 自绘标题栏（原版那条薄荷绿的非客户区，见 LinxTitleBar）
        self.title_bar = LinxTitleBar(self)
        self.menu_btn = self.title_bar.menu_btn
        layout.addWidget(self.title_bar)

        # 好友列表先建出来：搜索框归主窗口布局管（原版里它横跨整个窗口宽度）
        self.peer_tree = PeerTree(self.theme.palette, show_search=False)
        self.peer_tree.chatRequested.connect(self.open_chat)
        self.peer_tree.sendFileRequested.connect(self._send_files_to)
        self.peer_tree.sendFolderRequested.connect(self._send_folder_to)
        self.peer_tree.knockRequested.connect(self._knock)
        self.peer_tree.historyRequested.connect(self._open_history)
        self.peer_tree.noteEditRequested.connect(self._edit_note)
        self.peer_tree.removeRequested.connect(self._remove_peer)
        self.peer_tree.removeAllOfflineRequested.connect(self._remove_offline)
        self.peer_tree.refreshRequested.connect(self._rescan_peers)
        self.peer_tree.sortChanged.connect(self._on_sort_changed)
        self.peer_tree.dropFilesOnPeer.connect(self._on_drop_files)
        # §2.17 照原版右键菜单
        self.peer_tree.selfProfileRequested.connect(self._edit_user_name)
        self.peer_tree.profileRequested.connect(self._focus_chat)
        self.peer_tree.diagnoseRequested.connect(self._diagnose_peer)
        self.peer_tree.shareRequested.connect(self.open_share_window)
        self.peer_tree.moveToGroupRequested.connect(self._move_peer_to_group)
        self.peer_tree.newGroupRequested.connect(self._new_group)
        self.peer_tree.renameGroupRequested.connect(self._rename_group)
        self.peer_tree.autoGroupToggled.connect(self._toggle_auto_group)
        self.peer_tree.showVersionToggled.connect(self._toggle_show_version)
        self.peer_tree.addSubnetRequested.connect(self._add_subnet)
        self.peer_tree.settingsRequested.connect(self._open_settings)
        # §2.32：右键菜单照原版拆成"空白处 / 联系人行"两份后的新入口
        self.peer_tree.skinChangeRequested.connect(self._change_skin)
        self.peer_tree.skinPackageExportRequested.connect(self._export_skin_package)
        self.peer_tree.skinPackageImportRequested.connect(self._import_skin_package)
        self.peer_tree.compactProfileToggled.connect(self._toggle_compact_profile)
        self.peer_tree.recentContactsRequested.connect(self._switch_view_recent)
        self.peer_tree.recent_provider = self._recent_provider
        self.peer_tree.tree.currentItemChanged.connect(self._on_selection_changed)

        layout.addWidget(self._build_me_header())
        layout.addWidget(self._build_notice_bar())
        layout.addWidget(self._build_search_row())

        # 好友列表 +（默认隐藏的）详情栏
        self.body_splitter = QSplitter(Qt.Horizontal)
        self.body_splitter.setChildrenCollapsible(False)
        self.body_splitter.addWidget(self.peer_tree)
        self.detail = self._build_detail_panel()
        self.body_splitter.addWidget(self.detail)
        self.body_splitter.setStretchFactor(0, 3)
        self.body_splitter.setStretchFactor(1, 2)
        self.detail.hide()

        # 图标行那 4 颗 = **切换主窗内容视图**（§2.18 实测原版行为）：
        #   ①联系人（好友树） ②群 ③最近联系人 ④飞秋空间
        self.body = QStackedWidget()
        self.body.addWidget(self.body_splitter)          # 0 联系人
        self.body.addWidget(self._build_group_view())    # 1 群
        self.body.addWidget(self._build_recent_view())   # 2 最近联系人
        self.body.addWidget(self._build_space_view())    # 3 飞秋空间

        layout.addWidget(self._build_icon_bar())
        layout.addWidget(self.body, 1)
        layout.addWidget(self._build_bottom_bar())

        # 原版主窗口**没有**文件传输面板：收发都发生在**具体好友的聊天窗**里
        # （右上「要接收的文件」/ 右下「发送文件监视」，见 §2.12）。
        # 这里刻意不再建任何 QDockWidget —— 用户明确要求"主界面不要文件
        # 传输队列显示，都移到具体的好友对话框里面去"。
        # 传文件的进度只看聊天窗：所以主窗口发文件时会把对应聊天窗打开。

    # ---- 顶部：个人资料区 ----

    def _build_me_header(self) -> QWidget:
        """原版的「头像 + 在线状态 + 昵称 + 个性签名 + 在线数」区块。

        §2.18 逐像素实测（客户区 205×605，坐标都从窗口内容区左上角算）：
          头像框 x10..51 / y38..79（**白色圆角外框** 42×42，包着橙色光泽小人）
          「✅在线 ▾ 昵称」y40..53（✅ 绿勾 x64..74、在线 x77..100、▾ x107..113）
          「请输入个性签名」y66..79（占位文案 x64..146）
          「在线数:N」y87..96（**左对齐到 x9**，在头像框正下方）
          右上角天气图标 x183..205 / y45..80
          整块高度 = 79px，底色与标题栏连成**一条渐变** #68e2b9 → #b0ebdc。
        """
        header = QFrame()
        header.setObjectName("meHeader")
        header.setFixedHeight(77)
        self.me_header = header
        grid = QGridLayout(header)
        # 左边距 7：原版「在线数:N」的墨迹起于客户区 x7（窗口 x9），
        # 这一格和头像共用左边距，所以由它决定。
        # 上边距 16：头像外框顶边落在窗口 y38（原版实测），而这块从 y22 开始。
        grid.setContentsMargins(7, 16, 0, 2)
        # ★ 1.10.14：原版 12px 是"头像与文字列"的间距；但 205px 面板下昵称列
        #   只剩 89px，而 11pt 粗体 6 个字母就要 90px —— 差 1px 就被切。
        #   头像右边留 8px 仍然宽松，省下的 4px 全给昵称。
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(0)

        # 原版资料区头像带一圈白色圆角外框（列表里的小头像没有框）。
        # 尺寸 42：§2.19 逐像素实测原版那个白框正好 42×42
        # （窗口 x10..51 / y38..79）；以前写 38，抠出来的框只有 ~36，
        # 明显小一圈。图形本身走 `avatar-frame` 位图（见 widgets.InitialsAvatar）。
        self.avatar = InitialsAvatar(self.app.settings.display_name, 42, framed=True)
        self.avatar.setToolTip(tr("我的头像"))
        grid.addWidget(self.avatar, 0, 0, Qt.AlignTop | Qt.AlignLeft)
        # 点头像 = 打开设置（原版实测：弹出 535×484 的「设置」窗）
        self.avatar.mousePressEvent = self._avatar_clicked  # type: ignore[method-assign]

        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        # 原版「在线」行 ink y40..51、签名 ink y66..77 —— 两行 ink 顶边差 26px；
        # 间距 6 时我们只有 23px（§2.19 实测），所以放到 9。
        column.setSpacing(9)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        # 3 → 2：三个间隙各省 1px，昵称列多出 3px（见上面 setHorizontalSpacing）
        row.setSpacing(2)
        self._status_row = row

        self.status_dot = StatusDot(size=13)
        row.addWidget(self.status_dot)

        self.status_combo = QComboBox()
        for code, label in ABSENCE_STATES.items():
            self.status_combo.addItem(tr(label), code)
        # ★ 只留"在线"两个字本身的位置：原版的 ▾ 是**独立的**一个符号
        #   （客户区 x105..111），不是 QComboBox 自带的那个箭头 ——
        #   Qt 那句 `::drop-down` 样式表会把默认箭头吃掉（§2.19 实测：
        #   整行在 x100..117 之间一个墨点都没有），所以干脆关掉它，
        #   另摆一个 QLabel 写 ▾，位置和原版一致。
        self.status_combo.setObjectName("statusCombo")
        self.status_combo.setFixedWidth(24)   # 1.10.14：26→24，省 2px 给昵称
        # ★ 下拉列表宽度必须**单独撑开**（§2.34 用户实测"所有状态选项都看不见"）：
        #   combo 本身只有 26px（只够"在线"两个字，▾ 是旁边独立标签），
        #   而 Qt 默认让 popup 跟控件同宽 → 列表里每一项文字全被省略成 "…"。
        #   popup 用的是 view 的尺寸提示，所以直接给 view 一个最小宽度。
        self.status_combo.view().setMinimumWidth(120)
        # 原版"在线"那一行只有 ~14px 高，QComboBox 默认 22px 会把整行顶高，
        # 连带把下面的签名推下去。
        self.status_combo.setFixedHeight(16)
        self.status_combo.setToolTip(tr("我的在线状态"))
        self.status_combo.currentIndexChanged.connect(self._on_status_combo)
        row.addWidget(self.status_combo)

        self.status_arrow = QLabel("▾")
        self.status_arrow.setObjectName("statusArrow")
        self.status_arrow.setFixedWidth(6)    # 1.10.14：7→6，省 1px 给昵称
        self.status_arrow.setToolTip(tr("我的在线状态"))
        row.addWidget(self.status_arrow)

        self.me_name = QLabel()
        self.me_name.setObjectName("meName")
        # ★ 1.10.14（用户 2026-12-12，Linux 昵称显示不全）：原来用 RichText，
        #   RichText 的 sizeHint 就是**整串文字的宽度**，面板窄到 205px 时
        #   这一行放不下，Qt 只能把标签右边缘裁掉 —— 表现就是"昵称被切一半"。
        #   改纯文本（颜色/字重由 QSS `QLabel#meName` 给）+ 允许压缩，
        #   再按可用宽度做省略号，用户至少能看出"名字长被省略"。
        self.me_name.setTextFormat(Qt.PlainText)
        self.me_name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.me_name.setMinimumWidth(0)
        # 宽度是**布局算完才有**的：setText 那一刻 width() 还是 0，
        # 所以监听它自己的 Resize 再做省略，而不是只在赋值时算一次。
        self.me_name.installEventFilter(self)
        row.addWidget(self.me_name, 1)

        column.addLayout(row)

        self.signature_edit = QLineEdit()
        self.signature_edit.setObjectName("signatureEdit")
        self.signature_edit.setPlaceholderText(tr("请输入个性签名"))
        # 别写"广播给所有人"：签名是搭在 SENDMSG 的扩展段里走的
        # （见 service._build_extension_segment），对方要等你发一条消息才会更新。
        self.signature_edit.setToolTip(tr("按回车保存个性签名（随下一条消息带给对方）"))
        self.signature_edit.returnPressed.connect(self._save_signature)
        column.addWidget(self.signature_edit)
        #: 上一次**由程序写进去**的签名值。
        #: 用来判断"用户有没有自己动过"：只要输入框内容还等于这个值，
        #: 就说明用户没改过，可以安全回填；一旦不等，就当成用户正在输入，别去覆盖。
        #: （不能用 ``hasFocus()`` —— 窗口不在前台时它永远为 False。）
        self._signature_shown = ""
        # 旧名字保留：换肤/刷新路径里还在用
        self.me_signature = self.signature_edit

        grid.addLayout(column, 0, 1)
        grid.setColumnStretch(1, 1)

        # 原版在头像正下方左对齐显示「在线数:N」（好友树里的在线人数）
        self.online_count = QLabel(tr("在线数:0"))
        self.online_count.setObjectName("onlineCount")
        grid.addWidget(self.online_count, 1, 0, 1, 2, Qt.AlignLeft | Qt.AlignBottom)

        # 原版右上角有一颗"太阳 + 云 + 绿色加号"的天气图标（§2.18 实测
        # x183..205 / y45..80）。它不在任何菜单里、点不开，纯装饰，
        # 但原版有 —— 直接贴抠出来的位图。
        weather = icons.bitmap("weather")
        if weather is not None:
            self.weather_label = QLabel()
            self.weather_label.setPixmap(weather)
            self.weather_label.setToolTip(tr("天气"))
            grid.addWidget(
                self.weather_label, 0, 2, 2, 1,
                Qt.AlignTop | Qt.AlignRight,
            )
        return header

    def _avatar_clicked(self, event) -> None:  # noqa: ARG002
        """点头像 = 打开设置窗（照原版）。"""
        self._open_settings()

    # ---- 提示条 ----

    def _build_notice_bar(self) -> QWidget:
        """原版顶部那条淡黄提示条（§2.15 采样）。

        原版的样子是：``提示:`` 用深红 + 纯红下划线的可点链接 + 右侧一个小叉，
        底色是**淡黄 #f0f0c0**（不是绿），整条高 13px。左边**没有**灯泡图标。
        """
        bar = QFrame()
        bar.setObjectName("noticeBar")
        self.notice_bar = bar
        row = QHBoxLayout(bar)
        row.setContentsMargins(3, 1, 0, 1)
        row.setSpacing(0)

        self.notice_label = QLabel()
        self.notice_label.setObjectName("noticeText")
        self.notice_label.setTextFormat(Qt.RichText)
        self.notice_label.setText(
            tr('提示:<a href="#notice" style="color:%s;">点击查看此版本的更新内容!</a>')
            % self.theme.palette.notice_link_c
        )
        # 原版这一行是**单行**的（字号只有 ~9px）。不换行 + 小字号，
        # 否则 205px 窗口里必然折成两行，比原版多占一行高度。
        self.notice_label.setWordWrap(False)
        font = self.notice_label.font()
        font.setPointSizeF(6.2)
        self.notice_label.setFont(font)
        self.notice_label.setOpenExternalLinks(False)
        self.notice_label.linkActivated.connect(lambda _="": self._show_changelog())
        self.notice_label.setCursor(Qt.PointingHandCursor)
        row.addWidget(self.notice_label, 1)

        close = QToolButton()
        close.setObjectName("noticeClose")
        close.setAutoRaise(True)
        close.setFixedSize(10, 10)
        close.setToolTip(tr("关闭提示"))
        close.setIcon(icons.icon("close", self.theme.palette.notice_fg_c))
        close.setIconSize(QSize(8, 8))
        close.setCursor(Qt.PointingHandCursor)
        close.clicked.connect(bar.hide)
        row.addWidget(close, 0, Qt.AlignTop)
        self._notice_icon = None
        self._notice_close = close
        # §2.18：原版本机实测**看不到**这条提示条 —— 它只在服务器推了公告时才出现
        # （虚机里那台因为没点掉"更新内容"公告，所以一直显示）。
        # 复写版没有公告源，所以默认隐藏，别再占一条 13px 的横条。
        bar.hide()
        return bar

    def _show_changelog(self) -> None:
        """提示条上那条红链接 —— 现在只收起提示条，不再打开应用内教程。"""
        self.notice_bar.hide()

    # ---- 搜索行 ----

    def _build_top_edge(self) -> QWidget:
        """窗口最上面那 2px 边框线（§2.19 实测：y0 `#4b927a`、y1 `#9decd1`）。

        原版是 Delphi 位图皮肤的窗口边框；复写版是无边框窗口，不补这两行
        窗口顶边就是"糊"的。颜色写死在 QSS 里（`QFrame#topEdge`），因为它
        属于窗口边框、不属于任何一套皮肤的可换色分区。
        """
        edge = QFrame()
        edge.setObjectName("topEdge")
        edge.setFixedHeight(2)
        self.top_edge = edge
        return edge

    def _build_search_row(self) -> QWidget:
        box = QFrame()
        box.setObjectName("searchBox")
        row = QHBoxLayout(box)
        # 原版放大镜在客户区 x5、占位文案从 x19 开始（§2.18 实测）——
        # 别在这里再叠一层外边距，会整体右移十几像素。
        row.setContentsMargins(4, 0, 6, 0)
        row.setSpacing(3)
        self._search_row_layout = row
        self._search_box = box

        self.search_icon = QLabel()
        # 必须显式透明：全局 QSS 会给 QWidget 铺 window_bg，
        # 那会在白底搜索框上压出一个浅灰方块（§2.19 实测踩过）。
        self.search_icon.setObjectName("searchIcon")
        _glass = icons.bitmap("search-glass")
        if _glass is not None:
            self.search_icon.setPixmap(_glass)
        else:
            self.search_icon.setPixmap(
                icons.pixmap("search", self.theme.palette.text_muted, 14)
            )
        row.addWidget(self.search_icon)

        self.peer_tree.search.setFrame(False)
        # 占位文案原版是**浅灰**（§2.19 取样 (176,176,176)）；Qt 默认按文字色
        # 派生出来的一档更深（实测 (143,143,143)），所以在调色板里钉死。
        placeholder = self.peer_tree.search.palette()
        placeholder.setColor(QPalette.PlaceholderText, QColor(176, 176, 176))
        self.peer_tree.search.setPalette(placeholder)
        row.addWidget(self.peer_tree.search, 1)

        wrapper = QWidget()
        wrap_layout = QVBoxLayout(wrapper)
        # 原版提示条下面只有 3px 空隙、搜索框本身 22px 高（§2.15）
        wrap_layout.setContentsMargins(0, 3, 0, 1)
        wrap_layout.setSpacing(0)
        wrap_layout.addWidget(box)
        self._search_wrap = wrapper
        self._search_wrap_layout = wrap_layout
        return wrapper

    # ---- 图标行 ----

    def _icon_button(self, row, name: str, tip: str, slot, *,
                     muted: bool = False, asset: Optional[str] = None) -> QToolButton:
        """造一个无文字的小图标按钮并登记进 ``_main_icons`` 以便换肤时重画。

        **不负责**把按钮加进布局 —— 图标行是一排（``row.addWidget``）、
        底部是两行网格（``grid.addWidget(btn, r, c)``），由调用方自己放。

        ``asset`` 给了就用**原版抠出来的位图**（§2.18）；位图不存在时自动
        回退到自绘图标。自绘图标是位图、颜色在生成时就固化了 —— 换肤必须
        整批重建，不然深色皮肤上就会残留一排黑色描边，等于看不见。
        """
        btn = QToolButton()
        btn.setAutoRaise(True)
        btn.setToolTip(tip)
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(lambda _=False, s=slot: s())
        self._main_icons.append((btn, name, muted))
        if asset:
            self._icon_assets[btn] = asset
        self._apply_icon(btn, name, muted)
        return btn

    def _apply_icon(self, btn: QToolButton, name: str, muted: bool,
                    active: bool = False) -> None:
        """按皮肤给一个工具按钮上图标：有原版位图就优先用位图。"""
        asset = self._icon_assets.get(btn)
        if asset:
            px = icons.bitmap(asset)
            if px is not None:
                btn.setIcon(icons.bitmap_icon(asset))
                btn.setIconSize(px.size())
                return
        p = self.theme.palette
        if getattr(p, "is_apple", False):
            # Apple 格局：图标一律单色线稿 —— 未选中=次要灰，当前视图=强调蓝，
            # 左下主菜单钮坐在实心蓝圆上 = 用 on_primary 反白。
            if btn is getattr(self, "me_button", None):
                btn.setIcon(icons.icon(name, p.on_primary_c,
                                       hover_color=p.on_primary_c))
            elif active:
                btn.setIcon(icons.icon(name, p.primary, hover_color=p.primary))
            else:
                btn.setIcon(icons.icon(name, p.text_muted, hover_color=p.primary))
            return
        btn.setIcon(
            icons.icon(
                name,
                p.text_muted if muted else p.text,
                hover_color=p.primary,
            )
        )

    def _refresh_main_icons(self) -> None:
        active_btn = None
        for btn in getattr(self, "icon_tabs", []):
            if btn.objectName() == "iconTabActive":
                active_btn = btn
        for btn, name, muted in self._main_icons:
            self._apply_icon(btn, name, muted, active=(btn is active_btn))

    def _build_icon_bar(self) -> QWidget:
        """原版那一排**无文字**的小图标（浅色底，各占 1/4 宽）。

        §2.18 用 `tools/win_drive.py` 逐颗点开实测过，这 4 颗**不是菜单**，
        而是**切换主窗内容视图**：

        ======  ==========================  ==============================
        位置    原版（点开后的实测结果）      复写版
        ======  ==========================  ==============================
        1       联系人                      好友树（默认视图）
        2       群                          群列表（空时一行"创建或搜索群(双击)"）
        3       最近联系人                  最近联系人列表
        4       飞秋空间                    飞秋空间占位页
        ======  ==========================  ==============================

        原版图标行 34px 高，4 颗**均分整个宽度**（209px 窗口时中心在
        x=25/75/125/174，窗口拉宽到 316 后自动摊成 38/116/193/269）。
        """
        bar = QFrame()
        bar.setObjectName("iconBar")
        self.icon_bar = bar
        bar.setFixedHeight(32)
        row = QHBoxLayout(bar)
        # 原版 4 颗的中心在 x25/75/125/175 —— 也就是格宽 **50px**、右边留 5px，
        # 不是把 205 四等分（四等分是 51.25，后面几颗会依次右偏 3~4px）。
        # §2.19 逐像素复核：原版这一整块是 **y126..157（32px）**，
        # 且**激活格的高亮底铺满整块 32px**（不上下留边），
        # 紧接着 y158 是一条 1px 的 `#89e8c8` 分隔线，y159 起才是好友树。
        # 所以按钮高度 = 整块高度，布局边距写 0。
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self.icon_tabs: list[QToolButton] = []
        entries = [
            ("message", "tab-contacts", tr("联系人"), 0),
            ("chat-group", "tab-group", tr("群"), 1),
            ("recent", "tab-recent", tr("最近联系人"), 2),
            ("globe", "tab-space", tr("空间"), 3),
        ]
        for i, (name, asset, tip, page) in enumerate(entries):
            btn = self._icon_button(
                row, name, tip, lambda _=False, p=page: self._switch_view(p),
                asset=asset,
            )
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            btn.setFixedHeight(32)
            if not icons.has_bitmap(asset):
                btn.setIconSize(QSize(26, 26))
            row.addWidget(btn, 1)
            self.icon_tabs.append(btn)
        # ★ 1.7.8：第 2 颗「群」照原版带**小箭头** —— 官方说明方式一就是
        #   "点击主界面群栏目的**小箭头**，在弹出菜单里选择新建群"。
        #   `MenuButtonPopup` 的语义正好是：点图标主体 = 切视图（原版点图标
        #   也是切到群栏目），点右边那条小箭头 = 弹菜单。别改成 InstantPopup，
        #   那样整颗按钮都会变成"只会弹菜单"，切视图的功能就没了。
        if len(self.icon_tabs) > 1:
            self.icon_tabs[1].setMenu(self._build_group_menu())
            self.icon_tabs[1].setPopupMode(QToolButton.MenuButtonPopup)
            self.icon_tabs[1].setToolTip(tr("群（点右边小箭头可新建群 / 搜索群）"))
        self._set_active_tab(0)
        return bar

    def _set_active_tab(self, index: int) -> None:
        """给当前视图对应的那颗图标加"选中"态（原版是更亮的底 + 细边框）。"""
        for i, btn in enumerate(getattr(self, "icon_tabs", [])):
            btn.setObjectName("iconTabActive" if i == index else "iconTab")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if getattr(self.theme.palette, "is_apple", False):
            # Apple 格局下当前视图的图标要换成强调蓝，所以跟着重刷一遍
            names = {b: (n, m) for b, n, m in self._main_icons}
            for i, btn in enumerate(self.icon_tabs):
                name, muted = names.get(btn, ("message", False))
                self._apply_icon(btn, name, muted, active=(i == index))

    def _switch_view(self, index: int) -> None:
        """切换主窗内容视图（图标行 4 颗）。"""
        if not hasattr(self, "body"):
            return
        self.body.setCurrentIndex(index)
        self._set_active_tab(index)
        # 换到"联系人"以外的视图时，把搜索框的过滤规则也一起换掉
        if index == 0:
            self.peer_tree.search.setPlaceholderText(tr("搜索好友...."))
        elif index == 1:
            self.peer_tree.search.setPlaceholderText(tr("搜索群...."))
        elif index == 2:
            self.peer_tree.search.setPlaceholderText(tr("搜索最近联系人...."))
        else:
            self.peer_tree.search.setPlaceholderText(tr("搜索好友...."))
        if index == 2:
            self._reload_recent_view()

    # ---- 图标行另外 3 个视图（原版实测存在，复写版做等价占位） ----

    def _build_group_view(self) -> QWidget:
        """「群」视图 —— 第一行固定「创建或搜索群(双击)」，下面才是各个群（1.7.8）。

        官方说明（`docs/feiq18-official/30.txt`）给了**两条入口**，两条指向
        同一个菜单：

          方式一 点击主界面群栏目的**小箭头** → 菜单里选「新建群」；
          方式二 进入群栏目面板，**双击**列表中的「创建或搜索群」→ 同一个菜单。

        ★ 1.7.8 之前这里只有那一行、而且**从不刷新** —— 新建的群在主窗里根本
        看不见；双击只是直接甩一个群聊窗，动作与原版不符（用户原话：
        「建群的动作和原版不符，效果也不对」）。
        """
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.group_list = QListWidget()
        self.group_list.setObjectName("groupList")
        # ★ 1.8.5：原版群视图成员行右边没显示全的是 **IP**，靠底部横向滚动条
        #   看全。别用省略号吃掉，也别让 item 宽度被 viewport 压死。
        self.group_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.group_list.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.group_list.setTextElideMode(Qt.ElideNone)
        # 单击群名展开/收起「群内组织」（默认收起，1.8.9）；双击仍是开群聊窗。
        self.group_list.itemClicked.connect(self._on_group_item_clicked)
        self.group_list.itemDoubleClicked.connect(self._group_item_activated)
        self.group_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.group_list.customContextMenuRequested.connect(self._show_group_view_menu)
        lay.addWidget(self.group_list)
        self._reload_group_view()
        return page

    def _reload_group_view(self) -> None:
        """按当前群表重填「群」视图（1.7.8）。

        第一行是原版那句 ``创建或搜索群(双击)``（半角括号，照字符串表 7387 行），
        它的 ``UserRole`` 是**空串** —— 双击它走"弹菜单"，双击真正的群行走"开群"。
        """
        if not hasattr(self, "group_list"):
            return
        try:
            registry = self.app.engine.groups()
        except Exception:      # 引擎还没起/已停：列表空着也比抛异常好
            registry = []
        self.group_list.clear()
        head = QListWidgetItem(GROUP_CREATE_ROW)
        head.setIcon(icons.icon("chat-group", self.theme.palette.peer_fg))
        head.setData(Qt.UserRole, "")
        head.setToolTip(tr("双击 = 新建群 / 搜索群（与原版同一个菜单）"))
        self.group_list.addItem(head)

        expanded = self._expanded_group_ids()
        for group in registry:
            gid = str(group.get("id") or "")
            # 原版群节点只有群名（人数在展开的成员里），别自己加 "(n 人 · 在线 m)"。
            item = QListWidgetItem(str(group.get("name") or ""))
            item.setIcon(icons.icon("chat-group", self.theme.palette.peer_fg))
            item.setData(Qt.UserRole, gid)
            notice = str(group.get("notice") or "").strip()
            item.setToolTip(
                (notice + "\n\n" if notice else "")
                + "单击群名展开 / 收起「群内组织」"
            )
            self.group_list.addItem(item)

            # ★ 1.8.9：**默认收起**。用户明确要求「组织不是默认就展开的，
            #   单击群名字才展开」—— 以前这里无条件把「群内组织 + 成员」平铺
            #   进去，群一多整个列表就被撑爆了。展开状态记在
            #   ``self._expanded_groups``，重刷列表后仍然保留。
            if gid in expanded:
                self._insert_group_children(
                    self.group_list.count(), gid, group
                )

    def _expanded_group_ids(self) -> set:
        """哪些群在群视图里是展开的（进程内状态，重刷列表不丢）。"""
        ids = getattr(self, "_expanded_groups", None)
        if ids is None:
            ids = set()
            self._expanded_groups = ids
        return ids

    def _insert_group_children(self, index: int, gid: str, group: dict) -> int:
        """在 ``index`` 处插入「群内组织 + 成员行」，返回插入的行数。

        用 ``insertItem`` 而不是重刷整个列表：双击群行时 Qt 传进来的
        ``QListWidgetItem`` 指针必须保持有效，整表 ``clear()`` 会把它删掉。
        """
        from .group_panels import add_member_row, group_member_entries

        org = QListWidgetItem("    ├─ 群内组织")
        org.setData(Qt.UserRole, gid)
        self.group_list.insertItem(index, org)

        rows = group_member_entries(self.app, group)
        pos = index + 1
        for n, entry in enumerate(rows):
            branch = "└─" if n == len(rows) - 1 else "├─"
            # entry["text"] = ``名字(MAC) (主机) IP`` —— IP 在最后，
            # 行宽按字宽钉住，靠底部横向滚动条拖过去看全。
            text = f"    │   {branch} {entry['text']}"
            leaf = add_member_row(self.group_list, text, entry["ip"], index=pos)
            leaf.setData(Qt.UserRole, gid)
            pos += 1
        return 1 + len(rows)

    def _on_group_item_clicked(self, item) -> None:
        """单击群名：展开 / 收起「群内组织」（默认收起，1.8.9 用户要求）。

        只动**这一个群**的子行，不整表重刷 —— 否则双击群行时传进来的 item
        指针会失效。成员行 / 「群内组织」行 / 首行都不响应。
        """
        if str(item.data(Qt.UserRole + 1) or "").strip():
            return                      # 成员行：双击才开单聊
        gid = str(item.data(Qt.UserRole) or "")
        if not gid:
            return                      # 「创建或搜索群(双击)」行
        if item.text().startswith("    "):
            return                      # 「群内组织」那行本身
        expanded = self._expanded_group_ids()
        row = self.group_list.row(item)
        if gid in expanded:
            expanded.discard(gid)
            i = row + 1
            while i < self.group_list.count():
                nxt = self.group_list.item(i)
                if str(nxt.data(Qt.UserRole) or "") != gid:
                    break
                self.group_list.takeItem(i)
            return
        expanded.add(gid)
        group = None
        try:
            group = next(
                (g for g in self.app.engine.groups()
                 if str(g.get("id") or "") == gid),
                None,
            )
        except Exception:               # 引擎没起：不展开，但不该炸
            group = None
        if group is not None:
            self._insert_group_children(row + 1, gid, group)

    def _build_invite_box(self, sender: str, invite, group_name: str):
        """拼出「XX 邀请你加入群」那个框，返回 ``(box, 加入按钮)``。

        单独拆出来只为一件事：**让"置顶"这件事可测**。`_on_group_invite` 里
        `exec()` 会阻塞到用户点按钮，测试没法跑；拿到 box 之后就能直接断言
        `windowFlags()` 里有没有 `WindowStaysOnTopHint`（§2.110）。
        """
        box = QMessageBox(self)
        box.setWindowTitle(tr("加群邀请"))
        box.setIcon(QMessageBox.Question)
        box.setText(tr('{0} 邀请你加入群「{1}」。').format(sender, group_name))
        info = [tr('群号码：{0}').format(invite.number)]
        if invite.owner_display:
            info.append(tr('群主：{0}').format(invite.owner_display))
        info.append("")
        info.append("加入后可以在左侧「群」视图里打开它。")
        box.setInformativeText("\n".join(info))
        join_btn = box.addButton("加入", QMessageBox.AcceptRole)
        box.addButton("不加", QMessageBox.RejectRole)
        box.setDefaultButton(join_btn)
        return box, join_btn

    def _on_group_invite(self, invite, ip: str) -> None:
        """收到别人的加群邀请：问一句要不要加入（§2.90）。

        ★ 群资料（群号 / 群名 / 群主）全在这条报文里，是本版**唯一**能拿到
        原版群真名的机会 —— 群消息本身只带群标识，不带群名。所以这里一旦
        接受，就把群名和群号码一起落到本地群表，而不是建一个"原版群 xxxx"。

        ★ 文案说明：原版的邀请框没有实测到（要另一台机器配合），这里的措辞
        是本版自己的，不冒充原版原文。
        """
        peer = None
        try:
            peer = self.app.peer(ip)
        except Exception:      # 引擎没起：名字退化成 IP，不该因此吞掉邀请
            peer = None
        sender = (getattr(peer, "name", "") or "").strip() or ip
        group_name = (invite.name or "").strip() or tr('群 {0}').format(invite.number)

        # ★★ 1.8.24（§2.112）：**已经在这个群里就不弹框**。
        #
        #   用户实测：复刻版建群 → 邀请原版 → 原版进群后**反过来又给复刻版发
        #   了一条入群邀请**，复刻版就弹框问"XX 邀请你加入群 tt113"——那个群
        #   是复刻版自己建的，问这一句毫无意义，还容易被误点成"加入"。
        #
        #   原版把邀请当成"群资料分发"在用（群主点一次邀请，就是给每个人发
        #   一份 617 字节的群资料），所以成员之间互相回灌是常态，不是异常。
        #   本版的处理：**只吸收资料，不问人**（群名/群号/成员照常更新，
        #   状态栏给一句话，日志留痕）。
        already = None
        try:
            already = groups_mod.find_by_wire(
                self.app.engine.groups(), invite.wire_gid
            )
        except Exception:          # noqa: BLE001 - 引擎没起：当成"不在群里"
            already = None
        if already is not None:
            self._absorb_group_invite(invite, ip, already, sender)
            return

        box, join_btn = self._build_invite_box(sender, invite, group_name)
        # ★★ 1.8.22：这个框必须**当场看得见**。
        #
        #   用户实测："原版通过管理成员邀请复刻版，复刻版当场没反应，过了一会
        #   又弹出了邀请框，重复这个动作又不出了。" 三次现象是同一个根因：
        #   `QMessageBox.exec()` 建的是**普通模态框**，Windows 只允许**前台进程**
        #   抢焦点，我们不是前台（用户在操作原版）时它只会被**排到原版窗口后面**
        #   —— 框其实已经建出来了，用户看不见，等切窗口才露出来。
        #   而它的 `exec()` 会一直挂着，期间原版每 4 秒重发的邀请全被去重挡掉，
        #   用户再点一次也是"没反应"。
        #
        #   三件事一起做才有效：置顶（压过原版窗口）、raise+activate（要焦点）、
        #   `alert()`（拿不到焦点时闪任务栏按钮——这是 Windows 给非前台进程的
        #   唯一提示手段，原版自己也是这么弹的）。
        if self.isMinimized():
            self.showNormal()   # 父窗最小化时子对话框不会显示，先还原
        show_on_top(box, self)
        box.exec()
        if box.clickedButton() is not join_btn:
            return

        # ★ 1.8.21：**已经在群里**要如实说。原版把同一个人重新邀请进一个他
        #   本来就在的群时，本地名单一条都不会变；以前这里只提示"已加入群"，
        #   用户看到的是"点了加入、列表里什么都没动"（其实是本来就在）。
        #   ★ 1.8.24：这条**基本走不到了** —— 已在群里的邀请在弹框之前就被
        #   `_absorb_group_invite()` 接走了，留着只是兜底（比如弹框期间群被
        #   别处加了进来）。所以这里不再重复查 `already`。
        try:
            group = self.app.engine.accept_group_invite(invite, ip)
        except Exception as exc:  # noqa: BLE001 - 入群失败要说出来，不能静默
            # 本文件没有模块级 logger（别写 `log.xxx`，那会 NameError，
            # 而且只在异常分支炸 = 静默）。跟文件里其他地方保持同一写法。
            logging.getLogger("linx.ui").exception("接受加群邀请失败")
            QMessageBox.warning(self, tr("加群失败"), tr('没能加入这个群：{0}').format(exc))
            return
        # groups_changed 也会刷一次；这里再刷一次是为了让用户立刻看到新群
        self._reload_group_view()
        self.status_left.setText(tr('已加入群「{0}」').format(group.get('name', '')))

    def _absorb_group_invite(self, invite, ip: str, group: dict, sender: str) -> None:
        """**已经在群里**时收到邀请：只同步群资料，不弹框（§2.112）。

        原版把"邀请"当群资料分发用 —— 群主点一次邀请，就是给每个成员发一份
        617 字节的群资料。所以成员之间互相回灌是常态：复刻版建群、邀请原版、
        原版进群之后会反过来给复刻版发一条同样的邀请。以前这里照样弹框，
        用户看到的是"我自己建的群，怎么还问我加不加入"。

        处理原则：**资料照收，人不问**。
        """
        before = (group.get("name", ""), group.get("no", ""))
        try:
            updated = self.app.engine.accept_group_invite(invite, ip)
        except Exception:          # noqa: BLE001 - 打包版槽异常完全静默，必须自己记
            logging.getLogger("linx.ui").exception(
                "已在群中，但群资料更新失败（群 %s）", invite.wire_gid
            )
            return
        after = (updated.get("name", ""), updated.get("no", ""))
        logging.getLogger("linx.ui").info(
            "已在群「%s」(%s) 中，收到 %s 的邀请只作群资料同步，不弹框",
            after[0], after[1], sender,
        )
        if after != before:
            self.status_left.setText(tr('群「{0}」资料已更新').format(after[0]))

    def _group_item_activated(self, item) -> None:
        """双击「群」视图一行：成员行开**单聊**，群行开群聊，首行弹菜单。

        ★ 1.8.5：原版双击成员就是和那个人私聊；IP 单独存在 ``UserRole+1``，
        不能只看 ``UserRole``（那里放的是群 id，会把成员行也开成群聊窗）。
        """
        ip = str(item.data(Qt.UserRole + 1) or "").strip()
        if ip:
            self.open_chat(ip)
            return
        gid = str(item.data(Qt.UserRole) or "")
        if gid:
            self.open_group_chat(gid)
            return
        rect = self.group_list.visualItemRect(item)
        self._show_group_view_menu(rect.center())

    def _build_group_menu(self) -> QMenu:
        """群栏目菜单 —— **4 项**，名字与顺序照原版实测（§2.85）。

        取证：点群图标右侧那个 ▼ 弹出的菜单是 120x100，四行、行高 24、
        文字左边距 34，依次是 ``新建群 / 搜索群 / 导出群信息 / 导入群信息``，
        而且**双击「创建或搜索群(双击)」弹的是同一张菜单**（两张截图逐像素
        相同）。1.7.8 那版只有两项，是照官方说明的文字猜的 —— 官方那页只提了
        建群和搜索群，没提导入导出。
        """
        menu = QMenu(self)
        menu.addAction(tr("新建群"), self._new_group_from_main)
        search = menu.addAction(tr("搜索群"))
        search.setEnabled(False)
        search.setToolTip(tr("搜索群要连服务器，复写版没有服务器"))
        menu.addAction(tr("导出群信息"), self._export_groups)
        menu.addAction(tr("导入群信息"), self._import_groups)
        return menu

    def _export_groups(self) -> None:
        """「导出群信息」——原版把群列表导出成文件交给对方导入。

        原版导出的文件格式没有公开，这里导 JSON：字段就是我们群表里那些
        （``model.groups.normalize`` 认的键），导入时能原样吃回来。
        """
        import json

        from PySide6.QtWidgets import QFileDialog, QMessageBox

        groups = [dict(g) for g in self.app.engine.groups()]
        if not groups:
            QMessageBox.information(self, tr("导出群信息"), tr("现在还没有群。"))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("导出群信息"), tr("群信息.json"), "JSON 文件 (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(groups, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
            QMessageBox.warning(self, tr("导出群信息"), tr('写不进去：{0}').format(exc))
            return
        QMessageBox.information(self, tr("导出群信息"), tr('已导出 {0} 个群。').format(len(groups)))

    def _import_groups(self) -> None:
        """「导入群信息」——读回来按群号合并，同号的更新、不同号的新增。"""
        import json

        from PySide6.QtWidgets import QFileDialog, QMessageBox

        from ..model import groups as groups_mod

        path, _ = QFileDialog.getOpenFileName(
            self, tr("导入群信息"), "", "JSON 文件 (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("导入群信息"), tr('读不出来：{0}').format(exc))
            return
        incoming = groups_mod.normalize(data if isinstance(data, list) else [])
        if not incoming:
            QMessageBox.warning(self, tr("导入群信息"), tr("这个文件里没有群。"))
            return
        registry = self.app.engine.groups()
        added = 0
        updated = 0
        for item in incoming:
            exist = groups_mod.find(registry, item["id"])
            if exist is None:
                item["id"] = groups_mod.new_group_id()
                registry.append(item)
                added += 1
            else:
                exist.update(item)
                updated += 1
        self.app.update_settings(chat_groups=[dict(g) for g in registry])
        self.app.groupsChanged.emit()
        QMessageBox.information(
            self, tr("导入群信息"), tr('新增 {0} 个群，更新 {1} 个群。').format(added, updated)
        )

    def _show_group_view_menu(self, pos) -> None:
        """群视图右键：点在**群名**上给原版那张 6 项菜单，点空白给建群菜单。

        ★ 1.8.18（§2.106）：用户给了原版截图 —— 右键群名弹出
        ``发群组消息 / 给群组成员发送文件 / 修改群组资料 / 成员管理 /
        群消息设置▸ / ── / 退出该群``。以前这里不分青红皂白只弹建群那 4 项，
        等于**群名右键根本没有群级操作**（用户原话："复刻版没有原版这种
        右键点击群名字退出该群的菜单和对应的功能"）。
        """
        item = self.group_list.itemAt(pos)
        gid = ""
        if item is not None:
            gid = str(item.data(Qt.UserRole) or "").strip()
        if gid:
            self.group_list.setCurrentItem(item)
            menu = self._build_group_node_menu(gid)
        else:
            menu = self._build_group_menu()
        menu.exec(self.group_list.viewport().mapToGlobal(pos))

    def _build_group_node_menu(self, group_id: str) -> QMenu:
        """「右键群名」菜单 —— 动作全部落到**群聊窗**上（单一实现，不分叉）。

        为什么要借群聊窗：``修改群组资料`` / ``成员管理`` / ``群消息设置`` /
        ``给群组成员发送文件`` / ``退出该群`` 这几件的实现都在
        :class:`~linx.ui.group_chat.GroupChatWindow` 里，而且它们都作用在
        "当前选中的群"上。主窗口这边先 ``open_group_chat(gid)`` 把它选中，
        再调对应方法 —— 两边行为永远一致，不会出现两套逻辑各自跑偏。
        原版也是这个结构：这些对话框都挂在群窗口上。
        """
        from .group_chat import build_group_node_menu, leave_group_dialog

        group = None
        try:
            group = groups_mod.find(self.app.engine.groups(), group_id)
        except Exception:                     # noqa: BLE001 - 引擎没起
            group = None

        def _win():
            win = self.open_group_chat(group_id)
            return win

        def _chat() -> None:
            win = _win()
            edit = getattr(win, "input_edit", None)
            if edit is not None:
                edit.setFocus()

        def _option(key: str, checked: bool) -> None:
            win = _win()
            setter = getattr(win, "_set_group_msg_option", None)
            if setter is not None:
                setter(key, checked)

        def _leave() -> None:
            """★ 1.8.24（§2.112）：退群**不许弹群聊窗**。

            以前这里写的是 ``_win().leave_group()``，而 ``_win()`` 就是
            ``open_group_chat()`` —— 于是右键点「退出该群」，先给你冒出一个
            群聊窗口，再在上面问"要退出吗"（用户原话："退出群聊不要弹出
            群聊窗口"）。退群不需要窗口，走模块级的核心动作即可；
            万一群聊窗本来就开着这个群，退完把它关掉。
            """
            if group is None:
                return
            ok, notified = leave_group_dialog(self.app, group, self)
            if not ok:
                return
            self.status_left.setText(
                tr('已退出群「{0}」').format(group.get('name', ''))
                + ("" if notified else tr("（未能通知其他成员）"))
            )
            win = getattr(self, "_group_window", None)
            if win is not None and getattr(win, "_group_id", "") == group_id:
                win.close()

        return build_group_node_menu(
            self,
            group,
            on_chat=_chat,
            on_files=lambda: _win().send_files_to_members(),
            on_profile=lambda: _win().edit_profile(),
            on_members=lambda: _win().edit_members(),
            on_option=_option,
            on_leave=_leave,
        )

    def _new_group_from_main(self) -> None:
        """从主界面建群：**只弹「新建群」对话框**，不打开群聊窗。

        1.7.11 及以前这里先 ``open_group_chat()`` 再调它的 ``new_group()``，
        于是点一次「新建群」会先冒出一个空荡荡的群聊窗口（用户截图问
        "这个窗口弹出来的意义是什么"）。原版实测（§2.85 ⑥）是：点确定后
        对话框关掉、主窗群列表多一行，**根本不打开**群窗口。
        """
        from .group_chat import create_group_via_dialog

        group = create_group_via_dialog(
            self.app, self, notify=self.status_left.setText
        )
        if group is None:
            return
        self._reload_group_view()
        for row in range(self.group_list.count()):
            if self.group_list.item(row).data(Qt.UserRole) == group["id"]:
                self.group_list.setCurrentRow(row)
                break

    def _build_recent_view(self) -> QWidget:
        """「最近联系人」视图 —— 原版列出最近聊过的人，每行右侧一个「记录」链接。"""
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.recent_list = QListWidget()
        self.recent_list.setObjectName("recentList")
        self.recent_list.itemDoubleClicked.connect(self._recent_activated)
        lay.addWidget(self.recent_list)
        return page

    def _build_space_view(self) -> QWidget:
        """「飞秋空间」视图 —— 原版是个网页容器（实测显示 `<% Response.Redirect ... %>`）。

        复写版没有服务器，给一个同尺寸的说明页。
        """
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(8, 8, 8, 8)
        label = QLabel(tr("空间需要连接服务器，复写版暂不支持。"))
        label.setWordWrap(True)
        label.setObjectName("spaceHint")
        lay.addWidget(label)
        lay.addStretch(1)
        return page

    def _reload_recent_view(self) -> None:
        """按聊天记录刷新「最近联系人」列表。"""
        self.recent_list.clear()
        try:
            ips = self.app.recent_peers()
        except Exception:
            ips = []
        for ip in ips:
            peer = self.app.engine.service.peers.get(ip)
            name = getattr(peer, "name", "") or ip
            host = getattr(peer, "host", "") or ""
            text = f"{name}({host})" if host else name
            item = QListWidgetItem(text)
            item.setIcon(icons.icon("person", self.theme.palette.peer_fg))
            item.setData(Qt.UserRole, ip)
            self.recent_list.addItem(item)
        if self.recent_list.count() == 0:
            hint = QListWidgetItem(tr("（还没有聊过天）"))
            hint.setFlags(Qt.NoItemFlags)
            self.recent_list.addItem(hint)

    def _recent_activated(self, item) -> None:
        ip = item.data(Qt.UserRole)
        if ip:
            self.open_chat(str(ip))


    def _build_tool_menu(self) -> QMenu:
        """图标行第 3 颗的菜单 —— 条目与顺序照原版（§2.17 从虚机原版抄下来）。

        原版菜单里有一行**绿色的分区标题**「图标显示设置」（不可点，只作小标题），
        这里用一个 disabled 的动作等价还原。
        """
        menu = QMenu(self)
        # ★ 1.9.37（§2.186）：原来「风格设置…」弹的是**系统设置对话框**、
        #   「皮肤颜色设置…」反而弹的也是它 —— 两行都指错了地方。现在
        #   「风格设置」是**皮肤列表子菜单**（与标题栏那颗 T 恤同一份条目），
        #   「皮肤颜色设置…」= 皮肤包导入/导出（在设置对话框里）。
        style = self._skin_menu(menu)
        style.setTitle(tr("风格设置"))
        menu.addMenu(style)
        _add(menu, tr("皮肤颜色设置…"), None, self._open_settings)
        _add(menu, tr("界面设置…"), None, self._open_settings)
        menu.addSeparator()

        head = QAction(tr("图标显示设置"), menu)
        head.setEnabled(False)
        menu.addAction(head)

        _add(menu, tr("显示清爽资料"), None, self._toggle_compact_profile,
             checkable=True, checked=bool(self.app.settings.compact_profile))
        _add(menu, tr("收缩全部组成员"), None, lambda: self.peer_tree.expand_all(False))
        _add(menu, tr("打开全部组员"), None, lambda: self.peer_tree.expand_all(True))
        _add(menu, tr("查看所有备注用户信息资料"), None, self._show_notes_overview)
        menu.addAction(
            self._disabled_action(
                menu,
                "发送消息/文件(自动检测对方在线时发送)",
                "与原版实测行为一致：对方离线时直接判发送失败、不排队补发"
                "（你明确要求过，见 README §2.9）",
            )
        )
        menu.addAction(
            self._disabled_action(
                menu, "对方在线发送信息查看管理", "复写版没有离线补发队列，因此没有可管理的内容"
            )
        )
        _add(menu, tr("增加其他网段好友…"), None, self._add_subnet)
        self.act_show_version = _add(
            menu, tr("好友列表中暂时显示对方版本号"), None, self._toggle_show_version,
            checkable=True, checked=bool(self.app.settings.show_peer_version),
        )
        _add(menu, tr("刷新"), "F5", lambda: self.app.refresh())

        # ---- 复写版补充：原版散落在别处 / 复写版新增的入口 ----
        menu.addSeparator()
        _add(menu, tr("清空列表后刷新"), None, lambda: self.app.refresh(clear=True))
        self.act_toolbar = _add(menu, tr("显示图标栏"), None, self._toggle_toolbar,
                                checkable=True, checked=True)
        self.act_statusbar = _add(menu, tr("显示状态栏"), None, self._toggle_statusbar,
                                  checkable=True, checked=False)
        menu.addSeparator()
        _add(menu, tr("聊天记录"), "Ctrl+H", lambda: self._open_history(None))
        _add(menu, tr("截图并发送…"), "Ctrl+Shift+S", self._screenshot_to_selected)
        _add(menu, tr("添加自定义表情…"), None, self._import_faces)
        _add(menu, tr("表情管理（分组）…"), None, self._manage_emoticons)
        menu.addSeparator()
        _add(menu, tr("导出皮肤包…"), None, self._export_skin_package)
        _add(menu, tr("导入皮肤包…"), None, self._import_skin_package)
        menu.addSeparator()
        _add(menu, tr("打开数据目录"), None, self._open_data_dir)
        _add(menu, tr("导出设置…"), None, self._export_settings)
        _add(menu, tr("导入设置…"), None, self._import_settings)
        _add(menu, tr("备份聊天数据…"), None, self._backup_data)
        _add(menu, tr("还原聊天数据…"), None, self._restore_data)
        menu.addSeparator()
        _add(menu, tr("个人及系统设置…"), "Ctrl+,", self._open_settings)
        _add(menu, tr("关于…"), None, self._about)
        return menu

    @staticmethod
    def _disabled_action(menu: QMenu, text: str, why: str) -> QAction:
        """复写版没做的能力：**保留原版的条目和位置**，置灰 + 悬停说明原因。"""
        act = QAction(text, menu)
        act.setEnabled(False)
        act.setToolTip(why)
        act.setStatusTip(why)
        return act

    def _show_contacts(self) -> None:
        """图标行第 1 颗「联系人」：展开全部组员，把焦点交给好友列表。"""
        self.peer_tree.expand_all(True)
        self.peer_tree.tree.setFocus()

    def _group_placeholder(self) -> None:
        """图标行第 2 颗「创建或搜索群」→ 打开群聊窗（§2.82）。

        名字保留 `_group_placeholder` 是历史原因（1.6.0 之前这里只弹一句
        "还没实现"），现在它真的开窗了，测试与调用点都还指着这个名字。
        """
        self.open_group_chat()

    # ---- 底部工具排 ----

    def _build_bottom_bar(self) -> QWidget:
        """底部工具排 —— 照原版：**左下大圆钮（主菜单）** + 右侧 **5+6 两行**彩色图标。

        §2.18 用 `tools/win_drive.py` 逐颗点开实测的语义（客户区 x 中心 / 两行 y）：

        ======  ==============================  ==========================
        位置    原版点开后的实测结果              复写版动作
        ======  ==============================  ==========================
        大圆钮   弹出 18 项"主菜单"               弹同样的菜单（无能力的置灰+说明）
        行1-1   停靠「日历/提醒」面板（窗口变宽）   打开日历窗（原版是停靠面板）
        行1-2   「所有无密码保护的共享文件」窗      打开文件共享窗（§2.84）
        行1-3   日志菜单（5 项）                  同样的菜单
        行1-4   「我的飞秋空间」窗                打开空间说明页
        行1-5   「飞秋应用管理器」窗              打开应用管理器说明页
        行2-1   刷新菜单（5 项）                  同样的菜单
        行2-2   「与多人对话」窗                  打开多人对话（群发）
        行2-3   「设置」窗                        打开设置
        行2-4   「查看聊天记录」窗                打开聊天记录
        行2-5   「查找列表中的好友」对话框         同样的查找框
        行2-6   「FeiQ帮助」窗                    打开帮助
        ======  ==============================  ==========================

        ★ 行1-2 那颗 1.5.16 曾经删掉过，**删错了对象**：原版在这个位置只有
        一颗文件夹图标，1.5.16 把它当成「查看用户Windows共享文件」
        （`ShellExecute("\\\\<ip>")`，走 SMB、只有 Windows 有）一起删了。
        1.6.1 按用户要求「按钮位置和弹窗全面对标」把它恢复 —— 它其实是
        **协议内的文件共享**（`0x90~0x95`），跨平台、还能和原版互通（§2.84）。
        """
        bar = QFrame()
        bar.setObjectName("bottomBar")
        bar.setFixedHeight(71)
        row = QHBoxLayout(bar)
        # 原版实测：大圆钮 x4..47（44px，底边 y594）、行1 中心 66/94/124/152/189、
        # 行2 中心 63/89/116/142/167/193（行2 步进 26px，正好六等分）。
        row.setContentsMargins(4, 0, 0, 9)
        row.setSpacing(0)

        # 左下大圆钮 = 主菜单（原版那颗灰色光泽圆盘）
        self.me_button = QToolButton()
        self.me_button.setObjectName("meButton")
        self.me_button.setToolTip(tr("主菜单"))
        self.me_button.setCursor(Qt.PointingHandCursor)
        self.me_button.setFixedSize(44, 44)
        self.me_button.setPopupMode(QToolButton.InstantPopup)
        self.me_button.setMenu(self._build_main_menu())
        self._main_icons.append((self.me_button, "menu", False))
        self._icon_assets[self.me_button] = "menu-ball"
        self._apply_icon(self.me_button, "menu", False)
        if not icons.has_bitmap("menu-ball"):
            self.me_button.setIconSize(QSize(34, 34))
        row.addWidget(self.me_button, 0, Qt.AlignBottom)

        row.addStretch(1)

        top_entries = [
            ("calendar", "bar1-1", tr("日历 / 提醒"), self._open_calendar),
            # 原版行1-2 就是这颗橙色文件夹。1.5.16 删的是**另一颗**同名按钮
            # 「查看用户Windows共享文件」（`ShellExecute("\\\\ip")` 走 SMB），
            # 这一颗是协议内的文件共享，跨平台、能和原版互通（§2.84）。
            ("share", "bar1-2", tr("文件共享"), lambda: self.open_share_window()),
            # ★ 1.9.81（§2.242）：原「查看日志」弹 5 项菜单，5 项都调用同一个
            #   _open_history(None) —— 纯假菜单。现在按钮直接打开聊天记录。
            ("log", "bar1-3", tr("查看日志"), lambda: self._open_history(None)),
            ("globe", "bar1-4", tr("我的空间"), self._open_space),
            ("apps", "bar1-5", tr("应用管理器"), self._open_app_manager),
        ]
        bottom_entries = [
            # ★ 1.9.81（§2.242）：原「刷新在线列表」弹 5 项菜单，5 项都只是
            #   app.refresh()，标签再花哨也没有第二种行为。改成点一下直接刷新。
            ("refresh", "bar2-1", tr("刷新在线列表"), lambda: self.app.refresh()),
            ("users", "bar2-2", tr("与多人对话"), self._open_multi_chat),
            # ★ 1.9.37（§2.186）用户：`主界面上设置的图标改成扳手图标`
            ("wrench", "bar2-3", tr("设置（Ctrl+,）"), self._open_settings),
            ("file", "bar2-4", tr("查看聊天记录"), lambda: self._open_history(None)),
            ("search", "bar2-5", tr("查找列表中的好友"), self._open_find_dialog),
            ("help", "bar2-6", tr("LinX 帮助"), self._about),
        ]

        # 两行**各用一条 HBox**，不用网格：原版行1（5 颗）和行2（6 颗）的
        # 步进根本不一样（行1 是 28/30.5/28/37，行2 是 26），共用一个网格
        # 无论怎么调都会有一行偏 10px 以上（网格版实测过）。
        # 间距按 §2.18 实测的图标中心反推：行1 中心 66/94/124/152/189，
        # 行2 中心 63/89/116/142/167/193。
        # ★ 两行的**按钮高度不一样**（行1 25px / 行2 19px）：这不是随手定的，
        #   是解 §2.19 实测算出来的。原版行1 图标中心在 y555.5、行2 在 y585.5，
        #   而底排可用区是 y534..594（61px）；两个 25px 的等高行无论怎么调间距
        #   都差 3px（解 h1/2+s+h2/2=30 与 h1+s+h2=52 无正解）。
        #   令 T=9、h1=25、s=8、h2=19 → 9+25+8+19=61 正好铺满，
        #   中心分别落在 555.5 / 585.5。
        #   顶部那条 stretch 吃掉余量，保证上面这 9px 是真的 9px。
        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        # 间距靠 addSpacing 写死，所以布局自身间距必须是 0 —— 否则顶部
        # 那条 stretch 与 row1 之间也会被塞进 8px。
        column.setSpacing(0)
        column.addStretch(1)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 3, 0)
        row1.setSpacing(0)
        row1.addStretch(1)
        for index, (name, asset, tip, slot) in enumerate(top_entries):
            btn = self._icon_button(row1, name, tip, slot, asset=asset)
            btn.setFixedSize(25, 25)
            if not icons.has_bitmap(asset):
                btn.setIconSize(QSize(22, 22))
            row1.addWidget(btn)
            if index < len(top_entries) - 1:
                row1.addSpacing((3, 6, 3, 12)[index])
        column.addLayout(row1)
        column.addSpacing(8)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(1)
        row2.addStretch(1)
        for name, asset, tip, slot in bottom_entries:
            btn = self._icon_button(row2, name, tip, slot, asset=asset)
            # 19px = 上面那个方程解出来的 h2（原版行2 图标只有 15~17px 高，
            # 19px 的按钮装得下，不会裁到可见像素）。
            btn.setFixedSize(25, 19)
            if not icons.has_bitmap(asset):
                btn.setIconSize(QSize(20, 20))
            row2.addWidget(btn)
        column.addLayout(row2)

        row.addLayout(column)

        # 无边框窗口没有系统边框，必须自己给一个拖拽改大小的握把。
        # 原版看不见这个东西 —— 所以**不画图形**，只保留右下角那 12×12 的命中区，
        # 否则底排右侧会多出一颗原版没有的 ⌄（用户点名"多余的按钮全去掉"）。
        self._grip = _CornerGrip(bar)
        return bar

    # ---- 底排按钮的动作 ----

    def _build_main_menu(self) -> QMenu:
        """底排大圆钮的主菜单 —— 只保留**真能点**的项。

        ★ 1.9.81（§2.242）：用户：「去掉点击这个按钮弹出菜单中所有点不动的菜单项」。
        原版那批「用户等级设置 / 应用管理器 / 今日安排记事 / 插件设置及管理 /
        查看空间日志 / 发布新日志」复写版没有后端能力，以前用 disabled 动作
        占位置并写一句原因 —— 看着像菜单，其实点不动。现在整条删掉。
        """
        menu = QMenu(self)

        def A(text, slot):
            act = QAction(text, menu)
            act.triggered.connect(lambda _=False, s=slot: s())
            menu.addAction(act)
            return act

        A(tr("系统设置…"), self._open_settings)
        A(tr("外观设置…"), self._pick_skin)
        A(tr("信息查看管理…"), self._show_notes_overview)
        A(tr("查看所有备注用户信息资料"), self._show_notes_overview)
        A(tr("创建快捷方式…"), self._create_shortcut)
        A(tr("打开工作目录"), self._open_data_dir)
        A(tr("多人群发(M)…"), self._open_multi_chat)
        A(tr("群聊…"), lambda: self.open_group_chat())
        A(tr("文件共享…"), lambda: self.open_share_window())
        A(tr("文件传送监视(&F)…"), self._open_transfer_monitor)
        A(tr("导入导出设置及数据…"), self._export_settings)
        menu.addSeparator()
        A(tr("对方在线时自动发送信息"), self._toggle_offline_queue_hint)
        A(tr("最近联系人"), self._switch_view_recent)
        # 原版主菜单里「最近联系人」之后就是这一条，紧接着才是「用户状态」子菜单
        #（`feiq_intel/menus_full.json`，菜单 142）。
        self.act_dnd = _add(
            menu, tr("设置成勿扰不弹消息框模式"), None, self._toggle_dnd,
            checkable=True, checked=bool(self.app.settings.do_not_disturb),
        )
        return menu

    def _switch_view_recent(self) -> None:
        self._switch_view(2)

    def _toggle_offline_queue_hint(self) -> None:
        self._toast("对方在线时自动发送信息",
                    "复写版与原版一致：离线好友直接判失败，不排队。")

    def _open_calendar(self) -> None:
        """原版把「日历/提醒」面板停靠进主窗（窗口 209 → 316 宽）。"""
        self._toast("日历 / 提醒", "原版是停靠面板（窗口会变宽）；复写版暂未实现日历。")

    def _open_space(self) -> None:
        self._switch_view(3)

    def _open_app_manager(self) -> None:
        self._toast("应用管理器", "原版是插件宿主，复写版暂未实现插件机制。")

    def _create_shortcut(self) -> None:
        self._toast("创建快捷方式", "复写版暂未实现。")

    def _open_multi_chat(self) -> None:
        """底排「与多人对话」→ **群发窗**（§2.143）。

        ★ 1.9.5 起这里开 :class:`MultiChatWindow`（原版那个
        「与多人对话中---(在线人数: N)」）。1.6.0~1.9.4 开的是**群聊窗**，
        用户实测后明确要求改回来：

            > 点击主界面的多人对话应该弹出原版的这种和多人对话的框，
            > 也就是群发消息或者文件…… 而不是像现在这样弹出一个空群聊的界面。

        真群聊还在（主菜单「群聊…」/ 点群名 / 双击群），两者语义不同：
        群发是"分别私聊发给 N 个人"，群聊是"一条消息进同一个会话"。
        """
        from .multi_chat import MultiChatWindow

        win = getattr(self, "_multi_window", None)
        if win is None:
            win = MultiChatWindow(self.app, palette=self.theme.palette)
            win.closed.connect(self._on_multi_chat_closed)
            self._multi_window = win
        else:
            # 已经开着：刷新一遍在线列表再抬到前面（别叠出第二个窗，§2.74）
            win.reload()
        win.show()
        win.raise_()
        win.activateWindow()

    def _on_multi_chat_closed(self) -> None:
        """关掉后必须**摘掉引用** —— 留着的话下次点「与多人对话」只会
        ``show()`` 一个已经 ``deleteLater`` 过的对象（PySide6 里那是崩溃）。"""
        win = getattr(self, "_multi_window", None)
        self._multi_window = None
        if win is not None:
            win.deleteLater()

    # ==================================================================
    # 群聊 / 文件共享（1.6.0，§2.82 / §2.83）
    # ==================================================================

    def open_group_chat(self, group_id: str = "") -> "object":
        """打开（或复用）群聊窗。

        同一时刻只留**一个**群聊窗（§2.74 那条规矩）：再点一次只是切群 +
        ``raise_()``，不会叠出第二个窗口 —— 否则两边的 ``messageReceived``
        都挂着，同一条群消息会被渲染两遍。
        """
        from .group_chat import GroupChatWindow

        win = getattr(self, "_group_window", None)
        if win is None:
            win = GroupChatWindow(self.app, group_id, palette=self.theme.palette)
            win.finished.connect(self._on_group_window_closed)
            # ★ 1.8.5：群聊窗右栏双击成员 = 和那个人单聊，窗口仍由主窗管。
            win.chatRequested.connect(self.open_chat)
            self._group_window = win
        elif group_id:
            win.select_group(group_id)
        win.show()
        win.raise_()
        win.activateWindow()
        return win

    def _on_group_window_closed(self, _result: int = 0) -> None:
        # 关掉后必须**摘掉引用**：留着的话下次点「群聊」只会 show() 一个
        # 已经 deleteLater 过的对象（PySide6 里那是崩溃而不是异常）。
        win = getattr(self, "_group_window", None)
        self._group_window = None
        if win is not None:
            win.deleteLater()

    def open_share_window(self, ip: str = "") -> "object":
        """打开文件共享窗。

        ★ 1.9.0（用户 2026-11-19）：**给了 ``ip`` 就开另一个窗**。

        原版本来就有两扇：主界面那颗叫「所有无密码保护的共享文件」（聚合表，
        含本机自己共享的）；聊天窗里那颗打开的是「文件共享」（只列**对方**
        一个人的，连「来自于」那一列都没有）。以前我们都复用同一个聚合窗、
        只是把那个人的行选中 —— 用户看到自己共享的 ``soft`` 和对方的东西
        摆在同一张表里，和原版完全不是一个东西。

        每人对一个窗口：同一个人的窗复用（``reload + raise_``），别人的窗不动。
        """
        from .share_window import ShareWindow

        ip = str(ip or "").strip()
        if ip:
            wins = getattr(self, "_peer_share_windows", None)
            if wins is None:
                wins = {}
                self._peer_share_windows = wins
            win = wins.get(ip)
            if win is not None:
                try:
                    alive = isValid(win)
                except RuntimeError:                 # pragma: no cover - 极端时序
                    alive = False
                if not alive:
                    wins.pop(ip, None)
                    win = None
            if win is None:
                win = ShareWindow(self.app, palette=self.theme.palette, peer_ip=ip)
                # ★ 必须是绑定方法，不能是 lambda（同 §2.74：窗口删掉之后
                #   lambda 没有接收者对象可依附，PySide 不会自动断开）
                win.finished.connect(self._on_peer_share_closed)
                wins[ip] = win
                # 进来就列出来，别让用户再点一次「刷新」
                win.refresh()
            win.show()
            win.raise_()
            win.activateWindow()
            return win

        win = getattr(self, "_share_window", None)
        fresh = win is None
        if win is None:
            win = ShareWindow(self.app, palette=self.theme.palette)
            win.finished.connect(self._on_share_window_closed)
            self._share_window = win
        if fresh:
            # 原版点开那颗按钮就是**直接列出来**的，不是让用户再点一次刷新。
            win.refresh()
        win.show()
        win.raise_()
        win.activateWindow()
        return win

    def _on_peer_share_closed(self, _result: int = 0) -> None:
        """某一个人的共享窗关了：把登记表里那一条摘掉，再释放。"""
        win = self.sender()
        for ip, held in list(getattr(self, "_peer_share_windows", {}).items()):
            if held is win:
                self._peer_share_windows.pop(ip, None)
                break
        if win is not None:
            win.deleteLater()

    def _on_share_window_closed(self, _result: int = 0) -> None:
        win = getattr(self, "_share_window", None)
        self._share_window = None
        if win is not None:
            win.deleteLater()

    def _open_transfer_monitor(self) -> None:
        """主菜单「文件传送监视(F)」—— 原版那个独立的传输监视窗。

        非模态：开着它照样能聊天、传文件（原版就是监视用的）。
        实例挂在主窗口上复用，避免反复开关时信号连接越挂越多。
        """
        dialog = getattr(self, "_transfer_monitor", None)
        if dialog is None:
            dialog = TransferMonitorDialog(
                self.app, palette=self.theme.palette, parent=self
            )
            self._transfer_monitor = dialog
        else:
            dialog.apply_palette(self.theme.palette)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _open_find_dialog(self) -> None:
        self._find_dialog = FindPeerDialog(self, self.peer_tree)
        self._find_dialog.show()


    def _knock_selected(self) -> None:
        ip = self.peer_tree.selected_ip()
        if not ip:
            self._toast("窗口抖动", "先在好友列表里选一个在线好友。")
            return
        self._knock(ip)

    def _send_files_to_selected(self) -> None:
        ip = self.peer_tree.selected_ip()
        if not ip:
            self._toast("发送文件", "先在好友列表里选一个在线好友。")
            return
        self._send_files_to(ip)

    def _focus_search(self) -> None:
        self.peer_tree.search.setFocus()

    def _pick_skin(self) -> None:
        """标题栏那颗 T 恤：弹出**「风格设置」菜单**（§2.186）。

        用户 2026-11-23：``点击更换皮肤按钮，改成弹出风格设置菜单，不要弹出
        系统设置``。以前这里直接 ``_open_settings()`` —— 点"换皮肤"跳出一个
        整个系统设置对话框，还得自己在里面翻到外观页，跟按钮上的意思对不上。
        """
        menu = self._skin_menu(self)
        button = getattr(self, "skin_btn", None)
        if button is not None:
            menu.exec(button.mapToGlobal(QPoint(0, button.height())))
        else:                                          # 兜底：贴着鼠标弹
            menu.exec(QCursor.pos())
        menu.deleteLater()

    def _skin_menu(self, parent) -> QMenu:
        """「风格设置」菜单：内置皮肤列表（勾当前那套，点了立刻换肤）。

        右键菜单的「风格设置 ▸」和标题栏那颗 T 恤**共用**这一份条目，
        免得两处各写一遍、勾选态还不同步。
        """
        from .theme import skin_labels

        menu = QMenu(parent)
        current = self.app.settings.skin
        for key, label in skin_labels():
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key == current)
            action.triggered.connect(lambda _=False, k=key: self._change_skin(k))
        menu.addSeparator()
        # 皮肤包导入/导出、字体字号这些还在设置对话框里，给一条明确的入口
        menu.addAction(tr("更多外观设置…"), self._open_settings)
        return menu

    def _change_skin(self, key: str) -> None:
        """右键「风格设置 ▸」直接切换内置皮肤（换肤立即生效，原版同款）。"""
        if key == self.app.settings.skin:
            return
        self.app.update_settings(skin=key)
        self.apply_theme()
        self._on_log(tr('皮肤已切换为「{0}」').format((get_palette(key).label) or key))

    def _rescan_peers(self) -> None:
        """右键/托盘「刷新」：照原版**清空用户列表刷新**（§2.32 用户视频）。

        以前这里走 ``app.refresh()``（不清空、静默重广播）—— 对端
        ``ANSENTRY`` 回来列表内容不变，**看起来就是"点了没反应"**。
        原版行为是列表先清空、联系人随重新扫描逐个回来，照抄。
        """
        self._on_log("正在重新扫描网络，搜索联系人…")
        self.app.refresh(clear=True)

    def _recent_provider(self) -> list[tuple[str, str]]:
        """给好友树「最近联系人 ▸」子菜单供数：[(ip, 显示名), …]。

        与 ``_reload_recent_view`` 同一口径：数据源缺失就给空列表，
        子菜单退化成"还没有聊天记录"占位，绝不让右键菜单炸掉。
        """
        try:
            ips = self.app.recent_peers()[:8]
        except Exception:
            return []
        out: list[tuple[str, str]] = []
        for ip in ips:
            peer = self.app.engine.service.peers.get(ip)
            name = getattr(peer, "name", "") or ip
            out.append((ip, name))
        return out

    def _build_detail_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.detail_avatar = InitialsAvatar("", 64)
        layout.addWidget(self.detail_avatar, 0, Qt.AlignHCenter)

        self.detail_name = QLabel()
        self.detail_name.setTextFormat(Qt.RichText)
        self.detail_name.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.detail_name)

        self.detail_info = QLabel()
        self.detail_info.setTextFormat(Qt.RichText)
        self.detail_info.setAlignment(Qt.AlignCenter)
        self.detail_info.setWordWrap(True)
        layout.addWidget(self.detail_info)

        layout.addSpacing(6)

        row1 = QHBoxLayout()
        self.btn_chat = QPushButton(tr("发送消息"))
        self.btn_chat.setObjectName("primary")
        self.btn_chat.clicked.connect(lambda: self._with_selected(self.open_chat))
        row1.addWidget(self.btn_chat)

        self.btn_knock = QPushButton(tr("窗口抖动"))
        self.btn_knock.clicked.connect(lambda: self._with_selected(self._knock))
        row1.addWidget(self.btn_knock)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        self.btn_file = QPushButton(tr("发送文件"))
        self.btn_file.clicked.connect(lambda: self._with_selected(self._send_files_to))
        row2.addWidget(self.btn_file)

        self.btn_history = QPushButton(tr("聊天记录"))
        self.btn_history.clicked.connect(lambda: self._with_selected(self._open_history))
        row2.addWidget(self.btn_history)
        layout.addLayout(row2)

        layout.addStretch(1)

        self.hint = QLabel(
            tr('本机名称：{0}\u3000端口：{1}\n\n双击左侧好友即可开始聊天。\n把文件拖到好友条目上可以直接发送。').format(self.app.settings.display_name, self.app.port)
        )
        self.hint.setWordWrap(True)
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setStyleSheet(f"color:{self.theme.palette.text_muted};")
        layout.addWidget(self.hint)

        self._set_detail_enabled(False)
        return panel

    def _set_detail_enabled(self, enabled: bool) -> None:
        for btn in (self.btn_chat, self.btn_knock, self.btn_file, self.btn_history):
            btn.setEnabled(enabled)

    def _build_menus(self) -> None:
        """自绘标题栏那个**气泡图标**上的菜单 —— 照原版（§2.17 实测）。

        原版实测 5 项，前三项是带勾的开关；第四项按用户要求从「软件联机帮助和反馈」
        改名「关于…」，第五项「新增功能和在线教程」已删除（§2.245）::

            ✓ 主窗口始终保持在其他窗口前端
            ✓ 主面板自动停靠隐藏
            ✓ 开机自动运行此程序
            关于…

        协议与逆向说明不再做应用内入口，正文移到 ``docs/protocol-notes.md``
        作为本地知识留存，默认随仓库开源。

        复写版在后面补一条分隔线 + 设置 / 聊天记录 / 重启 / 重置 / 退出。
        其余功能入口全部收在图标行第 3 颗的「设置 / 工具菜单」里
        （原版就是这么放的，见 :meth:`_build_tool_menu`）。

        快捷键照旧生效：QAction 默认是 WindowShortcut 上下文，把这些动作
        同时挂到主窗口上，菜单没弹出来也能用。
        """
        menu = QMenu(self)
        self.main_menu = menu

        self.act_always_on_top = _add(
            menu, tr("主窗口始终保持在其他窗口前端"), None, self._toggle_always_on_top,
            checkable=True, checked=bool(self.app.settings.always_on_top),
        )
        self.act_auto_hide = _add(
            menu, tr("主面板自动停靠隐藏"), None, self._toggle_auto_hide_dock,
            checkable=True, checked=bool(self.app.settings.auto_hide_dock),
        )
        self.act_auto_start = _add(
            menu, tr("开机自动运行此程序"), None, self._toggle_auto_start,
            checkable=True, checked=bool(self.app.settings.auto_start),
        )
        _add(menu, tr("关于…"), None, self._about)
        _add(menu, tr("查看运行日志"), None, self.open_log_viewer)

        # ---- 复写版补充（原版这三处不在这个菜单里）----
        menu.addSeparator()
        _add(menu, tr("设置…"), "Ctrl+,", self._open_settings)
        _add(menu, tr("聊天记录"), "Ctrl+H", lambda: self._open_history(None))
        menu.addSeparator()
        # ★ 1.9.64（§2.218）：重启 / 重置（重置会清空全部聊天记录与群信息）
        _add(menu, tr("重启应用"), None, self.restart_app)
        _add(menu, tr("重置应用…"), None, self.reset_app)
        menu.addSeparator()
        _add(menu, tr("退出"), "Ctrl+Q", self.quit_app)

        self.menu_btn.setMenu(menu)

        for act in _iter_actions(menu):
            self.addAction(act)

    def _build_statusbar(self) -> None:
        bar = QStatusBar()
        self.setStatusBar(bar)

        self.status_left = QLabel()
        bar.addWidget(self.status_left)

        self.status_right = QLabel()
        bar.addPermanentWidget(self.status_right)

        # 原版主窗口**没有**状态栏 —— 默认收起来（「显示状态栏」菜单里
        # 可再打开）。不收的话它的两个 QLabel 会把窗口最小宽度撑到 300+，
        # 232 宽的原版比例就废了。
        bar.hide()

    def _build_tray(self) -> None:
        self.tray: Optional[TrayIcon] = None
        if not tray_available():
            return
        self.tray = TrayIcon(
            self.theme.palette, self.app.settings.display_name, parent=self
        )
        self.tray.showHideRequested.connect(self._toggle_visibility)
        self.tray.activatedDoubleClick.connect(self._on_tray_double_click)
        self.tray.refreshRequested.connect(self._rescan_peers)
        self.tray.set_left_click_show(lambda: self.app.settings)
        self.tray.settingsRequested.connect(self._open_settings)
        self.tray.absenceChanged.connect(self.app.set_absence)
        self.tray.quitRequested.connect(self.quit_app)
        self.tray.show()

    # ==================================================================
    # 信号接线
    # ==================================================================

    def _connect_app_signals(self) -> None:
        self.app.peersChanged.connect(self.refresh_peers)
        self.app.peerOnline.connect(self._on_peer_online)
        self.app.peerOffline.connect(self._on_peer_offline)
        self.app.peerUpdated.connect(self._on_peer_updated)
        self.app.messageReceived.connect(self._on_message)
        self.app.messageUpdated.connect(self._on_message_update)
        self.app.typingChanged.connect(self._on_typing)
        self.app.chatOpenRequested.connect(self._on_open_chat_requested)
        self.app.fileOffer.connect(self._on_file_offer)
        self.app.transferUpdated.connect(self._on_transfer)
        self.app.logged.connect(self._on_service_log)
        self.app.errorOccurred.connect(self._on_error)
        self.app.selfAbsenceChanged.connect(self._sync_absence_widgets)
        # ★ 1.8.24（§2.113）：**改了用户名，界面必须当场变**。以前设置页走
        #   `update_settings(user_name=…)`，那条路只写配置文件，主窗头部、
        #   好友树「自己」、状态栏、托盘一律不刷新 —— 用户看到的就是"设了没反应"。
        self.app.selfNameChanged.connect(self._on_self_name_changed)
        # ★ 1.7.8：群表一变（新建 / 改名 / 对方发来新群号自动建群）就重填「群」
        #   视图。1.7.8 之前这里**没有任何刷新**，所以建完群主窗里看不见它。
        self.app.groupsChanged.connect(self._reload_group_view)
        # ★ 1.8.2：收到别人的**加群邀请**（原版 0xC5，§2.90）。以前这条报文
        #   被当未知命令丢掉，用户看到的是"别人邀请我加群，本版一声不响"。
        self.app.groupInvite.connect(self._on_group_invite)

    # ==================================================================
    # 列表刷新
    # ==================================================================

    def _on_self_name_changed(self, name: str) -> None:
        """用户名改完，把所有"我自己叫什么"的位置一次刷新（§2.113）。

        ``name`` 是**已经算好回落**的显示名（``Settings.display_name``），
        不是裸的昵称 —— 昵称清空时它是系统登录名，界面不该出现空白。
        """
        self.setWindowTitle(f"{APP_TITLE} — {name}")
        # refresh_peers 会重填好友树（「自己」那一行）、状态栏、托盘，
        # 顺带调 _update_me_header() 刷新资料区与头像。
        self.refresh_peers()

    def refresh_peers(self) -> None:
        groups = self.app.grouped_peers(sort_by=self.peer_tree.sort_by)
        online_ips = {p.ip for p in self.app.engine.online_peers()}
        # 空列表提示要能点出"端口不对"这个最常见的原因（见 PeerTree._update_empty_hint）
        self.peer_tree.set_listen_port(self.app.port)
        # 原版树的三个固定顶层节点需要这两样：本机条目 + 黑名单（复写版暂无）
        self.peer_tree.set_view_flags(
            auto_group=bool(self.app.settings.auto_group),
            show_version=bool(self.app.settings.show_peer_version),
            compact_profile=bool(getattr(self.app.settings, "compact_profile", False)),
        )
        self.peer_tree.populate(
            groups,
            online_ips,
            self_peer=self.self_peer(),
            blocked_peers=(),
        )

        total = sum(len(peers) for _, peers in groups)
        online = len(online_ips)
        self.status_right.setText(tr('在线 {0} / 共 {1}\u3000端口 {2}').format(online, total, self.app.port))
        # §2.113：状态栏左侧也是"用户名→登录名"，留空时不能显示成空白
        self.status_left.setText(
            f"{self.app.settings.display_name}　"
            f"{tr(ABSENCE_STATES.get(int(self.app.settings.absence), '在线'))}"
        )
        self._update_me_header()
        self._refresh_unread_badges()
        if self.tray is not None:
            self.tray.set_user_name(self.app.settings.display_name)
            n = sum(self._unread.values())
            self.tray.setToolTip(
                f"{APP_TITLE} — {self.app.settings.display_name}"
                + (tr('（{0} 条未读）').format(n) if n else "")
            )

    def self_peer(self) -> Peer:
        """把"我自己"包装成一个 ``Peer``，喂给好友树的「自己」节点。

        原版的「自己 (1)」节点下面就是你自己那一行（名字(主机) + IP），
        用的还是同一套行渲染 —— 所以这里必须给出一个 Peer 对象。
        """
        s = self.app.settings
        # ★ 1.9.61（§2.215）：**必须和"与多人对话"用同一个 IP** —— 这个 IP 就是
        #   "和自己对话"的会话 key。以前这里取"第一个非回环网卡"，
        #   而多人对话窗按 `_ip_rank` 挑（优先真实内网段），两者可能不同
        #   ⇒ 发给自己时消息落进别的会话，用户看到"没收到"。
        ip = ""
        try:
            ip = self.app.engine.self_ip()
        except Exception:                                  # noqa: BLE001
            ip = ""
        if not ip:
            ip = "127.0.0.1"
        return Peer(
            ip=ip,
            # ★ 1.8.24（§2.113）：``name`` 是**用户名（昵称）**，可以空；空的
            #   时候 Peer.display_name 会回落到 ``login_name``（§2.106 的判据）。
            #   以前两个字段都填 ``s.user_name``，等于对全世界宣称"我的登录名
            #   就是我的昵称"，于是"用户没设昵称"这个状态永久丢失。
            name=(s.user_name or "").strip(),
            host=_host_name(),
            login_name=s.login_name,
            group=s.group or "自己",
            signature=s.signature or "",
            version=__version__,
            absence=int(s.absence),
        )

    def _refresh_unread_badges(self) -> None:
        for ip, count in self._unread.items():
            self.peer_tree.set_unread(ip, count)

    def _elide_me_name(self) -> None:
        """按当前可用宽度给昵称加省略号（面板 205px 时昵称常常放不下）。"""
        full = getattr(self, "_me_name_full", "")
        if not full:
            return
        avail = self.me_name.width() - 2
        if avail <= 0:
            self.me_name.setText(full)      # 还没布局完，先按原文放，等 Resize 再收
            return
        fm = self.me_name.fontMetrics()
        self.me_name.setText(fm.elidedText(full, Qt.ElideRight, avail))

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """昵称标签宽度变化时重新省略（布局给出宽度之前算不出可用宽度）。"""
        if obj is self.me_name and event.type() == QEvent.Resize:
            self._elide_me_name()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide_me_name()
        self._log_window_state("resize")

    def _update_me_header(self) -> None:
        s = self.app.settings
        p = self.theme.palette
        # ★ 1.8.24（§2.113）：「我自己叫什么」走 display_name（用户名→登录名，
        #   与 §2.106 那条判据同一个函数）。直接取 ``s.user_name`` 的话，用户
        #   在设置里把昵称留空、或改了昵称但界面没跟上，就会显示成登录名/空白。
        name = s.display_name
        # 缓存键把字色也带上：换肤后内联 HTML 里的颜色必须重画。
        key = (name, p.text)
        if key != getattr(self, "_me_header_key", None):
            self._me_header_key = key
            self._me_name_full = name
            self._elide_me_name()
            self.avatar.set(name)
        # 签名栏是可编辑的 QLineEdit（原版就是直接改、回车即广播）。
        # 只在用户没动过它的时候才回填，否则「有人上线 -> 刷新列表 -> 回填签名」
        # 会把用户正在敲的内容冲掉。
        sig = s.signature or ""
        if self.signature_edit.text() == self._signature_shown and self.signature_edit.text() != sig:
            self.signature_edit.setText(sig)
            self._signature_shown = sig
        self.status_dot.set_state(True, int(s.absence), tr(ABSENCE_STATES.get(int(s.absence), "在线")))
        self.me_name.setToolTip(
            f"{name}\n{s.signature or tr('（未设置个性签名）')}"
        )
        # ★ 1.9.81（§2.242）：这颗是**主菜单按钮**，不是用户资料区。
        #   以前这里把它改成 "名字　在线"，悬浮出来像是个人信息，用户实测
        #   反馈「鼠标悬浮在这里不要显示 用户名 在线，要显示主菜单」。
        self.me_button.setToolTip(tr("主菜单"))
        self._update_online_count()

    def _update_online_count(self) -> None:
        """资料区左下角那行「在线数:N」——照原版（N = 好友树里的在线人数）。"""
        try:
            n = len(self.app.engine.online_peers())
        except Exception:
            n = 0
        try:
            self.online_count.setText(tr('在线数:{0}').format(n))
        except AttributeError:
            pass

    def _save_signature(self) -> None:
        """签名栏回车：保存并广播。空串表示清空。"""
        text = self.signature_edit.text().strip()
        self._signature_shown = text
        if text == (self.app.settings.signature or ""):
            return
        self.app.set_signature(text)
        self._on_log(tr("个性签名已保存") if text else tr("已清空个性签名"))

    def _on_sort_changed(self, _key: str) -> None:
        self.refresh_peers()

    def _on_selection_changed(self, current, _previous) -> None:
        ip = current.data(0, Qt.UserRole + 3) if current is not None else None  # noqa: SLF001
        if not ip:
            self._set_detail_enabled(False)
            self.detail_name.setText("")
            self.detail_info.setText("")
            self.detail_avatar.set("")
            return

        peer = self.app.peer(ip)
        if peer is None:
            return
        online = self.app.is_online(ip)
        p = self.theme.palette

        self._set_detail_enabled(True)
        self.detail_avatar.set(peer.display_name)
        self.detail_name.setText(
            f'<span style="font-size:14pt;font-weight:600;color:{p.text}">'
            f"{html.escape(peer.display_name)}</span>"
        )

        rows = [
            ("状态", tr(ABSENCE_STATES.get(peer.absence, "在线")) if online else tr("离线")),
            ("主机名", peer.host or "-"),
            ("登录名", peer.login_name or "-"),
            ("分组", peer.group or "我的好友"),
            ("IP 地址", peer.ip),
        ]
        if peer.version and self.app.settings.show_peer_version:
            rows.append(("版本", peer.version))
        if peer.signature:
            rows.append(("签名", peer.signature))

        text = "　".join(
            f'<span style="color:{p.text_muted}">{k}</span> '
            f'<span style="color:{p.text}">{html.escape(str(v))}</span>'
            for k, v in rows
        )
        self.detail_info.setText(text)

        self.btn_chat.setEnabled(True)
        self.btn_file.setEnabled(True)
        self.btn_knock.setEnabled(online and self.app.settings.knock_enabled)

    def _with_selected(self, func) -> None:
        ip = self.peer_tree.selected_ip()
        if ip:
            func(ip)

    # ==================================================================
    # 事件
    # ==================================================================

    def _on_peer_online(self, peer: Peer) -> None:
        """★ 1.10.16（用户 2026-12-15）：好友上线**不再弹系统通知**。

        取消托盘/系统气泡「好友上线 · xxx 上线了」；**已打开的聊天窗里那行
        蓝字系统提示「xxx 已上线」保留**（用户复核后要求保留聊天窗提示）。
        下线同理（见 ``_on_peer_offline``）：气泡也取消，聊天窗蓝字保留。
        好友列表本身由 ``peersChanged`` 正常刷新，状态在列表里照常可见。
        """
        self._append_system_to_chat(peer.ip, tr('{0} 已上线').format(peer.display_name))

    def _on_peer_offline(self, peer: Peer) -> None:
        """★ 1.10.17（用户 2026-12-15）：好友下线**也不再弹系统气泡通知**。

        与上线一致：托盘/系统气泡「好友下线 · xxx 下线了」取消；
        已打开的聊天窗里那行蓝字「xxx 已下线」保留，标题照旧刷新。
        """
        self._append_system_to_chat(peer.ip, tr('{0} 已下线').format(peer.display_name))
        win = self.chat_windows.get(peer.ip)
        if win is not None:
            win.refresh_title()

    def _on_peer_updated(self, peer: Peer) -> None:
        win = self.chat_windows.get(peer.ip)
        if win is not None:
            win.refresh_title()

    def _alert_chat_window(self, key: str) -> None:
        """提醒用户看这个会话：**任务栏按钮 + 托盘图标一直闪，直到窗口被激活**。

        ★ 1.10.4（用户 2026-12-11）：聊天窗开着时不弹系统通知（Windows/Linux
        都一样），改成闪烁。``QApplication.alert(win, 0)`` 的第二个参数 0 表示
        "闪到该窗口成为活动窗口为止"——Windows 上就是任务栏按钮闪烁，
        Linux 是 urgency hint，macOS 是 Dock 跳动。
        """
        win = self._chat_window_for(key)
        if win is None or not win.isVisible():
            return
        if QApplication.activeWindow() is win:
            return                       # 用户正看着这个窗口，不必提醒
        try:
            QApplication.alert(win, 0)
        except Exception:                                    # noqa: BLE001
            pass
        self._alert_keys.add(key)
        if self.tray is not None:
            self.tray.start_blinking()
        if not self._alert_timer.isActive():
            self._alert_timer.start()

    def _chat_window_for(self, key: str):
        if groups_mod.is_group_session(key):
            return getattr(self, "_group_window", None)
        return self.chat_windows.get(key)

    def _alert_tick(self) -> None:
        """每 800ms 清掉"已看过的"会话；都没有了就停止闪烁。"""
        for key in list(self._alert_keys):
            win = self._chat_window_for(key)
            # 只有"真的被激活"才算看过 —— 用 activeWindow 判定，
            # isActiveWindow() 在无窗口管理器的环境（offscreen/部分 Linux）
            # 会恒为 True，会让提醒瞬间消失。
            if win is None or not win.isVisible() or QApplication.activeWindow() is win:
                self._alert_keys.discard(key)
        if not self._alert_keys:
            self._alert_timer.stop()
            if self.tray is not None:
                self.tray.stop_blinking()

    def _chat_window_open(self, key: str) -> bool:
        """该会话的聊天窗是否正开着（单聊按 IP、群聊按群号）。"""
        return _chat_window_is_open(self, key)

    def _on_message(self, msg: Message) -> None:
        dnd = bool(self.app.settings.do_not_disturb)

        # ★ 1.8.5：群消息的 ``peer_ip`` 是伪会话 ``grp:<群号>``，**不是好友 IP**。
        #   以前这里一律 open_chat()，于是每来一条群消息就凭空造出一个标题为
        #   ``grp:8137e9f7``、右栏写着「对方资料(grp:...)」的单聊窗；群聊窗
        #   自己也连着 messageReceived，同一条消息被渲染了两遍。原版没有这个
        #   行为。群聊窗负责渲染/落库，主窗这里只给提示与声音，绝不建单聊窗。
        if groups_mod.is_group_session(msg.peer_ip):
            gid = groups_mod.group_id_of(msg.peer_ip)
            if not dnd:
                self._toast(
                    msg.peer_name or "群消息", msg.preview(),
                    on_click=lambda g=gid: self.open_group_chat(g),
                    key=msg.peer_ip,
                )
            if self.app.settings.sound_enabled and not dnd:
                QApplication.beep()
            return

        # 收到对方的消息，说明他的"正在输入"已经结束，立刻熄灭提示。
        # （不依赖对方发 0x7A —— 实测飞秋根本不发。）
        if msg.direction == Direction.IN:
            self._set_typing(msg.peer_ip, False)

        was_open = _chat_window_is_open(self, msg.peer_ip)
        win = self.chat_windows.get(msg.peer_ip)
        if win is not None:
            win.append_message(msg)
        elif not dnd:
            self.open_chat(msg.peer_ip, focus=False).append_message(msg)
        # 勿扰模式下不新建、不弹出聊天窗。**消息不会丢**：它已经落库，
        # 用户自己点开那个好友时由 `ChatWindow.load_history()` 回显。

        if msg.kind == MessageKind.KNOCK:
            # 抖动要求"聊天窗存在"才有得抖。勿扰时窗口根本不会被建出来，
            # 于是自然不抖；窗口本来就开着的话照抖（用户正看着它）。
            self._shake_chat_window(msg.peer_ip)
            if not dnd:
                self._toast("窗口抖动", tr('{0} 抖了你一下').format(msg.peer_name or msg.peer_ip),
                            key=msg.peer_ip if was_open else "")
            return

        peer = self.app.peer(msg.peer_ip)
        name = peer.display_name if peer else (msg.peer_name or msg.peer_ip)
        preview = msg.preview()

        if win is None or not win.isActiveWindow():
            self._unread[msg.peer_ip] = self._unread.get(msg.peer_ip, 0) + 1
            self.peer_tree.set_unread(msg.peer_ip, self._unread[msg.peer_ip])
        if not dnd:
            self._toast(name, preview, on_click=lambda ip=msg.peer_ip: self._focus_chat(ip),
                        key=msg.peer_ip if was_open else "")

        if self.app.settings.sound_enabled and not dnd:
            QApplication.beep()

    def _on_open_chat_requested(self, ip: str) -> None:
        """对方 ``OPEN_YOU``（0x77）→ **只把已存在的聊天窗提到前台，不新建**。

        ★★ 1.10.3（2026-12-11 用 harness 实测证实的根因）：
        飞秋的语义是"我这边开了与你的聊天窗，你也开一个"——它会在
        **首次互发消息**、以及它自己重开窗口时发 0x77。我们以前照单新建窗口，
        于是用户看到"莫名弹出一个好友的聊天窗"（原版不会）。

        原版行为是：有窗口就激活，没有就不理会。现在照做 ——
        这样"双击后对面也弹"仍然成立（双方都已聊过、窗口存在），
        但绝不会因为对端开窗就在本端凭空造一扇窗。
        """
        win = self.chat_windows.get(ip)
        if win is None:
            log.info("对端请求开窗 OPEN_YOU(0x77)：本端与该对端没有会话，按原版行为忽略 %s", ip)
            return
        dnd = bool(self.app.settings.do_not_disturb)
        if dnd:
            return
        self.open_chat(ip)

    def _toggle_dnd(self, checked: bool) -> None:
        """「设置成勿扰不弹消息框模式」（原版菜单项原文）。

        开 / 关都要有反馈，否则用户勾了不知道生效没有 —— 用状态栏一行日志，
        不弹框（否则"勿扰"本身又变成一个打扰）。
        """
        self.app.update_settings(do_not_disturb=bool(checked))
        if checked:
            self._on_log("已开启勿扰模式：收到消息不再自动弹出聊天窗、不弹提示框、不响提示音")
        else:
            self._on_log("已关闭勿扰模式")

    def _on_message_update(self, msg: Message) -> None:
        win = self.chat_windows.get(msg.peer_ip)
        if win is not None:
            win.update_message(msg)

    #: 「对方正在输入」最长显示时间（毫秒）。
    #:
    #: **必须有超时**：飞秋发完一条消息后会补发一条 ``0x79``，
    #: 却**不发** ``0x7A``（见 ``linx/protocol/constants.py`` 的备注）。
    #: 只靠 ``0x7A`` 熄灭的话，收到一条消息后状态就会一直挂着，
    #: 直到程序重启 —— 这正是用户报的现象。靠超时兜底是所有实现的常规做法。
    TYPING_TIMEOUT_MS = 5000

    def _on_typing(self, ip: str, typing: bool) -> None:
        self._set_typing(ip, typing)
        if typing:
            self._restart_typing_timer(ip)

    def _restart_typing_timer(self, ip: str) -> None:
        timer = self._typing_timers.get(ip)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda ip=ip: self._set_typing(ip, False))
            self._typing_timers[ip] = timer
        timer.start(self.TYPING_TIMEOUT_MS)

    def _set_typing(self, ip: str, typing: bool) -> None:
        """把「正在输入」状态推给好友列表与聊天窗。"""
        if not typing:
            timer = self._typing_timers.get(ip)
            if timer is not None:
                timer.stop()
        self.peer_tree.set_typing(ip, typing)
        win = self.chat_windows.get(ip)
        if win is not None:
            win.set_peer_typing(typing)

    def _on_file_offer(self, ip: str, attachments: list, packet_no: int) -> None:
        """收到文件邀约：按原版**不弹模态框**，交给聊天窗右侧的接收队列。

        原版飞秋收到文件时聊天窗会自己冒出来，消息区出现一行红色提示
        「某某 给您发送了 N 个文件(夹),请在右侧接收.」，用户再在右侧点
        「接收 / 全部接收 / 另存 / 全部另存 / 拒收」。

        这里完全不碰"保存目录 / 以后自动接收"的配置 —— 那些属于设置对话框；
        想一键接收的用户可以在设置里勾上 ``auto_accept_files``，
        那时引擎会直接收下来，根本走不到这里。
        """
        # ★ 1.9.3（§2.141）：邀约的**权威副本在引擎里**（关掉聊天窗再打开要
        #   靠它还原）。这里只取那一条，别的地方再造一个会让"界面上这条"和
        #   "引擎里那条"变成两份，用户点接收只摘掉其中一份。
        engine = getattr(self.app, "engine", None)
        offer = None
        if engine is not None and hasattr(engine, "pending_offer"):
            offer = engine.pending_offer(ip, packet_no)
        if offer is None:
            offer = PendingOffer(
                peer_ip=ip, attachments=list(attachments), packet_no=packet_no
            )
        if self.app.settings.do_not_disturb:
            # 勿扰模式：**不把聊天窗拎到前面**，只在列表上打未读角标。
            # 邀约本身还是要落到窗口里等用户处理，否则用户永远不知道
            # "有人在等我接收文件" —— 只是不主动打扰。
            win = self.open_chat(ip, focus=False, show=False)
            win.add_offer(offer)
            self._unread[ip] = self._unread.get(ip, 0) + 1
            self.peer_tree.set_unread(ip, self._unread[ip])
            self._on_log(
                tr('{0} 发来 {1} 个文件（勿扰中，未弹出窗口）').format(ip, len(list(attachments)))
            )
            return

        was_open = self._chat_window_open(ip)
        win = self.open_chat(ip, focus=False)
        win.raise_()
        win.add_offer(offer)

        peer = self.app.peer(ip)
        name = peer.display_name if peer else ip
        self._toast(
            "收到文件",
            tr('{0} 发来 {1} 个文件，请在聊天窗右侧接收').format(name, len(attachments)),
            on_click=lambda ip=ip: self._focus_chat(ip),
            key=ip if was_open else "",
        )

    def _on_transfer(self, task) -> None:
        # 进度不在这里显示：收发任务归**对应好友的聊天窗**管（右上/右下面板）。
        # 主窗口只在收完时给个角标提示。
        if task.state == TransferState.DONE and task.direction == Direction.IN:
            self._toast("接收完成", tr('{0} 已保存').format(task.attachment.name))
            # §2.70：聊天窗里要留原版那行「文件 X 接收完成， 保存路径： “…” 。」
            # + 四个操作链接。窗口不存在就不建（凭空冒窗更吓人）—— 正常情况下
            # 收文件前 `_on_file_offer` 已经把聊天窗开好了。
            win = self.chat_windows.get(task.peer_ip)
            if win is not None:
                win.note_receive_done(task)

    def _on_service_log(self, text: str) -> None:
        """服务层事件（``app.logged``）：只更新状态栏，**不重复写日志文件**。

        服务层的每一行都已经由 ``linx.service`` 记进 ``linx.log`` 了。
        以前这里复用 ``_on_log``，同一件事会被写两遍（实测抓图时整份日志
        都是双份的，232 条回执变成 464 行），用户排查时非常难读。
        """
        logging.getLogger("linx.ui").debug("%s", text)
        self.statusBar().showMessage(text, 6000)

    def _on_log(self, text: str) -> None:
        # ★ 同时落文件（§2.35）：以前只在状态栏闪 6 秒，无边框窗口上常常
        #   看不见，用户"把日志发我"根本无从下手。现在「运行日志」窗口
        #   和 %LOCALAPPDATA%\LinX\linx.log 都能看到这些消息。
        #   只用于**界面自己产生**的消息（设置已保存/截图已放入输入区…），
        #   服务层事件走 _on_service_log，避免同一行写两遍。
        _log = logging.getLogger("linx.ui")
        if _log.isEnabledFor(logging.INFO):
            _log.info("%s", text)
        self.statusBar().showMessage(text, 6000)

    def open_log_viewer(self) -> None:
        """打开「运行日志」窗口（排查截图/收图问题的唯一可靠入口，§2.35）。"""
        from .log_viewer import LogViewer

        dlg = LogViewer(self)
        dlg.show()

    def _on_error(self, text: str) -> None:
        QMessageBox.critical(self, tr("出错了"), text)

    # ==================================================================
    # 聊天窗口
    # ==================================================================

    @staticmethod
    def _caller_tag(depth: int = 2, levels: int = 3) -> str:
        """取调用链：``文件:行号 函数``，最多 ``levels`` 层（近 → 远）。

        ★ 1.10.1（用户 2026-12-10）：启动时莫名弹出聊天窗，光知道"最后一层是
        ``_on_message``"还不够 —— 还要看它是被谁触发的（信号/定时器/构造期）。
        所以这里一次给出三层，lambda 那种匿名帧也能暴露出来。
        """
        parts: list[str] = []
        for i in range(depth, depth + levels):
            try:
                frame = sys._getframe(i)
            except ValueError:
                break
            parts.append(
                f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno} "
                f"{frame.f_code.co_name}"
            )
        return " <- ".join(parts) if parts else "?"

    def open_chat(self, ip: str, *, focus: bool = True, show: bool = True) -> ChatWindow:
        """取得（必要时创建）与 ``ip`` 的聊天窗。

        :param focus: 是否抢焦点（``raise_`` + ``activateWindow``）
        :param show:  是否显示窗口。``False`` 用于**勿扰模式**下"把东西备好
                      但不打扰用户"—— 窗口建出来、消息填进去，只是不显示，
                      用户自己点开时一切都在。
        """
        win = self.chat_windows.get(ip)
        created = win is None
        if created:
            # ★ 1.10.1：**每建一个聊天窗就留痕**（含调用点），
            #   启动时莫名弹窗时这行日志就是证据。
            log.info("新建聊天窗：%s（来源 %s）", ip, self._caller_tag())
            win = ChatWindow(self.app, ip, palette=self.theme.palette)
            win.sendText.connect(self._send_text)
            win.sendFiles.connect(self._send_files)
            win.knock.connect(self._knock)
            win.typing.connect(self.app.notify_typing)
            win.screenshotRequested.connect(self._screenshot_to)
            # 工具条第 3 颗「共享文件」直接落在**这个聊天的对端**身上（§2.85）
            win.shareRequested.connect(self.open_share_window)
            win.monitorRequested.connect(self._open_transfer_monitor)
            win.closed.connect(self._on_chat_closed)
            self.chat_windows[ip] = win

        self._unread.pop(ip, None)
        self.peer_tree.set_unread(ip, 0)

        win.refresh_title()
        popped = False
        if show and not win.isVisible():
            win.show()
            popped = True
        if focus:
            win.raise_()
            win.activateWindow()
            popped = True
        if popped and not created:
            # 已存在的窗口被"拉起来"也要记：用户看到的是"又弹出一个窗"
            log.info("聊天窗被拉到前台：%s（来源 %s）", ip, self._caller_tag())
        return win

    def _focus_chat(self, ip: str) -> None:
        win = self.open_chat(ip)
        win.raise_()
        win.activateWindow()

    def _on_chat_closed(self, ip: str) -> None:
        win = self.chat_windows.get(ip)
        if win is not None and self.app.settings.release_resource_after_close:
            win.deleteLater()
            self.chat_windows.pop(ip, None)

    def _append_system_to_chat(self, ip: str, text: str) -> None:
        win = self.chat_windows.get(ip)
        if win is not None:
            win.append_system(text)

    def _shake_chat_window(self, ip: str) -> None:
        """窗口抖动：左右快速位移几次（时长 2s，2027-01-01 用户要求）。"""
        win = self.open_chat(ip, focus=False)
        win.raise_()

        if getattr(self, "_wayland", False):
            # Wayland：合成器忽略窗口 move()，动窗口坐标抖不起来——改抖窗口内容
            target = win.centralWidget()
        else:
            target = win
        start = target.pos()
        anim = QPropertyAnimation(target, b"pos", win)
        anim.setDuration(2000)
        offsets = [0, 12, -12, 10, -10, 6, -6, 3, -3] * 2 + [0]
        step = 1.0 / (len(offsets) - 1)
        for i, dx in enumerate(offsets):
            anim.setKeyValueAt(i * step, QPoint(start.x() + dx, start.y()))
        anim.start()
        self._shake_animation = anim  # 保引用，避免被 GC

    # ==================================================================
    # 动作
    # ==================================================================

    def _send_text(self, ip: str, text: str) -> None:
        self.app.send_text(ip, text)

    def _send_files(self, ip: str, paths: list, text: str) -> None:
        try:
            self.app.send_files(ip, paths, text)
        except ValueError as exc:
            QMessageBox.warning(self, tr("无法发送"), str(exc))
            return
        # 主窗口不再有传输面板 —— 把该好友的聊天窗打开，
        # 进度就在那个窗口的右下「发送文件监视」里看。
        self.open_chat(ip, focus=False)

    def _send_files_to(self, ip: str) -> None:
        from PySide6.QtWidgets import QFileDialog

        paths, _ = QFileDialog.getOpenFileNames(self, tr("选择要发送的文件"))
        if paths:
            self._send_files(ip, paths, "")

    def _on_drop_files(self, ip: str, paths: list) -> None:
        self._send_files(ip, paths, "")

    def _knock(self, ip: str) -> None:
        if not self.app.settings.knock_enabled:
            self._on_log("窗口抖动已在设置中关闭")
            return
        # ★ 1.9.37（§2.184）：15 秒内第二次抖同一个人 —— **报文一条不发**，
        #   只在聊天窗消息区留原版那句「您不能频繁地发送闪屏振动。」
        #   （引擎里限流，这里只负责把结果说给用户看）。
        if self.app.send_knock(ip) is None:
            self._knock_throttled(ip)

    def _knock_throttled(self, ip: str) -> None:
        """抖动被限流时的提示：优先写进聊天窗消息区（原版就是一行蓝字）。"""
        text = tr("您不能频繁地发送闪屏振动。")
        win = self.chat_windows.get(ip)
        if win is None:
            # 窗口还没开：开出来再写，用户才看得见这句话（原版同样落在聊天窗里）
            win = self.open_chat(ip, focus=False)
        # ``append_notice`` 一步做完：消息区渲染那行蓝字 + 落一条 SYSTEM 记录
        # （用户要求过"这类提示也要能查到"，§2.70）。
        win.append_notice(text)

    def _on_status_combo(self, _index: int) -> None:
        code = self.status_combo.currentData()
        if code is None:
            return
        self.app.set_absence(int(code))

    def _sync_absence_widgets(self, absence: int) -> None:
        self.status_combo.blockSignals(True)
        for i in range(self.status_combo.count()):
            if self.status_combo.itemData(i) == absence:
                self.status_combo.setCurrentIndex(i)
                break
        self.status_combo.blockSignals(False)
        act = self._status_actions.get(absence)
        if act is not None:
            act.setChecked(True)
        if self.tray is not None:
            self.tray.set_absence(absence)
        self._update_me_header()
        self.status_left.setText(
            f"{self.app.settings.display_name}　{tr(ABSENCE_STATES.get(absence, '在线'))}"
        )

    def _restore_absence(self) -> None:
        self._sync_absence_widgets(int(self.app.settings.absence))

    def _edit_signature(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        text, ok = QInputDialog.getText(
            self, tr("个性签名"), tr("输入新的个性签名："), text=self.app.settings.signature
        )
        if not ok:
            return
        # 走同一条路径：对话框改完，顶部签名栏也要跟着变
        self.signature_edit.setText(text.strip())
        self._save_signature()

    def _edit_user_name(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        text, ok = QInputDialog.getText(
            self, tr("修改用户名"), tr("新的用户名："), text=self.app.settings.user_name
        )
        if ok and text.strip():
            self.app.set_user_name(text.strip())
            self._on_log("用户名已更新并广播")

    def _edit_note(self, ip: str) -> None:
        from PySide6.QtWidgets import QInputDialog

        peer = self.app.peer(ip)
        if peer is None:
            return
        text, ok = QInputDialog.getText(
            self, tr("修改备注"), tr('{0} 的备注名：').format(peer.name or ip), text=peer.note
        )
        if ok:
            peer.note = text.strip()
            self.app.engine.history.set_note(ip, peer.note)
            self.refresh_peers()

    def _remove_peer(self, ip: str) -> None:
        peer = self.app.peer(ip)
        label = peer.display_name if peer else ip
        if QMessageBox.question(
            self, tr("从列表移除"), tr('从列表中移除 {0}？\n（聊天记录会保留）').format(label)
        ) != QMessageBox.Yes:
            return
        self.app.engine.forget_contact(ip)
        self.refresh_peers()

    def _remove_offline(self) -> None:
        removed = self.app.engine.forget_offline_contacts()
        self.refresh_peers()
        self._on_log(tr('已移出 {0} 个离线用户').format(removed))

    def _add_subnet(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        text, ok = QInputDialog.getText(
            self,
            tr("增加其他网段好友"),
            tr("对方 IP 或 IP 范围（如 192.168.2.10 或 192.168.2.1-192.168.2.254）："),
        )
        if not (ok and text.strip()):
            return
        try:
            added = self.app.add_subnet(text.strip())
        except ValueError:
            self._on_log(tr('不是合法的 IP 或范围：{0}').format(text.strip()))
            return
        self._on_log(tr('已加入跨网段目标 {0}').format(added))

    def _open_history(self, ip: Optional[str]) -> None:
        """打开聊天记录窗口 —— **非模态**，开着也能切回主窗/聊天窗（§2.74）。"""
        key = ip or ""
        viewers = getattr(self, "_history_viewers", None)
        if viewers is None:
            viewers = self._history_viewers = {}
        viewer = viewers.get(key)
        if viewer is not None and viewer.isVisible():
            viewer.reload()
            viewer.raise_()
            viewer.activateWindow()
            return

        viewer = HistoryViewer(self.app, ip, palette=self.theme.palette)
        viewer.finished.connect(lambda _=0, k=key: viewers.pop(k, None))
        viewers[key] = viewer
        viewer.show()

    def _open_settings(self) -> None:
        before = (self.app.settings.skin, self.app.settings.font_family,
                  self.app.settings.font_size, self.app.settings.language)
        dialog = SettingsDialog(self.app, palette=self.theme.palette, parent=self)
        if dialog.exec():
            after = (self.app.settings.skin, self.app.settings.font_family,
                     self.app.settings.font_size, self.app.settings.language)
            # ★★ 1.9.78（§2.237）：语言变了就**重启一次**把全部界面按新语言重建。
            #   上一版只重挂了主窗菜单（气泡菜单 + 标题 + 状态栏），设置窗自己、
            #   单聊窗、群聊窗全都不动 —— 用户看到的仍然是满屏中文，结论就是
            #   "切 English 没反应"。逐窗写 retranslate 是几十个窗口的活，
            #   而重启只需要一次进程启动（1 秒左右），且**必然**全生效。
            if after[3] != before[3]:
                self._on_log(tr("界面语言已切换，正在重启以应用…"))
                from PySide6.QtCore import QTimer

                QTimer.singleShot(200, self.restart_app)
                return
            if after != before:
                self.apply_theme()
            for win in self.chat_windows.values():
                win.sync_from_settings()
            # 截图热键可能被修改 —— 重新注册（教程：截图热键可在个性设置里自定义）
            self._register_screenshot_hotkey()
            self.setWindowTitle(
                f"{APP_TITLE} — {self.app.settings.display_name}"
            )
            self._on_log("设置已保存")

    def retranslate(self) -> None:
        """语言切换后重挂本文案的简单实现（§2.232）。

        只重建"能安全重建"的部分：气泡菜单、窗口标题、状态栏提示。
        已打开的子窗口（聊天窗/群窗）不重建 —— 关掉再打开就是新语言，
        比在这里逐个窗口写 ``retranslateUi`` 稳得多。
        """
        try:
            self._build_menus()
            self.setWindowTitle(f"{APP_TITLE} — {self.app.settings.display_name}")
            self.status_right.setText(tr("就绪"))
            self._on_log(tr("界面语言已切换"))
        except Exception:                                     # noqa: BLE001
            logging.getLogger("linx.ui").exception("语言切换后重挂文案失败")
        self.update()

    def _import_faces(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        from . import emoticons as emo

        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("添加自定义表情"), "", "图片 (*.gif *.png *.jpg *.jpeg *.bmp *.webp)"
        )
        if paths:
            # 加进默认表情组（并复制到 CustomFace 目录）。原先只复制不登记，
            # 表情进了目录却在面板里看不见 —— 分组上线后补齐了这一步。
            added, failed = emo.store().add_faces(paths, 0)
            message = tr('已添加 {0} 个表情。').format(added)
            if failed:
                message += tr(' {0} 个失败!').format(failed)
            QMessageBox.information(self, tr("自定义表情"), message)

    def _manage_emoticons(self) -> None:
        """「表情管理」：新增 / 重命名 / 删除 / 移动 / 导入 / 导出表情组。"""
        from .emoticon_manager import EmoticonManagerDialog

        EmoticonManagerDialog(parent=self).exec()

    # ---- 皮肤包（官网："可以把皮肤颜色，自定义树型控件，透明度做成皮肤包导入导出"）----

    def _export_skin_package(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        from . import skin_package as skin

        palette = self.theme.palette
        default = f"{palette.label or palette.key}{skin.SKIN_EXT}"
        target, _ = QFileDialog.getSaveFileName(
            self, tr("导出皮肤包"), default, skin.SKIN_FILTER
        )
        if not target:
            return
        if not target.lower().endswith(skin.SKIN_EXT):
            target += skin.SKIN_EXT
        try:
            skin.export_skin(
                target,
                palette,
                name=palette.label or palette.key,
                opacity=self.app.settings.opacity,
            )
        except OSError as exc:
            QMessageBox.warning(self, tr("导出皮肤包"), tr('导出失败:{0}').format(exc))
            return
        self._on_log(tr('成功导出皮肤包! {0}').format(target))

    def _import_skin_package(self) -> None:
        """导入皮肤包：校验 → 复制进皮肤目录 → 立刻换肤（原版是要重启才生效的）。"""
        from PySide6.QtWidgets import QFileDialog

        from . import skin_package as skin

        source, _ = QFileDialog.getOpenFileName(
            self, tr("皮肤包导入"), "", skin.SKIN_FILTER
        )
        if not source:
            return
        try:
            target, raw = skin.install_skin(source)
        except skin.SkinPackageError as exc:
            QMessageBox.warning(self, tr("皮肤包导入"), str(exc))
            return
        except OSError as exc:
            QMessageBox.warning(self, tr("皮肤包导入"), tr('皮肤包加载出错！{0}').format(exc))
            return

        self.app.update_settings(
            skin=skin.skin_key(target),
            opacity=skin.opacity_from_package(raw),
        )
        theme.set_tree_metrics(skin.tree_from_package(raw))
        self.apply_theme()
        self.refresh_peers()  # 行高可能变了，必须重建列表
        self._on_log(tr('成功导入皮肤包! 您选择的皮肤文件:{0}').format(source))
        self._on_log(tr('已复制至皮肤目录:{0}').format(target))

    def _screenshot_to_selected(self) -> None:
        ip = self.peer_tree.selected_ip()
        if not ip:
            QMessageBox.information(self, tr("截图"), tr("请先在左侧选中一个好友。"))
            return
        self._screenshot_to(ip)

    # -- 截图热键（教程方式二；文案照抄原版字符串 18700/18696/18698）--

    def _register_screenshot_hotkey(self) -> None:
        """按当前配置注册/更新**全部**全局热键（§2.33 系统设置页）。

        截图热键是老功能；系统设置页复刻后追加了原版同款的三颗：
        提取消息/打开窗口（默认 Ctrl+Alt+X）、老板键（隐藏显示所有窗口）、
        最近联系人。注册失败（组合被占用）写日志，不打断。
        """
        from . import hotkey

        s = self.app.settings
        plans = (
            ("screenshot", str(getattr(s, "screenshot_hotkey", "") or "")),
            ("show_window", str(getattr(s, "hotkey_show_window", "") or "")),
            ("boss_key", str(getattr(s, "hotkey_boss_key", "") or "")),
            ("recent", str(getattr(s, "hotkey_recent", "") or "")),
        )
        labels = {
            "screenshot": tr("截图热键"),
            "show_window": tr("提取消息热键"),
            "boss_key": tr("老板键"),
            "recent": tr("最近联系人热键"),
        }
        if not hotkey.supported():
            # 非 Windows：全局热键没有实现（§2.45 跨平台审计）。这里**不能再报**
            # "可能被其他程序占用" —— 那是 Windows 上的病因，Linux/macOS 用户
            # 照着改配置永远修不好，只会以为软件坏了。
            configured = [labels[n] for n, a in plans if a]
            if configured:
                self._on_log(
                    tr('全局热键需要 Windows 的 RegisterHotKey，当前平台不支持；以下热键不会生效：{0}').format('、'.join(configured))
                )
            return
        for name, accel in plans:
            self._hotkeys.unregister(name)
            if accel and not self._hotkeys.register(name, accel):
                self._on_log(tr('{0} {1} 注册失败! 可能被其他程序占用，修改？').format(labels[name], accel))

    def _on_global_hotkey(self, name: str) -> None:
        if name == "screenshot":
            self._screenshot_via_hotkey()
        elif name == "show_window":
            # 「提取消息、打开窗口」：把主窗拉到前台（原版同语义）
            self.show()
            self.setWindowState(
                (self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive
            )
            self.raise_()
            self.activateWindow()
        elif name == "boss_key":
            # 老板键：一键隐藏/显示所有飞秋窗口（主窗 + 聊天窗）
            if self.isVisible():
                for win in self.chat_windows.values():
                    win.hide()
                self.hide()
            else:
                self.showNormal()
                self.raise_()
                self.activateWindow()
        elif name == "recent":
            self._switch_view_recent()

    def _screenshot_via_hotkey(self) -> None:
        """热键触发截图：目标好友取最近打开的聊天窗，没有就只进剪贴板。"""
        ip = None
        if self.chat_windows:
            # 最近打开的聊天窗（dict 保持插入序，倒着找第一个还开着的）
            for peer_ip in reversed(list(self.chat_windows)):
                win = self.chat_windows[peer_ip]
                if win.isVisible():
                    ip = peer_ip
                    break
        self._run_screenshot(ip)

    def _screenshot_to(self, ip: str) -> None:
        """截图入口：按"截图时隐藏当前窗口"配置决定要不要先藏窗口（教程注）。"""
        self._run_screenshot(ip)

    # ------------------------------------------------------------------
    # 截图**提供者**：别的窗口要一张图，截完把路径交回去（§2.151）
    # ------------------------------------------------------------------

    def start_screenshot(self, callback, parent=None, hide_window=None) -> bool:
        """给聊天窗/群聊窗/多人对话窗用：「截一张图，交回给我」。

        与 :meth:`_run_screenshot` 的区别只在**出口**：那条路截完直接发给
        指定 IP（主窗右键 / 热键 / 单聊窗那颗按钮走它），这条路截完把**文件
        路径**交给调用方 —— 群聊要按文件发给 N 个人，多人对话要进发送队列，
        都不该在 MainWindow 里写死。

        ★ 用户 2026-11-21：`当选择隐藏当前窗口时，要隐藏聊天窗，截图完成后，
        要自动显示聊天窗并且截下来的图要显示在聊天输入区待发送。`
        ⇒ ``hide_window`` 是"当前窗口"：从聊天窗触发就传聊天窗自己，不传才
        落到主窗（老行为）。藏了的那一个在截完的 finally 里恢复显示。

        「截图时隐藏当前窗口」与主窗那条路共用同一个配置
        （``settings.screenshot_hide_window`` / ``screenshot_hide_delay_ms``），
        所以原版那颗下拉菜单（隐藏 / 显示当前窗口）改的就是同一个开关。
        """
        settings = self.app.settings
        target = hide_window if hide_window is not None else self
        hide = bool(getattr(settings, "screenshot_hide_window", False))
        was_visible = target.isVisible()
        if hide and was_visible:
            target.hide()
            QApplication.processEvents()
            delay = max(0, int(getattr(settings, "screenshot_hide_delay_ms", 220)))
        else:
            hide = False
            delay = 0
        # ★ 1.9.13（§2.153）：这条路以前的症状全被"静默"吃掉了。现在每一步
        #   都落日志 —— 下次"点了没反应"能直接从 linx.log 读出卡在哪一步。
        logging.getLogger("linx.ui").info(
            "截图开始：要藏的窗口=%s 可见=%s 隐藏=%s 延时=%dms",
            type(target).__name__, was_visible, hide, delay,
        )
        QTimer.singleShot(
            delay, lambda: self._capture_for(callback, parent, target if hide else None)
        )
        return True

    def _capture_for(self, callback, parent, restore) -> None:
        """截图 → 落盘 → 把路径交给 ``callback``（异常一律有日志，不许静默）。"""
        from .screenshot import save_image_to_temp, take_screenshot

        logging.getLogger("linx.ui").info("截图：进入抓屏（遮罩稍后自检）")
        try:
            # ★ 1.9.13（§2.153）真相：用户「选了隐藏窗口，点截图，没隐藏群聊
            #   窗口」的**真根因不在这里**，而是 ``group_chat`` 里
            #   ``_pick_screenshot`` 被定义了两遍、旧的两参数版本生效（藏的是
            #   主窗）。这里传 ``None`` 是另一件事：别把刚 hide() 掉的窗口当
            #   遮罩的属主 —— Qt 里父窗口隐藏时子窗口 ``show()`` 也不可见
            #   （实测 parent.hide() 后 child.show()，child.isVisible() 仍 False）。
            #   ``ScreenshotOverlay` 本身是 ``super().__init__(None)``，所以这条
            #   只是把隐患清掉，不是"修好了没隐藏"。
            image = take_screenshot(None)
        except Exception as exc:               # noqa: BLE001 - 槽异常不许静默
            self._on_log(tr('截图失败：{0}').format(exc))
            image = None
        finally:
            # ★ 用户要求：截完**自动显示**被藏起来的那个窗口（不只是主窗）
            if restore is not None:
                restore.show()
                restore.raise_()

        if image is None:
            self._on_log("截图未生成（取消或采集失败）。")
            # ★ 1.9.13：把"没截到"也告诉调用方（传空串）。群聊窗据此在状态行
            #   说一句实话；单聊窗/多人对话收到空串就当无事发生（各自有判空）。
            #   以前这里直接 return，于是"藏了窗口又弹回来、什么都没有"。
            try:
                callback("")
            except Exception:                  # noqa: BLE001
                logging.getLogger("linx.ui").exception("截图失败回调异常")
            return
        path = save_image_to_temp(image, folder=self._image_dir())
        if not path:
            path = save_image_to_temp(image)
        if not path:
            self._on_log("截图无法写入临时文件。")
            return
        try:
            callback(path)
        except Exception:                      # noqa: BLE001
            # ★ 1.9.13（§2.153）：这里原来是裸 ``log.exception`` —— 本文件**没有
            #   模块级 logger**，一旦回调抛异常就变成 ``NameError``，异常再从槽里
            #   冒出去、打包版没有 stderr ⇒ 用户侧"截图后毫无反应"。
            logging.getLogger("linx.ui").exception("截图回调异常")
            self._on_log("截图已保存，但发送失败。")

    def _run_screenshot(self, ip: Optional[str]) -> None:
        """隐藏（可选）→ 等待（可配置毫秒数）→ 进遮罩。"""
        settings = self.app.settings
        if getattr(settings, "screenshot_hide_window", False):
            self.hide()
            QApplication.processEvents()
            delay = max(0, int(getattr(settings, "screenshot_hide_delay_ms", 220)))
        else:
            delay = 0
        QTimer.singleShot(delay, lambda: self._do_screenshot(ip))

    def _do_screenshot(self, ip: Optional[str]) -> None:
        from .screenshot import save_image_to_temp, take_screenshot

        was_visible = self.isVisible()
        hid_for_capture = not self.isVisible() or getattr(
            self.app.settings, "screenshot_hide_window", False
        )
        try:
            # take_screenshot 按教程四步走：框选 → （编辑图片）→ 确定完成，
            # 最终图像已拷进剪贴板；返回 None 表示取消或另存了文件
            # ★ 1.9.12（§2.152）：不传 self —— 本窗可能刚被 hide()，
            #   而 Qt 的子窗口在父窗口隐藏时连 show() 都不可见，
            #   全屏遮罩就永远出不来（详见 _capture_for）。
            image = take_screenshot(None)
        except Exception as exc:  # noqa: BLE001
            # 打包版没有控制台，异常直接抛到 Qt 槽里等于**静默消失** ——
            # 用户只会觉得"点了截图没反应"（§2.35）。
            self._on_log(tr('截图失败：{0}').format(exc))
            image = None
        finally:
            if hid_for_capture and was_visible:
                self.show()
                self.raise_()

        if image is None:
            if ip is not None:
                # §2.35：以前这里静默 return —— 用户点了截图、遮罩没出/选区
                # 失败时看不出是"自己取消了"还是"没采到"，以为程序坏了。
                self._on_log("截图未生成（取消或采集失败），未发送。")
                return
            self._on_log("截图已取消。")
            return

        if ip is None:
            # 热键触发且没有打开的聊天窗：图已在剪贴板，提示去哪贴
            self._on_log("截图已复制到剪贴板（没有打开的聊天窗，Ctrl+V 粘贴到需要的地方）。")
            return

        # 存一份到图片目录（不只是临时目录）：聊天记录里的图重开程序还要显示
        path = save_image_to_temp(image, folder=self._image_dir())
        if not path:
            path = save_image_to_temp(image)
        if not path:
            QMessageBox.warning(self, tr("截图"), tr("无法写入临时文件，截图未发送。"))
            return
        # ★ §2.36 用户要求（也是原版行为）：截图完成 → 图片**放进聊天输入区**，
        #   用户点「发送」才真的发给对方。以前是截完立刻发出去，用户没机会
        #   确认/配一句话。
        win = self.open_chat(ip)
        win.add_pending_image(path)
        self._on_log("截图已放进聊天输入区，点「发送」发给对方。")

    def _image_dir(self) -> str:
        """截图/收图的落盘目录（主窗口发图时先存这儿，再发出去）。

        ★ 1.9.6（§2.146）：走 ``image_write_dir``，配置里的下载目录
        "存在但写不进去"时自动退到临时目录 —— 否则截图会**静默存不下来**。
        """
        return image_write_dir(self.app.settings.download_dir)

    def _toggle_toolbar(self, checked: bool) -> None:
        # 原版的"工具栏"就是好友列表上方那一排图标，不是横向 QToolBar
        self.icon_bar.setVisible(checked)

    def _toggle_statusbar(self, checked: bool) -> None:
        self.statusBar().setVisible(checked)

    def _export_settings(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        target, _ = QFileDialog.getSaveFileName(
            self, tr("导出设置"), "linx-settings.json", "JSON (*.json)"
        )
        if not target:
            return
        try:
            self.app.export_settings(target)
        except (OSError, TypeError, ValueError) as exc:
            QMessageBox.warning(self, tr("导出设置"), str(exc))
            return
        self._on_log(tr('设置已导出到 {0}').format(target))

    def _import_settings(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        source, _ = QFileDialog.getOpenFileName(self, tr("导入设置"), "", "JSON (*.json)")
        if not source:
            return
        try:
            self.app.import_settings(source)
        except (OSError, TypeError, ValueError) as exc:
            QMessageBox.warning(self, tr("导入设置"), str(exc))
            return
        self.apply_theme()
        self.refresh_peers()
        self._on_log("设置已导入")

    def _backup_data(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        target, _ = QFileDialog.getSaveFileName(
            self, tr("备份聊天数据"), f"linx-backup-{time.strftime('%Y%m%d')}.db",
            "SQLite 数据库 (*.db)"
        )
        if not target:
            return
        try:
            self.app.backup_history(target)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            QMessageBox.warning(self, tr("备份聊天数据"), str(exc))
            return
        self._on_log(tr('已备份到 {0}').format(target))

    def _restore_data(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        source, _ = QFileDialog.getOpenFileName(self, tr("还原聊天数据"), "", "SQLite 数据库 (*.db)")
        if not source:
            return
        if QMessageBox.question(
            self, tr("确认还原"), tr("还原会覆盖当前聊天数据，确定继续？")
        ) != QMessageBox.Yes:
            return
        try:
            self.app.restore_history(source)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, tr("还原聊天数据"), str(exc))
            return
        self.refresh_peers()
        self._on_log("数据已还原")

    def _open_data_dir(self) -> None:
        reveal_in_file_manager(data_dir())

    # ==================================================================
    # 主题
    # ==================================================================

    def _apply_chrome_metrics(self) -> None:
        """按界面格局调固定尺寸 / 头像画法（Apple 格局专用的一套度量）。

        classic / modern 格局下这里恢复的全是原版实测值，不影响既有观感：
          * 标题栏 32px（classic 20px）、顶部 2px 边线隐去（高度 0）；
          * 图标行 40px（classic 32px），图标 22px；
          * 搜索框左右留 8px、做成胶囊；
          * 头像切到"圆形首字母"，好友行加高到 46px（分组 26px）；
          * 左下主菜单圆钮图标缩到 24px（实心蓝圆上反白）。
        """
        p = self.theme.palette
        apple = bool(getattr(p, "is_apple", False))
        tb = getattr(self, "title_bar", None)
        if tb is not None:
            tb.setFixedHeight(32 if apple else 20)
            tb.title_label.setContentsMargins(0, 0, 0, 0 if apple else 4)
            lay = tb.layout()
            if lay is not None:
                lay.setContentsMargins(12 if apple else 2, 0, 10 if apple else 11, 0)
        edge = getattr(self, "top_edge", None)
        if edge is not None:
            edge.setFixedHeight(0 if apple else 2)
        bar = getattr(self, "icon_bar", None)
        if bar is not None:
            bar.setFixedHeight(40 if apple else 32)
        for btn in getattr(self, "icon_tabs", []):
            btn.setFixedHeight(40 if apple else 32)
            asset = self._icon_assets.get(btn, "")
            if not icons.has_bitmap(asset):
                side = 22 if apple else 26
                btn.setIconSize(QSize(side, side))
        me_btn = getattr(self, "me_button", None)
        if me_btn is not None and not icons.has_bitmap("menu-ball"):
            side = 24 if apple else 34
            me_btn.setIconSize(QSize(side, side))
        wrap = getattr(self, "_search_wrap_layout", None)
        if wrap is not None:
            if apple:
                wrap.setContentsMargins(8, 4, 8, 6)
            else:
                wrap.setContentsMargins(0, 3, 0, 1)
        row = getattr(self, "_search_row_layout", None)
        if row is not None:
            if apple:
                row.setContentsMargins(8, 0, 8, 0)
                row.setSpacing(6)
            else:
                row.setContentsMargins(4, 0, 6, 0)
                row.setSpacing(3)
        # 资料区第一行：Apple 格局"名字在前、状态靠右"（名字是主角）；
        # classic 保持原版"●在线▾ 名字"的顺序。
        srow = getattr(self, "_status_row", None)
        if srow is not None and hasattr(self, "me_name"):
            # 状态下拉在 Apple 格局用 10pt 字，原来 24px 宽会把"在线"裁掉半个字
            self.status_combo.setFixedWidth(36 if apple else 24)
            self.status_combo.setFixedHeight(22 if apple else 16)
            self.status_arrow.setFixedWidth(8 if apple else 6)
            parts = [self.status_dot, self.status_combo, self.status_arrow, self.me_name]
            for w in parts:
                srow.removeWidget(w)
            if apple:
                srow.addWidget(self.me_name, 1)
                srow.addWidget(self.status_dot, 0)
                srow.addWidget(self.status_combo, 0)
                srow.addWidget(self.status_arrow, 0)
            else:
                srow.addWidget(self.status_dot, 0)
                srow.addWidget(self.status_combo, 0)
                srow.addWidget(self.status_arrow, 0)
                srow.addWidget(self.me_name, 1)
        # 头像画法 + 好友树行高
        from . import widgets as _widgets

        _widgets.set_avatar_style("monogram" if apple else "person")
        if apple:
            theme.set_tree_metrics({"group_row": 26, "peer_row": 46, "indent": 0})
        else:
            from . import skin_package as _skin

            theme.set_tree_metrics(_skin.tree_metrics_for(self.app.settings.skin))
        for w in QApplication.allWidgets():
            if isinstance(w, InitialsAvatar):
                w.set(w._text)

    def _apply_app_icon(self) -> None:
        """任务栏 / Alt+Tab 图标：同时设到 QApplication 与所有顶层窗口。

        ★ 2026-12-19：以前只给主窗 ``setWindowIcon`` —— 聊天窗等顶层窗口
        自身的 ``windowIcon()`` 是空的，切到它们时 Windows 任务栏按钮就退回
        系统默认的“通用程序”图标（用户截图：运行一段时间后图标变了）。
        主窗 + 应用级图标都设上；已存在的顶层窗口逐个同步，之后新建的窗口
        由 Qt 从 ``QApplication.windowIcon()`` 自动继承。
        """
        icon = make_app_icon(self.theme.palette)
        self.setWindowIcon(icon)
        app = QApplication.instance()
        if app is None:
            return
        app.setWindowIcon(icon)
        for w in app.topLevelWidgets():
            if w is not self:
                w.setWindowIcon(icon)

    def apply_theme(self) -> None:
        s = self.app.settings
        was_visible = self.isVisible()
        self.theme = ThemeState(
            palette=get_palette(s.skin), font_family=s.font_family, font_size=s.font_size
        )
        palette = self.theme.palette
        apple = bool(getattr(palette, "is_apple", False))
        # Apple 格局的基准字号比 classic 大一档（10pt vs 9pt）：9pt 无衬线中文
        # 发虚，Apple 的正文基准是 13px（≈10pt@96dpi）。
        ui_size = max(s.font_size, 10) if apple else s.font_size
        qapp = QApplication.instance()
        if qapp is not None:
            # §2.21：界面字体设成原版那种**单色点阵**（宋体内嵌字模 + Tahoma
            # 无抗锯齿）。必须在 setStyleSheet **之前**设：QSS 只覆盖
            # family/size，不会碰 styleStrategy，所以两者互不冲突。
            apply_global_font(qapp, s.font_family, ui_size, chrome=palette.chrome)
            # ★★ 1.9.75（§2.229）：**样式表没变就别重设**。
            #   `QApplication.setStyleSheet()` 会把**当前所有存活控件**重新
            #   polish 一遍 —— 是平方级的。测试里每建一个主窗口就调一次，
            #   跑到几十个窗口时整个进程像卡死（`test_ui_smoke` 整体跑必挂，
            #   单条跑全过；faulthandler 抓到的栈就停在 setStyleSheet）。
            #   正常使用也受益：多开聊天窗/换主题时才重设一次。
            qss = self.theme.qss()
            if qss != getattr(self, "_applied_qss", None):
                qapp.setStyleSheet(qss)
                self._applied_qss = qss
            # ★ 1.9.35（§2.179）tooltip 的颜色**不能只靠 QSS**：Windows 上
            #   QToolTip 可能走系统原生气泡，那条路径只有 ``color`` 参与、
            #   ``background-color`` 被忽略 ⇒ 深色系统下就是「黑底 + 深字」，
            #   用户看到一团黑（原话：「悬停上去黑黢黢的一坨是个什么玩意」）。
            #   这里把 palette 的两个 tooltip 角色也一起写死，样式绘制与原生
            #   绘制两条路都按皮肤配色走。
            tip_palette = qapp.palette()
            tip_palette.setColor(
                QPalette.ToolTipBase, QColor(self.theme.palette.panel_bg)
            )
            tip_palette.setColor(
                QPalette.ToolTipText, QColor(self.theme.palette.text)
            )
            qapp.setPalette(tip_palette)
            # ★ 1.9.35（§2.179）按钮的提示改成自绘气泡：系统原生 tooltip 在
            #   深色系统下是"黑底深字"，QSS 拦不住。见 linx/ui/tooltip.py。
            tooltip_mod.install(qapp)
            tooltip_mod.apply_palette(self.theme.palette)

        # 自绘图标颜色是烧进位图的 —— 换肤时必须整批重画，否则会留下旧皮肤的描边
        self._apply_chrome_metrics()
        self.peer_tree.apply_palette(self.theme.palette)
        self.peer_tree.set_current_skin(s.skin)
        self._refresh_main_icons()
        self.title_bar.apply_palette(self.theme.palette)
        self._notice_close.setIcon(
            icons.icon("close", self.theme.palette.notice_fg_c,
                       hover_color=self.theme.palette.notice_link_c)
        )
        self._notice_close.setIconSize(QSize(9, 9))
        self.notice_label.setText(
            tr('提示:<a href="#notice" style="color:%s;">点击查看此版本的更新内容!</a>')
            % self.theme.palette.notice_link_c
        )
        # ★ 有原版位图就**保持位图不动**（§2.19）：原版那颗放大镜是深蓝彩色位图，
        #   自绘那颗是 text_muted 单色，颜色和形状都差一截。
        #   这里以前是无条件覆盖成自绘的 —— 直接后果就是 `_build_search_row()`
        #   里刚设好的位图被 `apply_theme()` 顺手擦掉（实测：构造完 label 的
        #   pixmap 变成 14×14，而抠出来的位图是 13×13）。
        if not icons.has_bitmap("search-glass"):
            self.search_icon.setPixmap(
                icons.pixmap("search", self.theme.palette.text_muted, 14)
            )
        for win in self.chat_windows.values():
            # 用 apply_palette 而不是直接赋属性：聊天窗的工具条图标是自绘的，
            # 消息区的字符颜色在写入时就固化了，两者都必须在换肤时重建。
            win.apply_palette(self.theme.palette)

        self.setWindowOpacity(max(0.4, min(1.0, s.opacity)))
        if getattr(self, "_wayland", False) and was_visible:
            # 运行期换肤不重建原生 Wayland 窗口（避免 xdg_surface 配置期段错误）
            self._topmost = bool(s.always_on_top)
        else:
            self.setWindowFlag(Qt.WindowStaysOnTopHint, bool(s.always_on_top))
            # setWindowFlag 会隐藏窗口，只有原本可见时才恢复，避免"启动即最小化"被打断
            if was_visible:
                self.show()

        if self.tray is not None:
            self.tray.apply_palette(self.theme.palette)
        self._apply_app_icon()
        self._update_me_header()
        self.refresh_peers()

    # ==================================================================
    # 托盘 / 生命周期
    # ==================================================================

    def _toast(self, title: str, message: str, *, on_click=None, key: str = "") -> bool:
        """系统通知（Windows 任务栏气泡 / Linux libnotify / macOS 通知中心）。

        ★★ 1.10.4（用户 2026-12-11）：**聊天窗开着时不要弹系统消息** ——
        单聊、群聊都一样，且与平台无关（同一个 ``QSystemTrayIcon.showMessage``
        出口，Windows/Linux/macOS 行为一致）。

        ``key`` 是会话标识（单聊=对端 IP，群聊=``grp:<群号>``）。给了 key 且该
        会话的窗口正开着，就只在状态栏/日志留一行，不打扰用户。
        """
        #: 是否真的弹了系统通知（False = 被"窗口已开"抑制，调用方/测试可据此判断）
        checker = getattr(self, "_chat_window_open", None) if key else None
        if key and callable(checker) and checker(key):
            # 窗口就在用户眼前：不弹系统通知，只**闪一下任务栏按钮**（Qt 的
            # alert 在 Windows 是任务栏闪烁、Linux 是 urgency hint、macOS 是
            # Dock 跳动 —— 一条代码覆盖三平台）。
            self._alert_chat_window(key)
            self._on_log(f"{title}：{message}")
            return False
        if self.tray is not None and self.tray.isVisible():
            self.tray.notify(title, message, on_click=on_click)
        else:
            self._on_log(f"{title}：{message}")
        return True

    def _on_tray_double_click(self) -> None:
        """双击托盘：**有闪烁会话就开那个聊天窗**，否则把主界面请出来。

        1.10.5 以前这里有两个坑（2026-12-11 用户报障）：
        - 展开后只保护 2.5 秒，鼠标还在托盘角，时间一到又缩回 3px 边条，
          用户看到的就是"双击了没反应"；
        - 提醒的会话窗口若已不存在，点击被"虚"耗掉，主界面同样不出现。
        """
        if self._alert_keys:
            key = sorted(self._alert_keys)[0]
            self._alert_keys.discard(key)
            if self._show_alert_target(key):
                if not self._alert_keys and self.tray is not None:
                    self.tray.stop_blinking()
                return
            # 目标窗口已不在（或根本打不开）→ 当普通"叫出主界面"处理
        self._show_main_window()

    def _show_alert_target(self, key: str) -> bool:
        """打开并激活某个会话的窗口（单聊或群聊）；窗口不存在返回 False。"""
        win = self._chat_window_for(key)
        if win is None:
            return False
        try:
            win.show()
            win.raise_()
            win.activateWindow()
            return True
        except Exception:                                    # noqa: BLE001
            return False

    def _show_main_window(self) -> None:
        """把主界面显示出来并拉到最前（贴顶收起时先展开）。"""
        self._dock_wait_enter = True          # 保持展开，直到鼠标移到面板上
        self._dock_hold_until = time.monotonic() + 2.5
        if self._docked:
            self._undock()                    # 3px 边条 → 正常高度
        if not self.isVisible() or self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        # 被别的窗口压着时，raise/activate 有时会被系统拦下：短时置顶一下，
        # 400ms 后交还（changeEvent 里已有"拿到前台就撤置顶"的逻辑）。
        if not self.isActiveWindow():
            self._set_topmost(True)
            QTimer.singleShot(400, lambda: self._set_topmost(bool(self._topmost)))

    def _toggle_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """点 X：默认照原版退出（带确认）；勾了"关闭主面板时不退出"才藏托盘。

        §2.33 之前这里是"总是最小化到托盘"—— 与原版截图里那颗
        **默认不勾**的「关闭主面板时，不退出程序,最小化到任务栏」矛盾。
        现在按配置走：勾选 = 隐藏到托盘；不勾 = 走 quit_app 的确认退出。
        """
        if self._force_quit or self.tray is None:
            self._real_quit()
            event.accept()
            return

        if bool(getattr(self.app.settings, "close_to_tray", False)):
            event.ignore()
            self.hide()
            self._toast("已最小化", "程序仍在后台运行，双击托盘图标可恢复")
        else:
            event.ignore()
            self.quit_app()

    def restart_app(self) -> bool:
        """重启应用：**旧进程先释放端口 → 再拉新进程 → 旧进程退出**。

        ★★ 1.9.80（§2.239）：用户实测抓到两处硬伤 ——
        1. 老代码里 ``log`` 没定义，``QProcess.startDetached()`` 之后立刻
           ``NameError``，导致 ``QTimer.singleShot(0, self._quit_for_restart)``
           根本没执行：新进程起来了，老进程还活着；
        2. 新进程一上来就抢 2425，必然 ``WinError 10048``，界面虽开但引擎降级。

        现在严格按三步走：先 ``app.stop()`` 关掉 UDP/TCP 监听并落盘，再拉起
        带 ``--wait-port`` 的新进程（即使 OS 还没完全释放也有兜底等待），
        最后在下一轮事件循环里真退老进程。任何一步失败都不许留下"两个进程"。
        """
        if getattr(self, "_restarting", False):
            log.info("重启已经在进行中，忽略重复请求")
            return True
        self._restarting = True

        program, args = _restart_command()
        args = list(args)
        if "--wait-port" not in args:
            # 8 秒够 OS 收尾；20 秒会让用户看着"没反应"（窗口是在等待之后才建的）
            args += ["--wait-port", "8"]
        # ★ 1.9.94（§2.258）：握手令牌。新实例把窗口建好后写标记文件，
        #   我们见到标记才退；见不到就恢复旧实例，绝不留下空桌面。
        token = _new_restart_token()
        if "--restart-token" in args:
            idx = args.index("--restart-token")
            del args[idx:idx + 2]
        args += ["--restart-token", token]
        restart_log = os.path.join(data_dir(), "linx-restart.log")

        # ① 旧进程先停引擎、释放 UDP 2425 / TCP 2425，并把设置落盘。
        #    这里只 stop 不 shutdown：数据库要等退出信号再关，避免新进程
        #    启动时撞上尚未完全关闭的 SQLite 句柄。
        try:
            # ★ 1.9.95（§2.259）：必须连数据库一起关 —— 只停引擎的话，新实例
            #   一上来建表就撞 "database is locked"，然后旧实例等握手、新实例
            #   卡在错误框，双方死锁（用户在 Linux 上看到的就是这个）。
            self.app.prepare_restart()
            log.info("重启应用：旧实例已释放端口、关闭数据库并保存设置")
        except Exception:                                    # noqa: BLE001
            log.exception("重启前停止引擎失败，仍将继续拉起新实例")

        # ② 拉起新进程。失败就把老实例的引擎重新拉起来，绝不让用户卡在
        #    "端口已释放、程序还在、但收不到消息"的半死状态。
        started, proc = _spawn_detached(program, args, os.getcwd(), restart_log)
        if not started:
            self._restart_failed(tr("没能启动新进程"), restart_log)
            return False
        log.info(
            "重启应用：已拉起 %s %s（pid=%s），等待新实例握手",
            program, args, getattr(proc, "pid", "-"),
        )

        # 等新实例的握手标记（窗口真的建出来了）。旧实例**先不退** ——
        # 这正是"退出后没有新窗口"的止血点。
        self._restart_proc = proc
        self._restart_token = token
        self._restart_log = restart_log
        self._restart_deadline = time.monotonic() + 20.0
        # ★ 1.10.6：Linux 上"只关闭没启动"需要证据 —— 把拉起参数、工作目录、
        #   子进程 pid、握手标记路径全部记下来；子进程日志单独落到
        #   data/linx-restart.log（`_spawn_detached` 已重定向）。
        log.info(
            "重启应用：诊断 program=%s args=%s cwd=%s pid=%s marker=%s log=%s",
            program, args, os.getcwd(), getattr(proc, "pid", "-"),
            _restart_marker_path(token), restart_log,
        )
        QTimer.singleShot(250, self._restart_wait)
        return True

    def _restart_wait(self) -> None:
        """轮询新实例的握手标记；见到→旧实例退出，进程死了/超时→恢复旧实例。"""
        token = getattr(self, "_restart_token", "")
        marker = _restart_marker_path(token) if token else ""
        proc = getattr(self, "_restart_proc", None)
        if marker and os.path.exists(marker):
            try:
                os.remove(marker)
            except OSError:
                pass
            log.info(
                "重启应用：新实例已就绪（pid=%s），旧实例退出",
                getattr(proc, "pid", "-"),
            )
            # 这里已经在定时器回调里（不在菜单的嵌套事件循环里），直接退即可
            self._quit_for_restart()
            return
        code = proc.poll() if proc is not None else None
        if proc is not None and code is not None:
            self._restart_failed(
                tr("新进程启动后退出（退出码 {0}）").format(code),
                getattr(self, "_restart_log", ""),
            )
            return
        if time.monotonic() >= getattr(self, "_restart_deadline", 0.0):
            self._restart_failed(
                tr("新进程 20 秒内没有完成启动"),
                getattr(self, "_restart_log", ""),
            )
            return
        QTimer.singleShot(250, self._restart_wait)

    def _restart_failed(self, reason: str, log_path: str) -> None:
        """重启失败：恢复旧引擎 + 如实告知日志位置，绝不让用户剩个空桌面。"""
        log.error("重启应用失败：%s（子进程日志：%s）", reason, log_path or "-")
        restored = False
        try:
            restored = bool(self.app.cancel_restart())   # 重开数据库 + 重启引擎
        except Exception:                                    # noqa: BLE001
            log.exception("恢复旧实例引擎失败")
        if not restored:
            # 引擎没救回来：必须明说，否则界面活着、消息全发不出去
            log.error("重启失败且引擎未能恢复，当前实例已无法收发消息")
            QMessageBox.warning(
                self, tr("重启应用"),
                tr("新进程没有启动成功，旧实例的收发引擎也没能恢复。\n\n"
                   "请退出程序后重新打开；日志：\n{0}").format(log_path or "-"),
            )
        else:
            QMessageBox.warning(
                self, tr("重启应用"),
                tr("新进程没有启动成功：{0}\n\n旧实例已恢复收发，可继续使用。\n"
                   "若反复出现，把日志发给开发者：\n{1}").format(reason, log_path or "-"),
            )
        self._restarting = False

    def _quit_for_restart(self) -> None:
        """重启流程里的"真退出"：先兜底看门狗，再走正常退出路径。"""
        try:
            timer = threading.Timer(2.0, lambda: os._exit(0))
            timer.daemon = True          # 正常退出时随进程一起消失
            timer.start()
        except Exception:                                    # noqa: BLE001
            log.exception("重启看门狗启动失败（不影响正常退出）")
        self.quit_app()

    def reset_app(self) -> None:
        """重置应用：警示 → 确认 → 清空数据 → 重启到干净状态。

        ★ 1.9.64（§2.218）：用户要求「清空所有聊天记录和群信息，共享信息等，
        恢复成干净状态，生效前要警示，确认后再操作」。

        默认按钮是**取消**（``DestructiveRole`` 不做默认），避免手快回车就把
        数据清了。
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(tr("重置应用"))
        box.setText(tr("确定要清空所有数据吗？此操作不可撤销。"))
        box.setInformativeText(
            "将删除：\n"
            "  · 全部聊天记录（单聊 / 群聊 / 与多人对话）\n"
            "  · 全部群信息与群成员\n"
            "  · 共享文件列表与共享设置\n"
            "  · 好友列表缓存 / 备注 / 离线待发队列\n\n"
            "将保留：\n"
            "  · 个人资料与网络、界面设置\n"
            "  · 已经接收/发送过的文件本身\n\n"
            "清空后会**自动重启程序**。"
        )
        yes = box.addButton("清空并重启", QMessageBox.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not yes:
            return

        ok, detail = self.app.reset_all_data()
        log.info("重置应用：%s（%s）", tr("成功") if ok else tr("有失败项"), detail)
        if not ok:
            QMessageBox.warning(
                self, tr("重置应用"),
                tr('部分数据没能清掉：\n{0}\n\n仍将尝试重启。').format(detail),
            )
        self.restart_app()

    def quit_app(self) -> None:
        """退出：**直接退**，不弹任何"将无法接收消息"之类的确认框（用户点名）。"""
        self._force_quit = True
        self._real_quit()
        QApplication.quit()

    def _real_quit(self) -> None:
        self._hotkeys.unregister_all()
        for ip in list(self.chat_windows):
            win = self.chat_windows.pop(ip)
            win.blockSignals(True)
            win.close()
        # 聊天记录窗口是非模态的独立顶层窗口（§2.74），得手动收掉，
        # 否则"最后一个窗口关闭才退出"的判定会被它们干扰
        for viewer in list(getattr(self, "_history_viewers", {}).values()):
            viewer.blockSignals(True)
            viewer.close()
        getattr(self, "_history_viewers", {}).clear()
        # 群聊窗 / 文件共享窗同样是"没 parent 的独立顶层窗口"（§2.74/§2.82/§2.83），
        # 不手动收掉的话进程会被它们挂住（窗口还在，用户以为没退出）
        for attr in ("_group_window", "_share_window"):
            win = getattr(self, attr, None)
            if win is not None:
                win.blockSignals(True)
                win.close()
                setattr(self, attr, None)
        # ★ 1.9.0：聊天窗/联系人右键打开的「文件共享」窗每人对一个，也挂在
        #   self 上 —— 同样是没有 parent 的顶层窗，不收掉会挂住进程。
        for win in list(getattr(self, "_peer_share_windows", {}).values()):
            win.blockSignals(True)
            win.close()
        getattr(self, "_peer_share_windows", {}).clear()
        if self.tray is not None:
            self.tray.hide()
        self.aboutToQuit.emit()

    # ==================================================================
    # 关于
    # ==================================================================

    def _about(self) -> None:
        QMessageBox.about(
            self,
            tr('关于 {0}').format(APP_DISPLAY_NAME),
            tr("<h3>{0} {1}</h3><p>局域网即时通讯工具，兼容 IP Messenger (IPMSG) 协议，可与局域网飞秋用户通讯、互传文件。</p><p>使用 Python + PySide6 编写，可运行于 Windows / Linux。</p><p style='color:#888'>本项目为独立实现，MIT 许可证。</p>").format(APP_DISPLAY_NAME, __version__),
        )

    # ==================================================================
    # §2.17 照原版主窗口补上的动作
    # ==================================================================

    def _toggle_always_on_top(self, checked: bool) -> None:
        """气泡菜单第 1 项：主窗口始终保持在其他窗口前端。"""
        self.app.update_settings(always_on_top=bool(checked))
        flags = self.windowFlags()
        if checked:
            self.setWindowFlags(flags | Qt.WindowStaysOnTopHint)
        else:
            self.setWindowFlags(flags & ~Qt.WindowStaysOnTopHint)
        # 改窗口标志会让窗口隐藏，必须重新 show 一次
        self.show()
        self._on_log(tr('主窗口置前：{0}').format(tr('开') if checked else tr('关')))

    def _toggle_auto_hide_dock(self, checked: bool) -> None:
        """气泡菜单第 2 项：主面板自动停靠隐藏。

        主面板贴住屏幕顶部时自动收起成 3px 边条，鼠标移回上沿再滑出；
        收起靠压缩窗口高度实现，Windows / X11 / Wayland 都能生效。
        """
        self.app.update_settings(auto_hide_dock=bool(checked))
        if not checked and self._docked:
            self._undock(keep_topmost=False)
        self._on_log(
            tr("主面板自动停靠隐藏：开（面板贴顶后自动收起）")
            if checked
            else tr("主面板自动停靠隐藏：关")
        )

    def _toggle_auto_start(self, checked: bool) -> None:
        """气泡菜单第 3 项：开机自动运行此程序。

        真正写注册表 Run 键需要 pywin32；这里只落配置，并在界面上如实说明
        （打包成 exe 后由安装脚本 / 用户手工加入启动项）。
        """
        self.app.update_settings(auto_start=bool(checked))
        if checked:
            self._toast(
                "已记为开机自启",
                "复写版跨平台运行，不直接改注册表；\n"
                "打包版可把这个 exe 的快捷方式放进「启动」文件夹。",
            )
        self._on_log(tr('开机自动运行：{0}').format(tr('开') if checked else tr('关')))

    def _toggle_compact_profile(self, checked: bool) -> None:
        """「显示清爽资料」：资料区只留一行状态 + 昵称，收起头像和签名。

        高度也要跟着收 —— 只藏子控件的话会在资料区留一块 66px 的空白，
        比不清爽还难看（原版那 66px 是给头像 + 签名两行留的）。
        """
        self.app.update_settings(compact_profile=bool(checked))
        self.avatar.setVisible(not checked)
        self.signature_edit.setVisible(not checked)
        self.me_header.setFixedHeight(34 if checked else 66)
        # 刷新好友树：右键菜单里那两颗「显示清爽资料」勾选态要从**真实
        # 配置**出发重建 —— 否则开了之后菜单还显示未勾选，用户再点一次
        # 想恢复，实际又触发一次开启，**永远关不回去**（§2.33 用户实测）。
        self.refresh_peers()
        self._on_log(tr('显示清爽资料：{0}').format(tr('开') if checked else tr('关')))

    def _toggle_show_version(self, checked: bool) -> None:
        """「好友列表中暂时显示对方版本号」——重建列表让第二行缀上 ``v<版本>``。"""
        self.app.update_settings(show_peer_version=bool(checked))
        self.refresh_peers()
        self._on_log(tr('好友列表显示对方版本号：{0}').format(tr('开') if checked else tr('关')))

    def _toggle_auto_group(self, checked: bool) -> None:
        """「我的好友组下成员自动分组」——决定要不要按对端声明的组名建子分组。"""
        self.app.update_settings(auto_group=bool(checked))
        self.peer_tree.set_view_flags(
            auto_group=bool(checked),
            show_version=bool(self.app.settings.show_peer_version),
        )
        self.refresh_peers()

    def _move_peer_to_group(self, ip: str, group: str) -> None:
        """「把好友移动到组」——只改**本地视图**，不动对端声明的组名。"""
        self.app.set_peer_group(ip, group)
        self.refresh_peers()
        name = group or "我的好友"
        self._on_log(tr('已把 {0} 归到「{1}」（本地视图）').format(ip, name))

    def _new_group(self, ip: str) -> None:
        """「新建组」：输入组名，并把选中的好友放进去。"""
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(self, tr("新建组"), tr("组名："))
        name = (name or "").strip()
        if not ok or not name:
            return
        if ip:
            self.app.set_peer_group(ip, name)
        self.refresh_peers()
        self._on_log(tr('已新建本地分组「{0}」').format(name) + (tr('，{0} 已归入').format(ip) if ip else ""))

    def _rename_group(self, group: str) -> None:
        """「修改组名」——重命名本地视图分组。"""
        from PySide6.QtWidgets import QInputDialog

        if not group:
            return
        name, ok = QInputDialog.getText(self, tr("修改组名"), tr("新的组名："), text=group)
        name = (name or "").strip()
        if not ok or not name or name == group:
            return
        self.app.rename_local_group(group, name)
        self.refresh_peers()
        self._on_log(tr('组名「{0}」→「{1}」').format(group, name))

    def _show_notes_overview(self) -> None:
        """「查看所有备注用户信息资料」——把带备注的好友汇总成一个对话框。"""
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit

        rows = [
            f"{peer.note}　→　{peer.name}（{peer.host}）　{peer.ip}"
            for peer in self.app.engine.online_peers()
            if peer.note
        ]
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("查看所有备注用户信息资料"))
        dialog.resize(460, 320)
        layout = QVBoxLayout(dialog)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText("\n".join(rows) if rows else tr("还没有任何好友设过备注。"))
        layout.addWidget(view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText(tr("关闭"))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _diagnose_peer(self, ip: str) -> None:
        """「诊断对方在线状态」：立刻广播 + 报出我们掌握到的最后活跃时间。"""
        peer = self.app.peer(ip)
        self.app.refresh()
        if peer is None:
            self._toast("诊断对方在线状态", tr('{0}：库里没有它的记录').format(ip))
            return
        ago = max(0.0, time.time() - peer.last_seen)
        self._toast(
            "诊断对方在线状态",
            tr('{0}\nIP：{1}\u3000主机：{2}\n状态：{3}\u3000版本：{4}\n最后活跃：{5:.1f} 秒前（已重新广播上线包）').format(peer.display_name, peer.ip, peer.host or '—', peer.absence_label, peer.version or '未知', ago),
        )

    def _send_folder_to(self, ip: str) -> None:
        """「发送文件夹…」——选一个目录，展开成文件列表后逐个发。"""
        from PySide6.QtWidgets import QFileDialog

        directory = QFileDialog.getExistingDirectory(self, tr("选择要发送的文件夹"))
        if not directory:
            return
        import os

        paths: list[str] = []
        for root, _dirs, files in os.walk(directory):
            for name in files:
                paths.append(os.path.join(root, name))
        if not paths:
            self._toast("发送文件夹", "这个文件夹是空的。")
            return
        self._send_files(ip, paths, directory)


# ======================================================================
# 辅助
# ======================================================================


class _CornerGrip(QSizeGrip):
    """贴在父控件右下角的**透明**调整握把。

    原版没有这个控件（它靠窗口自带的系统边框拖拽改大小），但复写版是
    无边框窗口，不给一个握把就没法改大小。

    ⚠️ **必须自己贴角、不能进布局**：进了布局它会实占 12px，把底排
    两行图标整体挤左 7~10px —— 而原版行1/行2 的起始 x 是逐像素量过的，
    这点挤压会让"对齐"直接失效（实测踩过）。
    """

    SIZE = 12

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setStyleSheet("background: transparent; border: none; image: none;")
        parent.installEventFilter(self)
        self._reposition()

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.move(parent.width() - self.SIZE, parent.height() - self.SIZE)
            self.raise_()

    def paintEvent(self, event) -> None:  # noqa: N802, ARG002
        """**什么都不画**。

        ⚠️ `QSizeGrip` 默认会用当前 style 画那几道斜纹握把 —— 只设
        ``image: none`` 的样式表**拦不住**它（§2.19 实测：底排左下大圆钮
        右下角会多出一小段黑色锯齿，而原版那里干干净净）。
        拖拽改大小的能力在 mousePress/Move 里，跟绘制无关，所以这里
        直接重写成空实现，视觉上和原版一致。
        """

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Resize:
            self._reposition()
        return super().eventFilter(obj, event)


class FindPeerDialog(QDialog):
    """「查找列表中的好友」—— §2.18 照原版实测的对话框做的。

    原版：标题「查找列表中的好友」，一行「查找内容: [下拉] [查找]」，
    一行「查找项: ☑用户名 ☑主机名 ☑组名 ☑IP地址 ☑登录名 [关闭]」。
    """

    def __init__(self, window: "MainWindow", parent: Optional[QWidget] = None):
        super().__init__(parent or window)
        self.setWindowTitle(tr("查找列表中的好友"))
        self._window = window
        self.setFixedSize(310, 120)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel(tr("查找内容:")))
        self.query = QComboBox()
        self.query.setEditable(True)
        self.query.setMinimumWidth(120)
        row1.addWidget(self.query, 1)
        find = QPushButton(tr("查找"))
        find.clicked.connect(self._do_find)
        row1.addWidget(find)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel(tr("查找项:")))
        self.fields: dict[str, QCheckBox] = {}
        for name in ("用户名", "主机名", "组名", "IP地址", "登录名"):
            box = QCheckBox(name)
            box.setChecked(True)
            box.stateChanged.connect(self._do_find)
            self.fields[name] = box
            row2.addWidget(box)
        row2.addStretch(1)
        close = QPushButton(tr("关闭"))
        close.setObjectName("chatAction")
        close.clicked.connect(self.close)
        row2.addWidget(close)
        outer.addLayout(row2)

    def _do_find(self) -> None:
        """按勾选的字段过滤好友列表（原版是把命中的人显示在树里）。"""
        text = self.query.currentText().strip()
        self._window.peer_tree.search.setText(text)


def _host_name() -> str:
    """本机主机名（原版好友树里显示成 ``名字(主机名)``）。"""
    try:
        return socket.gethostname() or "localhost"
    except Exception:
        return "localhost"


def _restart_command() -> tuple[str, list[str]]:
    """重启时该执行什么命令。

    * 打包版（PyInstaller）：``sys.frozen`` 为真，直接再跑一次 ``sys.executable``；
    * 源码运行：``sys.executable`` 是 python.exe，要带上脚本路径。

    为什么要抽出来：``sys.argv[0]`` 在打包版里是 exe 自己，再拼一次会变成
    ``LinX.exe LinX.exe`` 的怪参数；源码运行时又反过来必须带脚本。
    """
    if getattr(sys, "frozen", False):
        return sys.executable, list(sys.argv[1:])
    return sys.executable, [os.path.abspath(sys.argv[0])] + list(sys.argv[1:])


def _new_restart_token() -> str:
    """每次重启一个随机令牌，用来把"新实例就绪"和别的启动区分开。"""
    return os.urandom(6).hex()


def _restart_marker_path(token: str) -> str:
    """握手标记文件：新实例写、旧实例等（两边都由 data_dir() 算，路径一致）。"""
    return os.path.join(data_dir(), f".restart-{token}.ok")


def _spawn_in_new_scope(program: str, args: list[str]) -> tuple[str, list[str]]:
    """Linux 上把"拉起命令"包进一个新的 systemd scope，避免被旧 scope 连坐。

    背景（真机日志 2026-12-11）：旧实例退出时 ``systemd --user`` 会回收它的
    cgroup，并给该 cgroup 内所有进程发 SIGTERM；``start_new_session`` 只换会话、
    不换 cgroup，于是刚起来的新实例在同一毫秒被杀，表现为"重启后闪退"。

    ``systemd-run --user --scope`` 会先建一个新 scope（新 cgroup）再 exec，
    旧 scope 拆除时与它无关。

    失败条件都退回原命令：非 Linux、没有 systemd-run、没有用户会话总线。
    """
    if not sys.platform.startswith("linux"):
        return program, args
    if not (os.environ.get("XDG_RUNTIME_DIR") and os.environ.get("DBUS_SESSION_BUS_ADDRESS")):
        return program, args
    runner = shutil.which("systemd-run")
    if not runner or not _systemd_scope_ready(runner):
        return program, args
    # --scope：在当前进程树里建新 cgroup 后 exec（scope 单元是瞬态的，
    # 命令exit后自动回收，不需要 --collect，且部分 systemd 版本不允许二者同用）
    return runner, ["--user", "--scope", "--quiet", program] + list(args)


_SCOPE_PROBE: dict[str, bool] = {}


def _systemd_scope_ready(runner: str) -> bool:
    """真的试一次 ``systemd-run --user --scope true``，能过才用。

    不猜：老发行版、容器、没有 dbus 的用户会话都会让 systemd-run 失败，
    那种情况下必须原样 spawn，否则"重启"直接变成"起不来"。
    """
    if runner in _SCOPE_PROBE:
        return _SCOPE_PROBE[runner]
    ok = False
    try:
        import subprocess as _sp

        res = _sp.run([runner, "--user", "--scope", "--quiet", "true"],
                      capture_output=True, timeout=5)
        ok = res.returncode == 0
    except Exception:                                       # noqa: BLE001
        ok = False
    _SCOPE_PROBE[runner] = ok
    return ok


def _spawn_detached(program: str, args: list[str], workdir: str,
                    log_path: str = ""):
    """拉起重启用的新进程，返回 ``(是否成功, Popen 句柄或 None)``。

    ★ 1.9.93（§2.257）：POSIX 不走 ``QProcess.startDetached``，改走
      ``subprocess.Popen(..., start_new_session=True)``：

      * Qt 的 startDetached 只是 fork/exec，新进程仍与旧进程同属**一个会话**。
        旧进程退出、终端关闭或会话回收时，新进程会被一起发 SIGHUP ——
        用户实测 Linux 下"重启应用"的结果是**只剩退出、没有新窗口**。
      * ``start_new_session`` 让新进程独立成为会话首进程，旧进程怎么退都
        带不走它。

    Windows 继续用 Qt 的实现（能正确继承桌面/窗口站），但拿不到句柄，
    只能信返回值 —— 所以调用方只在有句柄时才做存活校验。
    """
    if os.name == "nt":
        cmd = [program] + list(args)
        try:
            result = QProcess.startDetached(program, list(args), workdir)
            # PySide6 这个重载返回 (ok, pid) 元组；bool(元组) 恒为 True，
            # 直接 bool() 会把"启动失败"当成功（旧代码的坑）。
            ok = bool(result[0]) if isinstance(result, tuple) else bool(result)
            return ok, None
        except Exception:                                    # noqa: BLE001
            log.exception("拉起新进程失败（Windows）：%s", cmd)
            return False, None
    # ★★ 1.10.9（2026-12-11 真机日志定位）：Linux 上杀我们的是
    #   ``/usr/lib/systemd/systemd --user`` —— 旧实例退出时 systemd 回收它的
    #   cgroup scope，先给该 scope 内**所有**进程发 SIGTERM。``start_new_session``
    #   只换会话、不换 cgroup，所以新进程仍在旧 scope 里，一起被带走。
    #
    #   解法：用 ``systemd-run --user --scope`` 先给新进程建**新的** cgroup，
    #   再在里面 exec。旧 scope 怎么拆都动不到它。没有 systemd-run 时退回原样。
    original_program = program
    program, args = _spawn_in_new_scope(program, args)
    cmd = [program] + list(args)
    log.info("重启拉起：%s（新 scope=%s）", cmd, program != original_program)
    frozen = bool(getattr(sys, "frozen", False))
    # ★ 1.9.94：打包版原来的 stdout/stderr 是 DEVNULL —— 新进程一崩，什么线索
    #   都不留，用户只能看到"退出后没起来"。改为落到 linx-restart.log。
    sink = None
    try:
        if log_path:
            sink = open(log_path, "ab")
            sink.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} spawn =====\n".encode())
            sink.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=workdir or None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if frozen else None,
            stderr=(sink if sink is not None else (subprocess.DEVNULL if frozen else None)),
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        log.exception("拉起新进程失败（POSIX）：%s", cmd)
        return False, None
    finally:
        if sink is not None:
            sink.close()          # 子进程已 dup 走 fd，父进程关掉不影响它
    return proc.poll() is None, proc


def _iter_actions(menu: QMenu) -> list[QAction]:
    """递归收集菜单（含子菜单）里的所有**叶子**动作。"""
    out: list[QAction] = []
    for act in menu.actions():
        sub = act.menu()
        if sub is not None:
            out.extend(_iter_actions(sub))
        else:
            out.append(act)
    return out


def _add(menu: QMenu, text: str, shortcut: Optional[str], slot, *,
         checkable: bool = False, checked: bool = False) -> QAction:
    act = QAction(text, menu)
    if shortcut:
        act.setShortcut(QKeySequence(shortcut))
    act.setCheckable(checkable)
    act.setChecked(checked)
    if checkable:
        act.toggled.connect(slot)
    else:
        act.triggered.connect(lambda _=False: slot())
    menu.addAction(act)
    return act


