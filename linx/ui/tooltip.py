# -*- coding: utf-8 -*-
"""自绘 tooltip 气泡（§2.179，1.9.35）。

## 为什么不用 ``QToolTip`` 的样式表

用户 2026-11-22：「**悬停上去黑黢黢的一坨是个什么玩意，那个下三角也是，
群聊窗口里面也是这样**」（附截图：编辑条下方一个**黑底、深色字**的横条）。

`QToolTip` 的 QSS 规则我们早就写了（白底 + 深字 + 1px 边框），在源码环境里实测
也是白底；但在 Windows 上 QToolTip 可能走**系统原生气泡**（跟随系统深色模式），
那条路径只有 ``color`` 参与、``background-color`` 完全不画 ⇒ 深色系统下就变成
「黑底 + 深字」，字都看不清。

与其赌系统走哪条路，这里直接自己画一个 QLabel 气泡：颜色来自皮肤、与系统主题
无关。**只接管按钮类控件**（``QAbstractButton``）—— 树/表格里 item 的 tooltip
由 view 自己处理（文本在 model 里，不在 ``widget.toolTip()``），接管了会把它们
变成空字符串，那是功能丢失，不是美化。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel

#: 气泡自动消失时间（毫秒）。比系统默认长一点：我们的 tooltip 有说明性文字。
HIDE_AFTER_MS = 9000

#: 鼠标到气泡左上角的偏移（原版那种"贴着指针右下"的手感）
OFFSET = QPoint(14, 20)


class TipBubble(QLabel):
    """一个浅色小气泡。``Qt.ToolTip`` 窗口标志 + 不抢焦点。"""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.ToolTip
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.NoDropShadowWindowHint,
        )
        self.setObjectName("linxTipBubble")
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setMargin(0)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.apply_palette(None)

    def apply_palette(self, palette) -> None:
        """颜色跟皮肤走；没给 palette 时用一套安全的浅色。"""
        bg = getattr(palette, "panel_bg", None) or "#FFFFFF"
        fg = getattr(palette, "text", None) or "#1B2836"
        border = getattr(palette, "border", None) or "#C2D1DF"
        self.setStyleSheet(
            "QLabel#linxTipBubble {"
            f" background-color: {bg};"
            f" color: {fg};"
            f" border: 1px solid {border};"
            " border-radius: 3px;"
            " padding: 4px 7px;"
            " }"
        )

    def popup(self, text: str, anchor: QPoint) -> None:
        """在 ``anchor``（全局坐标）右下方显示，贴边时自动翻转。"""
        if not text:
            return
        # 富文本（``<b>`` / ``<a>``）保持原样；纯文本要显式设 PlainText，
        # 否则含 ``&`` / ``<`` 的说明文字会被当成 HTML 解析。
        self.setTextFormat(
            Qt.RichText if text.lstrip().startswith("<") else Qt.PlainText
        )
        self.setText(text)
        self.adjustSize()

        pos = QPoint(anchor.x() + OFFSET.x(), anchor.y() + OFFSET.y())
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if pos.x() + self.width() > geo.right() - 2:
                pos.setX(max(geo.left() + 2, geo.right() - self.width() - 2))
            if pos.y() + self.height() > geo.bottom() - 2:
                pos.setY(max(geo.top() + 2, anchor.y() - self.height() - 10))
        self.move(pos)
        self.show()
        self.raise_()
        self._timer.start(HIDE_AFTER_MS)


def _tip_text(obj) -> str:
    """按钮上要显示的提示文字。

    ★ ``setDefaultAction()`` 的按钮（比如"窗口抖动"那颗）自己 ``toolTip()``
    可能为空，文本挂在 QAction 上 —— 不回退就会"这颗按钮没有提示"。
    """
    text = obj.toolTip() if hasattr(obj, "toolTip") else ""
    if not text and hasattr(obj, "defaultAction"):
        action = obj.defaultAction()
        if action is not None:
            text = action.toolTip() or action.text()
    return text or ""


class TipFilter(QObject):
    """应用级过滤器：按钮的 ToolTip 事件换成自绘气泡。"""

    def __init__(self, app: QApplication) -> None:
        super().__init__(app)
        self.bubble = TipBubble()
        #: ★ 1.9.75（§2.229）：**重入保护**。
        #: `popup()` 会显示一个顶层气泡，它自己又会派发 enter/leave/hide 事件
        #: 回到这个过滤器 —— 事件一多就滚成风暴（实测：控件被反复创建销毁时，
        #: 主线程会永久卡在 `_handle → popup`，进程看起来"死了"，
        #: `test_ui_smoke` 整模块跑不动就是这个）。同一时刻只处理一层。
        self._busy = False

    def eventFilter(self, obj, event) -> bool:            # noqa: N802 - Qt 命名
        # ★ 应用退出时 Qt 会先销毁顶层窗口（气泡就是顶层窗口），而过滤器可能
        #   还挂在 qapp 上继续收事件 ⇒ 访问已删除的 C++ 对象抛 RuntimeError。
        #   这里整体兜住，退出阶段安静地放行，不在 stderr 刷一屏报错。
        try:
            return self._handle(obj, event)
        except RuntimeError:
            return False

    def _handle(self, obj, event) -> bool:
        if self._busy:
            return False
        etype = event.type()
        if etype == QEvent.ToolTip:
            # 只接管按钮；view 的 item tooltip 放行（文本在 model 里）
            if isinstance(obj, QAbstractButton):
                text = _tip_text(obj)
                if text:
                    self._busy = True
                    try:
                        self.bubble.popup(text, event.globalPos())
                    finally:
                        self._busy = False
                    return True
        elif etype in (
            QEvent.Leave,
            QEvent.Hide,
            QEvent.MouseButtonPress,
            QEvent.Wheel,
            QEvent.WindowDeactivate,
            QEvent.FocusOut,
            QEvent.KeyPress,
        ):
            self.bubble.hide()
        return False


#: 装上的那个过滤器（保持引用，否则会被 GC 掉）
_filter: Optional[TipFilter] = None


def install(app: QApplication) -> None:
    """给整个应用装一次；重复调用无害。"""
    global _filter
    if _filter is not None:
        return
    _filter = TipFilter(app)
    app.installEventFilter(_filter)


def apply_palette(palette) -> None:
    """换肤时同步气泡配色（没装过滤器时什么都不做）。"""
    if _filter is not None:
        _filter.bubble.apply_palette(palette)


def installed() -> bool:
    """测试用：过滤器是否已装。"""
    return _filter is not None
