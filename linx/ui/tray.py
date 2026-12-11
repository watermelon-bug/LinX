"""系统托盘。

对应飞秋的最小化到托盘行为。图标是**代码绘制**的（一个气泡 + 一个圆点），
理由和头像一样：原版托盘图标是内置位图资源，我们不复用它的字节，
自己画一个语义等价的（"聊天"）反而更清晰，还能跟随皮肤变色。

托盘菜单里除了显隐主窗口，还放了用户状态切换、刷新、退出——
这样"最小化到托盘"之后不必先打开主窗口才能改状态。
"""

from __future__ import annotations

import sys

from typing import Callable, Optional

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from ..protocol.constants import ABSENCE_STATES
from .. import APP_DISPLAY_NAME
from .theme import Palette
from ..i18n import tr


def make_app_icon(palette: Palette, size: int = 64) -> QIcon:
    """绘制应用图标：圆角方形底 + 聊天气泡。"""
    icon = QIcon()
    for s in (16, 24, 32, 48, 64, 128):
        icon.addPixmap(_render_icon(palette, s))
    _ = size
    return icon


def make_alert_icon(palette: Palette) -> QIcon:
    """提醒用的图标：正常图标 + 右上角红点（托盘闪烁时与正常图标交替）。

    ★ 1.10.4（用户 2026-12-11）：聊天窗开着时不弹系统通知，改为**任务栏 +
    托盘图标闪烁，直到用户激活那个聊天窗**。
    """
    icon = QIcon()
    dot = QColor("#e5484d")
    for size in (16, 24, 32, 48, 64, 128):
        px = _render_icon(palette, size)
        painter = QPainter(px)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            painter.setPen(Qt.NoPen)
            painter.setBrush(dot)
            d = max(4.0, size * 0.42)
            painter.drawEllipse(px.width() - d, 0, d, d)
        finally:
            painter.end()
        icon.addPixmap(px)
    return icon


def _render_icon(palette: Palette, size: int) -> QPixmap:
    px = QPixmap(size, size)
    px.fill(Qt.transparent)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.Antialiasing, True)
    try:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(palette.primary))
        radius = max(2.0, size * 0.22)
        painter.drawRoundedRect(0, 0, size, size, radius, radius)

        # 气泡
        painter.setBrush(QColor("#ffffff"))
        bw = size * 0.62
        bh = size * 0.46
        bx = (size - bw) / 2
        by = size * 0.22
        path = QPainterPath()
        path.addRoundedRect(bx, by, bw, bh, bh * 0.34, bh * 0.34)
        # 小尾巴
        tail = QPainterPath()
        tail.moveTo(bx + bw * 0.28, by + bh - 1)
        tail.lineTo(bx + bw * 0.22, by + bh + size * 0.16)
        tail.lineTo(bx + bw * 0.52, by + bh - 1)
        tail.closeSubpath()
        path = path.united(tail)
        painter.drawPath(path)

        # 气泡里的三个点
        painter.setBrush(QColor(palette.primary))
        dot = max(1.0, size * 0.055)
        cy = by + bh / 2
        for offset in (-1, 0, 1):
            painter.drawEllipse(
                bx + bw / 2 + offset * dot * 3.0 - dot, cy - dot, dot * 2, dot * 2
            )
    finally:
        painter.end()
    return px


