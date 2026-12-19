"""可复用的自定义控件。

这里只放"会被多处用到、且逻辑上自洽"的部件：

    * :class:`InitialsAvatar` —— 用用户名首字生成头像（不依赖任何图片资源）
    * :class:`StatusDot`      —— 在线状态指示灯
    * :class:`EmoticonPicker` —— 表情面板
    * :func:`paths_from_mime` —— 拖放进来的一组本地文件路径

消息本体**不在这里** —— 聊天区已经改成原版那种连续文本流，由
:mod:`linx.ui.message_view` 用只读 ``QTextEdit`` 承载，不再是一控件一条的
气泡部件。

头像为什么是"橙色小人"而不是照片：飞秋的头像是用户自己上传的，原程序自带一张
**默认人形图**（就是 §2.15 放大看清的那个橙色光泽小人）—— 列表里每个人都长这样，
设过形象照片的才显示照片。复刻版照原版画这张默认图。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QActionGroup,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QMovie,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QGridLayout,    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import emoticons as emo
from . import icons
from .theme import absence_color
from ..i18n import tr

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# 头像
# --------------------------------------------------------------------------

#: 头像配色盘（按用户名哈希稳定选取）
_AVATAR_COLORS = (
    "#7c4dff", "#1e88e5", "#0288d1", "#43a047", "#f9a825",
    "#e91e63", "#00897b", "#5e35b1", "#d81b60", "#3949ab",
    "#00acc1", "#f4511e", "#6d4c41", "#546e7a",
)

#: Apple 格局的圆形首字母头像配色（白字对比度全部 ≥ 4.5:1，见设计文档）。
_MONOGRAM_COLORS = (
    "#0A66C2", "#5856D6", "#8944AB", "#B45309", "#157A43",
    "#C2255C", "#0E7C86", "#475569", "#9A3412", "#7C3AED",
)

#: 头像画法：``person`` = 原版橙色光泽小人（classic/modern 格局）；
#: ``monogram`` = Apple 格局的圆形首字母。由主窗口 apply_theme 统一切换。
_AVATAR_STYLE = "person"


def set_avatar_style(style: str) -> None:
    """切换头像画法（``"monogram"`` / 其它一律 ``"person"``）。"""
    global _AVATAR_STYLE
    _AVATAR_STYLE = "monogram" if style == "monogram" else "person"


def avatar_style() -> str:
    return _AVATAR_STYLE


def color_for(text: str) -> QColor:
    """由文本稳定地推导出一个配色（同名同色）。"""
    if _AVATAR_STYLE == "monogram":
        if not text:
            return QColor(_MONOGRAM_COLORS[0])
        acc = 0
        for ch in text:
            acc = (acc * 131 + ord(ch)) & 0xFFFFFFFF
        return QColor(_MONOGRAM_COLORS[acc % len(_MONOGRAM_COLORS)])
    if not text:
        return QColor(_AVATAR_COLORS[0])
    # 不用内置 hash()：它受 PYTHONHASHSEED 影响，重启后会变色
    acc = 0
    for ch in text:
        acc = (acc * 131 + ord(ch)) & 0xFFFFFFFF
    return QColor(_AVATAR_COLORS[acc % len(_AVATAR_COLORS)])


class InitialsAvatar(QLabel):
    """头像控件。

    默认画 **原版飞秋那个橙色光泽小人**（§2.15：把虚机里原版的主窗口放大 8 倍
    看清的 —— 左边资料区一个大号带白框的，好友列表每行一个小号不带框的）。
    以前画的是"按用户名哈希配色 + 首字"，跟原版完全是两样东西。

    ``style="initials"`` 保留旧画法（有需要区分人的场景仍然有用）；
    ``framed=True`` 加原版资料区那圈**白色圆角外框**。

    ``.set(text)`` 的语义不变（换人换图）；文本只用于工具提示与 initials 配色。
    """

    def __init__(
        self,
        text: str = "",
        size: int = 36,
        parent: Optional[QWidget] = None,
        *,
        framed: bool = False,
        style: str = "person",
        bitmap_name: str = "",
    ):
        super().__init__(parent)
        self._size = size
        self._text = ""
        self._framed = framed
        self._style = style
        #: 指定就**优先用这张原版位图**（按原始尺寸），抠不到位图时回退自绘。
        self._bitmap_name = bitmap_name
        self.setFixedSize(size, size)
        self.set_scaled_contents(False)
        # 全局 QSS 给所有 QWidget 铺了 window_bg；头像必须让底色透出来
        # （原版资料区头像框里就是那块薄荷绿，不是一块浅灰方块）
        self.setStyleSheet("background: transparent;")
        self.set(text)

    def set_scaled_contents(self, on: bool) -> None:
        self.setScaledContents(on)

    def set_size(self, size: int) -> None:
        """改头像尺寸并重新出图（换格局时用：Apple 标题栏的头像小一圈）。"""
        self._size = int(size)
        self.setFixedSize(self._size, self._size)
        self.set(self._text)

    def set(self, text: str) -> None:
        """设置这个头像代表谁（换人时重新出图）。"""
        self._text = text or "?"
        if self._bitmap_name and _AVATAR_STYLE == "person":
            px = icons.bitmap(self._bitmap_name)
            if px is not None:
                # ★ 指定了专用位图就**按原始尺寸用、不缩放**。
                #   聊天窗标题栏那颗就是：原版那张框/人比例和主窗资料区那张
                #   不一样（33×37 的框里同样是 20px 的小人），缩放只会把比例
                #   再带偏一次。控件跟着位图尺寸走。
                self.setFixedSize(px.width(), px.height())
                self.setPixmap(px)
                return
        self.setPixmap(self._render())

    def _render(self) -> QPixmap:
        # Apple 格局：圆形首字母头像（unified 风格）。忽略 framed/bitmap。
        if _AVATAR_STYLE == "monogram":
            return self._render_monogram()

        # ★ 资料区那种"带白框的橙色小人"**直接用抠出来的原版位图**（§2.19）。
        #   自绘那套比例和原版对不上：自绘肩宽是 0.76s（42px 时约 32px），
        #   原版量出来只有 20px，头也偏大 —— 比例不对，调参数是治不好的。
        #   跟标题栏/底排的图标一样，抠位图最稳。
        bitmap = self._framed_person_bitmap()
        if bitmap is not None:
            return bitmap

        dpr = self.devicePixelRatioF() or 1.0
        px = QPixmap(int(self._size * dpr), int(self._size * dpr))
        px.setDevicePixelRatio(dpr)
        px.fill(Qt.transparent)

        painter = QPainter(px)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            if self._style == "person":
                self._render_person(painter)
            else:
                self._render_initials(painter)
        finally:
            painter.end()
        return px

    def _render_monogram(self) -> QPixmap:
        """圆形首字母头像：稳定的主题色 + 轻微自上而下渐变 + 白色首字。"""
        dpr = self.devicePixelRatioF() or 1.0
        px = QPixmap(int(self._size * dpr), int(self._size * dpr))
        px.setDevicePixelRatio(dpr)
        px.fill(Qt.transparent)
        painter = QPainter(px)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            s = float(self._size)
            base = color_for(self._text)
            grad = QLinearGradient(0.0, 0.0, 0.0, s)
            grad.setColorAt(0.0, base.lighter(112))
            grad.setColorAt(1.0, base.darker(108))
            painter.setPen(Qt.NoPen)
            painter.setBrush(grad)
            painter.drawEllipse(QRectF(0.0, 0.0, s, s))
            # 首字：粗体、白色；中文取第一个字，拉丁取大写首字母
            initial = _first_grapheme(self._text)
            font = QFont()
            font.setFamilies(["Segoe UI", "Microsoft YaHei UI", "PingFang SC"])
            font.setPixelSize(max(8, int(round(s * 0.44))))
            font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(font)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(
                QRectF(0.0, 0.0, s, s), Qt.AlignCenter, initial
            )
        finally:
            painter.end()
        return px

    def _framed_person_bitmap(self) -> Optional[QPixmap]:
        """资料区那种带白框小人的原版位图（按控件尺寸缩放）。

        只在 ``framed=True`` + ``style="person"`` 时用。好友列表里那个
        **不带框**的小头像尺寸也不一样，继续走自绘 —— 12px 下人物轮廓的
        差别肉眼分辨不出来，没必要为它再抠一张。

        位图缺失时返回 None（调用方回退自绘）：清了资源、或者打包时漏了
        spec 里的 datas，界面不该因此挂掉、也不该变成一块空白。
        """
        if not (self._framed and self._style == "person"):
            return None
        px = icons.bitmap("avatar-frame")
        if px is None:
            return None
        if px.width() != self._size:
            px = px.scaled(
                self._size, self._size, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
        return px

    # ---- 原版那个橙色光泽小人 ----

    def _render_person(self, painter: QPainter) -> None:
        s = float(self._size)
        if self._framed:
            # 原版资料区头像外那圈白色圆角框（列表里的小头像没有）
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(255, 255, 255, 220), max(1.0, s * 0.055)))
            inset = s * 0.045
            painter.drawRoundedRect(
                QRectF(inset, inset, s - 2 * inset, s - 2 * inset), s * 0.10, s * 0.10
            )

        # 身体：一个"肩"半圆。原版是上窄下宽的圆顶，用 chord 画最像。
        body = QRectF(s * 0.12, s * 0.52, s * 0.76, s * 0.56)
        grad = QLinearGradient(body.topLeft(), QPointF(body.right(), body.bottom()))
        grad.setColorAt(0.0, QColor("#fbb03b"))
        grad.setColorAt(0.55, QColor("#f1801a"))
        grad.setColorAt(1.0, QColor("#d95f08"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(grad)
        painter.drawChord(body, 0, 180 * 16)

        # 领口/脖子那圈亮色
        painter.setBrush(QColor(255, 255, 255, 70))
        painter.drawChord(
            QRectF(s * 0.28, s * 0.545, s * 0.44, s * 0.20), 0, 180 * 16
        )

        # 头：径向渐变 + 左上高光，做出"光泽球"的观感
        head_r = s * 0.205
        cx, cy = s * 0.5, s * 0.355
        hg = QRadialGradient(
            QPointF(cx - head_r * 0.32, cy - head_r * 0.42), head_r * 1.75
        )
        hg.setColorAt(0.0, QColor("#fff1b8"))
        hg.setColorAt(0.45, QColor("#f9b93c"))
        hg.setColorAt(1.0, QColor("#e07a0c"))
        painter.setBrush(hg)
        painter.drawEllipse(QPointF(cx, cy), head_r, head_r)

    # ---- 旧的"首字 + 配色"画法 ----

    def _render_initials(self, painter: QPainter) -> None:
        painter.setBrush(color_for(self._text))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(0, 0, self._size, self._size)

        initial = _first_grapheme(self._text)
        font = QFont()
        font.setPointSizeF(self._size * 0.42)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(
            QRectF(0, 0, self._size, self._size), Qt.AlignCenter, initial
        )


def _first_grapheme(text: str) -> str:
    """取首个字符（大写化，仅对拉丁字母有意义）。"""
    if not text:
        return "?"
    ch = text.strip()[:1]
    return ch.upper()


# --------------------------------------------------------------------------
# 状态灯
# --------------------------------------------------------------------------


class StatusDot(QWidget):
    """在线状态指示灯。

    原版资料区里那颗是**绿色圆盘 + 白色对勾**（§2.16 放大原版截图确认：
    不是纯色圆点）。复刻版照做：在线时画圆盘并在里面叠一个白勾；
    离开/隐身/离线沿用纯色圆盘或空心圈，靠颜色区分 —— 勾只表示"在线可用"。
    """

    def __init__(self, parent: Optional[QWidget] = None, size: int = 10):
        super().__init__(parent)
        self._size = size
        self._color = QColor("#9e9e9e")
        self._online = False
        self.setFixedSize(size, size)
        self.setToolTip(tr("离线"))

    def set_state(self, online: bool, absence: int = 0, label: str = "") -> None:
        self._online = online
        self._color = QColor(absence_color(absence) if online else "#c0c0c0")
        self.setToolTip(label or (tr("在线") if online else tr("离线")))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            inset = 1 if self._online else 2
            if self._online:
                painter.setBrush(self._color)
                painter.setPen(Qt.NoPen)
            else:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(self._color)
            painter.drawEllipse(inset, inset, self._size - 2 * inset, self._size - 2 * inset)

            # 在线：叠一个白色对勾（原版就是"绿盘 + 白勾"）。
            # 小尺寸（<12px）下勾会糊成一团，所以太小时只留圆盘。
            if self._online and self._size >= 12:
                pen = QPen(QColor("#ffffff"))
                pen.setWidthF(max(1.4, self._size * 0.13))
                pen.setCapStyle(Qt.RoundCap)
                pen.setJoinStyle(Qt.RoundJoin)
                painter.setPen(pen)
                s = float(self._size)
                painter.drawPolyline([
                    QPointF(s * 0.26, s * 0.52),
                    QPointF(s * 0.44, s * 0.70),
                    QPointF(s * 0.75, s * 0.33),
                ])
        finally:
            painter.end()


# --------------------------------------------------------------------------
# 表情面板
# --------------------------------------------------------------------------


#: 单个表情格的边长（像素）。
#:
#: ★ 1.9.42（§2.192）：这里终于和原版对齐了 —— 原版面板是 **16 列 × 24px**，
#: 每格就是一张 24×24 的 GIF，格间 1px 缝（400px 宽的整块 ≈ 16×25）。
#: 1.9.40 的 32px 方格 + emoji 字形是"用字符逼近位图"，无论怎么调都不像。
EMOTICON_CELL = 24

#: 格子间距（原版是 1px 细缝）
EMOTICON_GAP = 1

#: 面板列数（原版 16 列）
EMOTICON_COLUMNS = 16

#: 位图缺失时退回 emoji 字形的字号（磅）。正常路径用不到。
EMOTICON_FONT_PT = 12


class _FaceButton(QToolButton):
    """表情面板里的一格。

    有 :class:`QMovie` 就画动图（原版 96 张里 81 张是多帧），没有就退回
    图标 / 文字。**不动 ``setIcon`` 那条路**：``QIcon`` 只存一张静态图，
    而 ``QToolButton`` 自己不会按帧重绘，动图放进去只会停在第一帧。
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._movie: Optional[QMovie] = None

    def set_movie(self, movie: QMovie) -> None:
        self._movie = movie
        movie.frameChanged.connect(self._on_frame)
        movie.start()

    def stop_movie(self) -> None:
        """面板关闭时停掉，免得 96 个 QMovie 在后台空转。"""
        if self._movie is not None:
            self._movie.stop()

    def _on_frame(self, _frame: int) -> None:
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().paintEvent(event)
        if self._movie is None:
            return
        pixmap = self._movie.currentPixmap()
        if pixmap.isNull():
            return
        painter = QPainter(self)
        painter.drawPixmap(
            (self.width() - pixmap.width()) // 2,
            (self.height() - pixmap.height()) // 2,
            pixmap,
        )
        painter.end()