class TrayIcon(QSystemTrayIcon):
    """托盘图标与菜单。"""

    showHideRequested = Signal()
    refreshRequested = Signal()
    settingsRequested = Signal()
    transferPanelRequested = Signal()
    absenceChanged = Signal(int)
    quitRequested = Signal()
    activatedDoubleClick = Signal()

    def __init__(
        self,
        palette: Palette,
        user_name: str,
        *,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.palette = palette
        self.user_name = user_name
        self._normal_icon = make_app_icon(palette)
        self._alert_icon = make_alert_icon(palette)
        self.setIcon(self._normal_icon)
        self.setToolTip(f"{APP_DISPLAY_NAME} — {user_name}")
        #: 托盘闪烁（有未看的会话时一直闪，直到对应聊天窗被激活）
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(500)
        self._blink_timer.timeout.connect(self._blink_tick)
        self._blink_on = False
        #: 当前挂在「点击通知」上的槽（只断开它，别用无参 disconnect）
        self._click_slot = None

        self._menu = QMenu()
        self._build_menu()
        self.setContextMenu(self._menu)
        self.activated.connect(self._on_activated)
        #: 主窗口注入 ``lambda: settings``（惰性读 tray_left_click_show，§2.33）
        self._left_click_show = lambda: None

    # ------------------------------------------------------------------

    def _build_menu(self) -> None:
        self._menu.clear()

        act_show = QAction(tr("显示/隐藏主窗口"), self)
        act_show.triggered.connect(self.showHideRequested.emit)
        self._menu.addAction(act_show)
        self._menu.addSeparator()

        status_menu = self._menu.addMenu(tr("我的状态"))
        self._status_group = QActionGroup(status_menu)
        self._status_group.setExclusive(True)
        self._status_actions: dict[int, QAction] = {}
        for code, label in ABSENCE_STATES.items():
            act = QAction(label, status_menu)
            act.setCheckable(True)
            act.setChecked(code == 0)
            act.triggered.connect(lambda _=False, c=code: self.absenceChanged.emit(c))
            self._status_group.addAction(act)
            status_menu.addAction(act)
            self._status_actions[code] = act

        self._menu.addSeparator()

        act_refresh = QAction(tr("刷新在线列表"), self)
        act_refresh.triggered.connect(self.refreshRequested.emit)
        self._menu.addAction(act_refresh)

        # 「文件传输」这一项删掉了：原版主窗口没有传输面板，
        # 收发进度都在具体好友的聊天窗里看（见 §2.14）。

        act_settings = QAction(tr("设置…"), self)
        act_settings.triggered.connect(self.settingsRequested.emit)
        self._menu.addAction(act_settings)

        self._menu.addSeparator()

        act_quit = QAction(tr("退出"), self)
        act_quit.triggered.connect(self.quitRequested.emit)
        self._menu.addAction(act_quit)

    # ------------------------------------------------------------------

    def _on_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.DoubleClick:
            self.activatedDoubleClick.emit()
        elif reason == QSystemTrayIcon.Trigger:
            # 左键单击：默认无动作；勾了「左键单击托盘图标打开主界面」才响应
            # （§2.33 原版系统设置页同名选项，默认不勾）
            #
            # ★ 1.10.6（用户 2026-12-11：Linux 上双击托盘没反应）：
            #   Linux 的托盘后端（appindicator / StatusNotifier）**多数不派发
            #   DoubleClick**，只有 Trigger。所以 Linux 上单击就按"双击"处理，
            #   否则该功能在这些桌面上等于不存在。
            if sys.platform.startswith("linux") or getattr(
                self._left_click_show, "tray_left_click_show", False
            ):
                self.activatedDoubleClick.emit()

    def set_left_click_show(self, provider) -> None:
        """主窗口注入 ``lambda: settings.tray_left_click_show``（惰性读配置）。"""
        self._left_click_show = provider

    def set_absence(self, absence: int) -> None:
        act = self._status_actions.get(absence)
        if act is not None:
            act.setChecked(True)

    def set_user_name(self, name: str) -> None:
        self.user_name = name
        self.setToolTip(f"{APP_DISPLAY_NAME} — {name}")

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
        self._normal_icon = make_app_icon(palette)
        self._alert_icon = make_alert_icon(palette)
        self.setIcon(self._alert_icon if self._blink_on else self._normal_icon)

    def _blink_tick(self) -> None:
        self._blink_on = not self._blink_on
        self.setIcon(self._alert_icon if self._blink_on else self._normal_icon)

    def start_blinking(self) -> None:
        """开始闪托盘图标（幂等）。"""
        if not self._blink_timer.isActive():
            self._blink_timer.start()

    def stop_blinking(self) -> None:
        """停止闪烁并恢复常态图标。"""
        if self._blink_timer.isActive():
            self._blink_timer.stop()
        self._blink_on = False
        self.setIcon(self._normal_icon)

    @property
    def is_blinking(self) -> bool:
        return self._blink_timer.isActive()

    def notify(self, title: str, message: str, *, msecs: int = 4000, on_click: Optional[Callable[[], None]] = None) -> None:
        """弹一条气泡通知。点击通知的可选回调需要临时连一次信号。"""
        if on_click is not None:
            # ★ 只断开上一次那个槽。无参 ``disconnect()`` 在没有连接时会让
            #   libpyside 打 "Failed to disconnect (None)" 警告（退出时刷屏），
            #   而且会把别人连的槽一并断掉。
            if self._click_slot is not None:
                try:
                    self.messageClicked.disconnect(self._click_slot)
                except (RuntimeError, TypeError):
                    pass
            self._click_slot = lambda: on_click()
            self.messageClicked.connect(self._click_slot)
        self.showMessage(title, message, self.icon(), msecs)


def tray_available() -> bool:
    from PySide6.QtWidgets import QApplication

    return QSystemTrayIcon.isSystemTrayAvailable() and QApplication.instance() is not None


_ = QSize