class EmoticonPicker(QWidget):
    """表情面板（带**分组标签**）。

    官网 2013 版："表情面板中表情管理中新增表情分组功能，方便对表情进行
    分组管理显示"。所以面板顶部是一排组标签 + 「新增分组」+「表情管理…」，
    下面才是当前组的表情网格。

    点码表情：发 :attr:`picked`，调用方往输入框插**报文码**（``/:)`` 这种，
    发出去原版才认）；点图片表情：发 :attr:`facePicked`，调用方按**内嵌图片**
    发出去（和截图走同一条路，见 §2.14）—— 原版的表情本来就是位图。
    """

    picked = Signal(str)
    facePicked = Signal(str)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        columns: int = EMOTICON_COLUMNS,
        limit: int = 0,
        store: Optional["emo.EmoticonStore"] = None,
    ):
        super().__init__(parent)
        self.setWindowFlags(Qt.Popup)
        self._columns = max(1, int(columns))
        self._limit = int(limit)
        self._store = store if store is not None else emo.store()
        self._group = 0
        self._tab_buttons: list[QToolButton] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 8)
        outer.setSpacing(4)

        # ---- 组标签行 ----
        tabs = QHBoxLayout()
        tabs.setSpacing(2)
        self._tab_row = tabs
        add = QToolButton()
        add.setText(tr("新增分组"))
        add.setAutoRaise(True)
        add.setToolTip(tr("新增一个表情分组"))
        add.clicked.connect(self._add_group)
        tabs.addWidget(add)
        manage = QToolButton()
        manage.setText(tr("表情管理…"))
        manage.setAutoRaise(True)
        manage.setToolTip(tr("修改 / 新增 / 删除 / 移动 / 导入 / 导出分组"))
        manage.clicked.connect(self._open_manager)
        tabs.addWidget(manage)
        tabs.addStretch(1)
        outer.addLayout(tabs)

        # ---- 表情网格 ----
        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(EMOTICON_GAP)
        outer.addWidget(self._grid_host)

        self.hint = QLabel(tr("点击插入表情；也可直接输入 emoji 或 /: 表情码"))
        self.hint.setStyleSheet("color:#888;font-size:8pt")
        outer.addWidget(self.hint)

        self.reload()

    # ------------------------------------------------------------------

    def _rebuild_tabs(self) -> None:
        for button in self._tab_buttons:
            self._tab_row.removeWidget(button)
            button.deleteLater()
        self._tab_buttons = []
        names = self._store.group_names()
        # 插在「新增分组」前面：索引 0 起依次是各组的标签
        for position, name in enumerate(names):
            button = QToolButton()
            button.setText(name)
            button.setCheckable(True)
            button.setAutoRaise(True)
            button.setToolTip(name)
            button.clicked.connect(lambda _=False, idx=position: self.show_group(idx))
            self._tab_row.insertWidget(position, button)
            self._tab_buttons.append(button)

    def show_group(self, index: int) -> None:
        self._group = max(0, int(index))
        self.reload()

    def reload(self) -> None:
        """重新读一遍 store 并刷新组标签与网格（表情管理改完之后要调）。"""
        names = self._store.group_names()
        if self._group >= len(names):
            self._group = 0
        self._rebuild_tabs()
        for position, button in enumerate(self._tab_buttons):
            button.setChecked(position == self._group)

        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        items = self._store.menu(self._group, self._limit)
        for position, item in enumerate(items):
            self._grid.addWidget(
                self._make_button(item), position // self._columns, position % self._columns
            )
        if not items:
            empty = QLabel(tr("这个分组还没有表情，点「表情管理…」导入。"))
            empty.setStyleSheet("color:#888;font-size:8pt")
            self._grid.addWidget(empty, 0, 0, 1, self._columns)

    def _make_button(self, item: "emo.Emoticon") -> QToolButton:
        button = _FaceButton()
        button.setAutoRaise(True)
        # ★ 必须 clear padding：主题里通用 `QToolButton` 规则带 `padding: 4px 8px`，
        # 24px 的格子被吃掉 16px 内容宽，图放不下就被 elide 成「…」
        # （1.9.40 实测 96 个里只有几个窄符号能显示出来）。
        button.setStyleSheet("QToolButton{padding:0px;border:none;}")
        # 悬停提示带上报文码：排查"点了这个、对面显示那个"时能直接对号
        button.setToolTip(
            item.label if item.is_face else f"{item.label}  {item.token}"
        )
        button.setFixedSize(EMOTICON_CELL, EMOTICON_CELL)

        if item.gif:
            movie = QMovie(item.gif)
            movie.setScaledSize(QSize(EMOTICON_CELL, EMOTICON_CELL))
            if movie.isValid():
                button.set_movie(movie)
            else:
                log.debug("表情位图不是合法动图，退回静态：%s", item.gif)
                self._set_static(button, QIcon(item.gif), item)
            button.clicked.connect(lambda _=False, t=item.token: self._choose(t))
        elif item.is_face:
            icon = QIcon(item.face)
            self._set_static(button, icon, item)
            button.clicked.connect(lambda _=False, p=item.face: self._choose_face(p))
        else:
            button.setText(item.display())
            font = button.font()
            font.setPointSize(EMOTICON_FONT_PT)
            button.setFont(font)
            button.clicked.connect(lambda _=False, t=item.token: self._choose(t))
        return button

    @staticmethod
    def _set_static(button: QToolButton, icon: QIcon, item: "emo.Emoticon") -> None:
        """没有动图时的静态路径（用户自己的图 / 位图读不出来）。"""
        button.setIcon(icon)
        button.setIconSize(QSize(EMOTICON_CELL, EMOTICON_CELL))
        if icon.isNull():
            button.setText("🖼" if item.is_face else item.display())

    def _choose(self, token: str) -> None:
        self.picked.emit(token)
        self.hide()

    def _choose_face(self, path: str) -> None:
        self.facePicked.emit(path)
        self.hide()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """面板一关就停掉所有 QMovie。

        96 个动图各自带一个定时器，面板关着还在后台按帧重绘是纯浪费
        （24×24 虽小，96 个一起跑 CPU 会一直挂着几个点）。下次打开
        ``reload()`` 会重建按钮、重新 start。
        """
        for button in self._grid_host.findChildren(_FaceButton):
            button.stop_movie()
        super().hideEvent(event)

    # ------------------------------------------------------------------

    def _add_group(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(self, tr("新增分组"), tr("分组名称:"))
        if not ok:
            return
        error = self._store.add_group(name)
        if error:
            QMessageBox.information(self, tr("新增分组"), error)
            return
        self._group = max(0, self._store.index_of(name.strip()))
        self.reload()

    def _open_manager(self) -> None:
        from .emoticon_manager import EmoticonManagerDialog

        dialog = EmoticonManagerDialog(self._store, parent=self)
        dialog.exec()
        self.reload()


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def reveal_in_file_manager(path: str) -> None:
    """在系统文件管理器中定位文件。跨平台，失败静默。"""
    try:
        if sys.platform.startswith("win"):
            if os.path.isdir(path):
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            target = path if os.path.isdir(path) else os.path.dirname(path)
            subprocess.Popen(["xdg-open", target])
    except Exception:  # noqa: BLE001
        pass


#: 截图按钮下拉菜单的两项 —— **原版文案逐字照抄**（用户 2026-11-21 给的原版
#: 群聊窗截图，红框里就是这两项，第一项前面打勾）。
SCREENSHOT_HIDE_TEXT = tr("截图时隐藏当前窗口")
SCREENSHOT_SHOW_TEXT = tr("截图时显示当前窗口")


def build_screenshot_menu(parent, hide_now: bool, on_change) -> QMenu:
    """截图按钮右下小箭头拉出来的菜单（隐藏 / 显示当前窗口）。

    群聊窗与单聊窗**共用**这一份 —— 两处各抄一份的下场就是"一个改了一个没改"
    （§2.150 那排小点就是这么来的）。两项互斥，勾哪项决定按下截图时本窗口要不
    要先藏起来（不藏的话，截出来的图里会带着自己这个窗口）。

    :param hide_now: 当前配置（``settings.screenshot_hide_window``）。
    :param on_change: ``callable(hide: bool)``，由调用方写回配置。
    :return: 菜单；两项分别挂在 ``menu.hide_action`` / ``menu.show_action`` 上，
        方便调用方同步勾选态。
    """
    menu = QMenu(parent)
    group = QActionGroup(menu)
    group.setExclusive(True)
    hide_action = menu.addAction(tr(SCREENSHOT_HIDE_TEXT))
    show_action = menu.addAction(tr(SCREENSHOT_SHOW_TEXT))
    for action, hide in ((hide_action, True), (show_action, False)):
        action.setCheckable(True)
        action.setChecked(hide_now is hide)
        # 默认参数绑定：循环里直接闭包 hide 会晚绑定，两项都写成 False
        action.triggered.connect(lambda _checked=False, h=hide: on_change(h))
        group.addAction(action)
    menu.hide_action = hide_action        # type: ignore[attr-defined]
    menu.show_action = show_action        # type: ignore[attr-defined]
    menu.action_group = group             # type: ignore[attr-defined]
    return menu


def popup_menu_below(button, menu) -> None:
    """点一下按钮，在它**正下方**弹出 ``menu``。

    ★★ 为什么不用 ``QToolButton.setMenu()`` + ``InstantPopup``（§2.177）：
    Qt 会把这类按钮当 ``ToolButtonHasMenu``，在**右下角**再画一枚系统小三角
    （``QToolButton::menu-indicator``）。全局 QSS 里那条
    ``QToolButton::menu-indicator { image: none; width: 0; height: 0; }``
    **拦不住它**，更糟的是它还要占内容区：实测 18×22 的按钮里，14px 的自绘 ▾
    被压成 ~9px，底下再多一块碎片 —— 用户看到的就是「剪刀出来了，小箭头呢？」。
    实测对照（``grab()`` 后按 alpha 打字符画）：挂菜单 = 三角 y8~14 + 右下碎片
    y16~18；不挂菜单 = 干净三角 y6~16。所以三条聊天窗一律手动 exec。
    """
    if button is None or menu is None:
        return
    menu.exec(button.mapToGlobal(QPoint(0, button.height())))


def sync_screenshot_menu(menu, hide_now: bool) -> None:
    """按当前配置刷新菜单的勾选态（主窗设置页改过之后也能对上）。"""
    hide_action = getattr(menu, "hide_action", None)
    show_action = getattr(menu, "show_action", None)
    if hide_action is not None:
        hide_action.setChecked(bool(hide_now))
    if show_action is not None:
        show_action.setChecked(not hide_now)


def elapsed_label(seconds: float) -> str:
    """把秒数格式化为 ``1h02m`` / ``3m05s`` / ``12s``。"""
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


def make_icon_button(text: str, tooltip: str, slot: Optional[Callable[[], None]] = None,
                     parent: Optional[QWidget] = None) -> QPushButton:
    """统一的扁平工具按钮。"""
    btn = QPushButton(text, parent)
    btn.setToolTip(tooltip)
    btn.setFlat(True)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setMinimumSize(QSize(30, 28))
    if slot is not None:
        btn.clicked.connect(lambda _=False: slot())
    return btn


class _TypeOverFilter(QObject):
    """让数字输入框"点进去就能直接打字覆盖"，并且不被滚轮误改。

    两个都是用户实测出来的"没法录入限速"（§2.49）：

    * **点一下不会全选** —— ``QSpinBox`` 里已经有 ``2230``，用户点进去想改成
      ``0``，敲的 ``0`` 只是**插进光标处**变成 ``02230`` / ``20230``，值没变小
      反而变了别的数，看起来就是"输不进去"。所以按下鼠标后补一次
      ``selectAll()``（要等 Qt 自己把光标放好，用 ``singleShot(0)``）。
    * **滚轮会把值滚跑** —— 鼠标停在框上滚页面，每格 ±``singleStep``，
      用户完全没察觉限速就被改了。滚轮一律吞掉（要让父容器滚动，见
      :meth:`eventFilter` 里的 ``ignore`` 分支）。
    """

    def __init__(self, spin: "QSpinBox") -> None:
        super().__init__(spin)
        self._spin = spin

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt 命名)
        kind = event.type()
        # 鼠标按下落在内部 QLineEdit 上（QSpinBox 自己只是个外壳），
        # 滚轮有时递到 QLineEdit、有时递给 QSpinBox —— 两个都装过滤器。
        if kind == QEvent.MouseButtonPress and obj is self._spin.lineEdit():
            QTimer.singleShot(0, self._spin.lineEdit().selectAll)
        elif kind == QEvent.Wheel:
            # 吞掉滚轮：不让它改值，也不让事件继续冒泡到别处
            return True
        return super().eventFilter(obj, event)


def make_number_spin(
    parent: Optional[QWidget] = None,
    *,
    minimum: int = 0,
    maximum: int = 100,
    step: int = 1,
    zero_text: str = "",
    tooltip: str = "",
    width: int = 0,
    no_buttons: bool = False,
) -> QSpinBox:
    """统一风格的整数字段（限速这类"用户要反复改"的输入框都走它）。

    :param zero_text: ``0`` 时的显示文字（例如 ``"不限制"``）。光看一个 ``0``
        没人知道是"不限速"还是"零速"。
    :param no_buttons: 不要上下箭头。**⚠️ 绝对不要用 ``setButtonSymbols(NoButtons)``
        来实现它** —— 见下面 :meth:`_hide_spin_buttons` 的注释（§2.50）。
    """
    spin = QSpinBox(parent)
    spin.setRange(minimum, maximum)
    spin.setSingleStep(step)
    if zero_text and minimum == 0:
        spin.setSpecialValueText(zero_text)
    if tooltip:
        spin.setToolTip(tooltip)
    if width:
        spin.setFixedWidth(width)
    if no_buttons:
        _hide_spin_buttons(spin)
    spin.setAccelerated(True)
    # 不设 keyboardTracking(False)：限速要"边输边生效"，见 transfer_monitor。
    guard = _TypeOverFilter(spin)
    spin.installEventFilter(guard)
    spin.lineEdit().installEventFilter(guard)
    return spin


def _hide_spin_buttons(spin: QSpinBox) -> None:
    """藏掉数字框的上下箭头 —— **但不要动** ``buttonSymbols``（§2.50）。

    踩过的坑：``setButtonSymbols(NoButtons)`` 在有样式表时会让
    ``QStyleSheetStyle`` 把编辑区算成 **1 像素宽** —— 数字其实画出来了，
    只是被压成一条线，整块区域看上去只有底色。用户的原话是
    "看不出当前的限速数字是多少"，我们之前还误判成"没法录入"。

    实测四种写法（窗口 110px 宽、material3 皮肤）::

        QSS + NoButtons                  → 编辑区 1px   ❌ 数字看不见
        QSS + 保留箭头                    → 编辑区 69px  ✅ 但箭头占地方
        QSS + 箭头 ::up/::down width:0    → 编辑区 110px ✅ 满宽且没有箭头
        无 QSS + NoButtons                → 编辑区 106px（说明是 QSS 放大的问题）

    所以保留默认的 ``UpDownArrows``，只用**本控件作用域**的样式规则把两个
    子控件压成 0 宽 0 高：既不占地方、也点不到（等于没有箭头）。
    """
    name = spin.objectName() or "numberSpin"
    spin.setObjectName(name)
    spin.setStyleSheet(
        f"QSpinBox#{name}::up-button, QSpinBox#{name}::down-button"
        "{width:0;height:0;border:none;padding:0;}"
    )


def paths_from_mime(mime) -> list[str]:
    """从拖放/粘贴的 MIME 数据里取出**真实存在**的本地文件路径。

    两件事都要做：

      * **过滤掉不存在的路径** —— 拖一个刚被删掉的文件进来时应该什么都不做，
        而不是发一条注定失败的消息；
      * **``os.path.normpath``** —— Qt 的 ``QUrl.toLocalFile()`` 在 Windows 上
        返回的是**正斜杠**路径（``C:/Users/...``）。``open()`` 虽然也认，
        但这个路径会一路写进聊天记录与传输面板；同一个文件混着两种分隔符
        存下来，后面按路径比较、去重都会对不上。
    """
    if mime is None or not mime.hasUrls():
        return []
    out: list[str] = []
    for url in mime.urls():
        path = url.toLocalFile()
        if path and os.path.exists(path):
            out.append(os.path.normpath(path))
    return out
